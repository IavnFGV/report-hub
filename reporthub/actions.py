"""Decisions on a group (Telegram buttons, CLI, later the web UI) and the
GitHub issue sync. Every action is idempotent: pressing a button twice or
racing the worker does not create a second issue."""

from __future__ import annotations

import json
import os
import sqlite3

from . import apps, fingerprint, github, parsing, review, triage
from .db import transaction, utc_now


class ActionError(Exception):
    pass


def group(conn: sqlite3.Connection, group_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM problem_groups WHERE id = ?", (group_id,)).fetchone()
    if row is None:
        raise ActionError(f"group {group_id} not found")
    return row


def issue_repo(app_id: str) -> str | None:
    """Where issues go. REPORT_HUB_ISSUE_REPO overrides it for test runs."""
    return os.environ.get("REPORT_HUB_ISSUE_REPO", "").strip() or apps.get(app_id).repo


def _event(conn: sqlite3.Connection, group_id: int, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO group_events(group_id, kind, detail_json, created_utc) VALUES (?, ?, ?, ?)",
        (group_id, kind, json.dumps(detail, ensure_ascii=False), utc_now()),
    )


def _link(conn: sqlite3.Connection, group_id: int, repo: str, issue: dict, kind: str) -> dict:
    closed = issue.get("state") == "closed"
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "UPDATE problem_groups SET issue_number = ?, issue_repo = ?, issue_url = ?, status = ?,"
            " updated_utc = ? WHERE id = ?",
            (issue["number"], repo, issue.get("html_url"), "issue_open" if not closed else "issue_closed",
             now, group_id),
        )
        _event(conn, group_id, kind, {"repo": repo, "number": issue["number"]})
    if closed:
        apply_closed(conn, group_id, issue)
    return {"number": issue["number"], "url": issue.get("html_url"), "closed": closed}


def create_issue(conn: sqlite3.Connection, group_id: int) -> dict:
    g = group(conn, group_id)
    if g["issue_number"]:
        return {"number": g["issue_number"], "url": g["issue_url"], "existing": True}
    repo = issue_repo(g["app_id"])
    if not repo:
        raise ActionError(f"no GitHub repo for app {g['app_id']}")
    # Claim the group so a double press or a second process cannot create twice.
    with transaction(conn):
        claimed = conn.execute(
            "UPDATE problem_groups SET status = 'issue_creating', updated_utc = ?"
            " WHERE id = ? AND issue_number IS NULL AND status != 'issue_creating'",
            (utc_now(), group_id),
        ).rowcount == 1
    if not claimed:
        raise ActionError("issue is already being created")
    try:
        label = fingerprint.label(g["fingerprint"])
        found = github.issues_with_label(repo, label)
        if found:
            # The label is the dedupe key: an issue for this fingerprint already exists.
            found.sort(key=lambda i: (i.get("state") != "open", -i["number"]))
            return {**_link(conn, group_id, repo, found[0], "issue_linked"), "existing": True}
        draft = triage.issue_draft(conn, group_id)
        issue = github.create_issue(repo, draft["title"], draft["body"], draft["labels"])
        return {**_link(conn, group_id, repo, issue, "issue_created"), "existing": False}
    except BaseException:
        with transaction(conn):
            conn.execute(
                "UPDATE problem_groups SET status = ? WHERE id = ? AND status = 'issue_creating'",
                (g["status"], group_id),
            )
        raise


def link_duplicate(conn: sqlite3.Connection, group_id: int) -> dict:
    g = group(conn, group_id)
    if not g["duplicate_of"]:
        raise ActionError("no similar group to link to")
    target = group(conn, g["duplicate_of"])
    if not target["issue_number"]:
        raise ActionError("the similar group has no issue yet")
    repo = apps.current_repo(target["issue_repo"])
    github.comment(repo, target["issue_number"],
                   f"Report Hub: похожая группа `{fingerprint.label(g['fingerprint'])}` — {g['title']} "
                   f"(вхождений: {g['occurrence_count']}). Привязана к этому issue.")
    issue = {"number": target["issue_number"], "html_url": target["issue_url"], "state": "open"}
    return _link(conn, group_id, repo, issue, "issue_linked")


def suggested_issue(conn: sqlite3.Connection, group_id: int) -> int | None:
    """The issue number the latest triage found similar (never from a button)."""
    row = triage.latest_triage(conn, group_id)
    if row is None or row["source"] != "llm":
        return None
    return json.loads(row["result_json"]).get("similar_issue")


def link_issue(conn: sqlite3.Connection, group_id: int) -> dict:
    """Attach the group to the issue triage found similar; a closed one is
    reopened (the problem is back), with a comment either way."""
    g = group(conn, group_id)
    number = suggested_issue(conn, group_id)
    if not number:
        raise ActionError("triage found no similar issue")
    if g["issue_number"]:
        return {"number": g["issue_number"], "url": g["issue_url"], "existing": True}
    repo = issue_repo(g["app_id"])
    issue = github.get_issue(repo, number)
    label = fingerprint.label(g["fingerprint"])
    was_closed = issue.get("state") == "closed"
    github.comment(repo, number,
                   f"Report Hub: группа `{label}` — {g['title']} (вхождений: {g['occurrence_count']}, "
                   f"установок: {g['installation_count']}). Привязана к этому issue"
                   + (" и он переоткрыт: проблема снова встречается." if was_closed else "."))
    github.add_labels(repo, number, [label])
    if was_closed:
        issue = github.reopen(repo, number)
    result = _link(conn, group_id, repo, {**issue, "state": "open"}, "issue_linked")
    return {**result, "reopened": was_closed}


def already_fixed(conn: sqlite3.Connection, group_id: int) -> int | None:
    """"Уже исправлено": the fix is in the latest build already seen."""
    group(conn, group_id)
    return parsing.mark_fixed(conn, group_id, already_released=True)


def ignore(conn: sqlite3.Connection, group_id: int) -> None:
    group(conn, group_id)
    parsing.set_status(conn, group_id, "ignored")


def reopen(conn: sqlite3.Connection, group_id: int) -> dict:
    g = group(conn, group_id)
    if not g["issue_number"]:
        return create_issue(conn, group_id)
    latest = conn.execute(
        "SELECT MAX(report_build) FROM occurrences WHERE group_id = ?", (group_id,)
    ).fetchone()[0]
    github.comment(apps.current_repo(g["issue_repo"]), g["issue_number"],
                   f"Report Hub: проблема снова встречается после исправления"
                   f"{f' (build {latest})' if latest is not None else ''}; "
                   f"всего вхождений: {g['occurrence_count']}.")
    github.reopen(apps.current_repo(g["issue_repo"]), g["issue_number"])
    with transaction(conn):
        conn.execute("UPDATE problem_groups SET status = 'issue_open', updated_utc = ? WHERE id = ?",
                     (utc_now(), group_id))
        _event(conn, group_id, "issue_reopened", {"number": g["issue_number"]})
    return {"number": g["issue_number"], "url": g["issue_url"]}


def apply_closed(conn: sqlite3.Connection, group_id: int, issue: dict) -> str:
    """Closed as completed -> fixed (next build); closed as not planned -> ignored."""
    if issue.get("state_reason") == "not_planned":
        parsing.set_status(conn, group_id, "ignored")
        return "ignored"
    parsing.mark_fixed(conn, group_id)
    return "fixed"


def sync_issues(conn: sqlite3.Connection) -> list[dict]:
    """Poll issues of open groups; closed ones move the group to fixed/ignored."""
    changes = []
    cache: dict[tuple[str, int], dict] = {}
    for g in conn.execute(
        "SELECT * FROM problem_groups WHERE status = 'issue_open' AND issue_number IS NOT NULL"
    ).fetchall():
        key = (apps.current_repo(g["issue_repo"]), g["issue_number"])
        if key not in cache:
            cache[key] = github.get_issue(*key)
        issue = cache[key]
        if issue.get("state") == "closed":
            outcome = apply_closed(conn, g["id"], issue)
            changes.append({"group_id": g["id"], "number": g["issue_number"], "outcome": outcome})
    return changes


# --- tickets from the user's own words ------------------------------------------

REPORT_ISSUE_LABELS = {"enhancement": "idea", "bug": "problem"}  # label -> contact_status


def create_report_issue(conn: sqlite3.Connection, report_id: str, label: str) -> dict:
    """A public issue from the report's ticket draft (the author's button).
    The user's description itself never goes there: only the draft, which
    the author has seen in Telegram and may have replaced."""
    if label not in REPORT_ISSUE_LABELS:
        raise ActionError(f"unknown ticket kind {label}")
    r = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if r is None:
        raise ActionError("report not found")
    if r["issue_number"]:
        return {"number": r["issue_number"], "url": r["issue_url"], "existing": True}
    repo = issue_repo(r["app_id"])
    if not repo:
        raise ActionError(f"no GitHub repo for app {r['app_id']}")
    with transaction(conn):
        claimed = conn.execute(
            "UPDATE reports SET contact_status = 'issue_creating' WHERE id = ? AND issue_number IS NULL"
            " AND (contact_status IS NULL OR contact_status != 'issue_creating')", (report_id,),
        ).rowcount == 1
    if not claimed:
        raise ActionError("issue is already being created")
    try:
        d = review.draft(conn, report_id)
        version = r["app_version"] + (f" (build {r['app_build']})" if r["app_build"] is not None else "")
        shots = len(json.loads(r["screenshots_json"] or "[]"))  # the pictures stay in the hub
        note = f" · скриншотов в хабе: {shots}" if shots else ""
        body = (triage.sanitize_markdown(d["body"])
                + f"\n\n<sub>Report Hub · обращение из {r['app_id']} {version} · `{report_id[:8]}`{note}</sub>")
        issue = github.create_issue(repo, d["title"].replace("@", "@​"), body, ["report-hub", label])
    except BaseException:
        with transaction(conn):
            conn.execute("UPDATE reports SET contact_status = ? WHERE id = ?", (r["contact_status"], report_id))
        raise
    with transaction(conn):
        conn.execute(
            "UPDATE reports SET issue_repo = ?, issue_number = ?, issue_url = ?, contact_status = ? WHERE id = ?",
            (repo, issue["number"], issue.get("html_url"), REPORT_ISSUE_LABELS[label], report_id),
        )
    return {"number": issue["number"], "url": issue.get("html_url"), "existing": False}
