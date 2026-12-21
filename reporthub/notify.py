"""Telegram messages about groups. Plain text (no parse mode): report-derived
strings cannot inject markup. Buttons carry "rh:<action>:<group id>"."""

from __future__ import annotations

import json
import sqlite3

from . import archive, bundle, fingerprint, models, review, telegram, triage
from .config import Settings
from .db import transaction, utc_now

SEVERITY_RU = triage.SEVERITY_RU
HINT_MIN_SUCCESSES = 3


def _latest_sample(conn: sqlite3.Connection, group_id: int) -> tuple[dict, sqlite3.Row | None]:
    row = conn.execute(
        "SELECT f.sample_json, r.app_version, r.app_build FROM findings f JOIN reports r ON r.id = f.report_id"
        " WHERE f.group_id = ? ORDER BY r.received_utc DESC LIMIT 1", (group_id,)
    ).fetchone()
    return (json.loads(row["sample_json"]) if row else {}), row


def _analysis_by(row: sqlite3.Row | None) -> str:
    if row is None or row["source"] != "llm" or not row["model"]:
        return "без LLM (шаблон)"
    provider, model = models.split_entry(row["model"])
    return "Codex по коду версии" if provider == "codex" else model


def render(conn: sqlite3.Connection, group_id: int, kind: str) -> tuple[str, list[list[tuple[str, str]]]]:
    g = conn.execute("SELECT * FROM problem_groups WHERE id = ?", (group_id,)).fetchone()
    sample, rep = _latest_sample(conn, group_id)
    tri = triage.latest_triage(conn, group_id)
    result = json.loads(tri["result_json"]) if tri else {}
    title = (result.get("issue") or {}).get("title") if tri and tri["source"] == "llm" else None
    title = title or g["title"]
    version = f"{rep['app_version']} (build {rep['app_build']})" if rep else ""
    issue = f"#{g['issue_number']}" if g["issue_number"] else None

    if kind == "regression":
        head = f"♻️ Вернулась проблема{' ' + issue if issue else ''} · {g['app_id']} {version}"
    else:
        head = f"🐞 Новая проблема · {g['app_id']} {version}"
    lines = [head, "", title]
    sev = SEVERITY_RU.get(result.get("severity"), "")
    meta = f"Класс: {result.get('class') or g['class']}" + (f" · серьёзность: {sev}" if sev else "")
    if result.get("module"):
        meta += f" · {result['module']}"
    lines.append(meta)
    counts = (f"Падений: {g['occurrence_count']} · отчётов: {g['report_count']}"
              f" · установок: {g['installation_count']}")
    if g["first_seen_utc"]:
        counts += f" · с {g['first_seen_utc'][:10]}"
    lines.append(counts)
    if result.get("summary") and tri and tri["source"] == "llm":
        lines += ["", result["summary"][:500]]
    successes = sample.get("successes_after_last")
    if kind == "new" and successes is not None and successes >= HINT_MIN_SUCCESSES:
        lines += ["", f"💡 Возможно, уже исправлено: после последнего падения "
                      f"({(g['last_seen_utc'] or '')[:10]}) — {successes} успешных заданий."]
    dup = None
    if g["duplicate_of"]:
        dup = conn.execute("SELECT * FROM problem_groups WHERE id = ?", (g["duplicate_of"],)).fetchone()
        if dup is not None:
            ref = f"#{dup['issue_number']}" if dup["issue_number"] else fingerprint.label(dup["fingerprint"])
            lines += ["", f"🔁 Похоже на {ref}: {dup['title']}"]
    similar = result.get("similar_issue") if tri and tri["source"] == "llm" and not g["issue_number"] else None
    if similar:
        reason = result.get("similar_issue_reason") or ""
        lines += ["", f"🔁 Похоже на issue #{similar} (по разбору){': ' + reason if reason else ''}"]
    lines += ["", f"Разбор: {_analysis_by(tri)} · {fingerprint.label(g['fingerprint'])}"]

    gid = g["id"]
    if kind == "regression":
        first = [(f"Переоткрыть {issue}", f"rh:reopen:{gid}")] if issue else [("Создать issue", f"rh:create:{gid}")]
        buttons = [first, [("Игнорировать", f"rh:ignore:{gid}")]]
    elif similar:
        buttons = [[(f"Привязать к #{similar}", f"rh:linkissue:{gid}")],
                   [("Новый issue", f"rh:create:{gid}"), ("Игнорировать", f"rh:ignore:{gid}")]]
    elif dup is not None and dup["issue_number"]:
        buttons = [[(f"Привязать к #{dup['issue_number']}", f"rh:link:{gid}")],
                   [("Новый issue", f"rh:create:{gid}"), ("Игнорировать", f"rh:ignore:{gid}")]]
    else:
        buttons = [[("Создать issue", f"rh:create:{gid}")],
                   [("Уже исправлено", f"rh:fixed:{gid}"), ("Игнорировать", f"rh:ignore:{gid}")]]
    return "\n".join(lines), buttons


def send_group(conn: sqlite3.Connection, group_id: int, kind: str) -> bool:
    """Send (or skip when Telegram is not configured). Returns whether sent."""
    if not telegram.configured():
        return False
    g = conn.execute("SELECT status FROM problem_groups WHERE id = ?", (group_id,)).fetchone()
    if g is None or (kind == "new" and g["status"] not in ("new", "triaged")):
        return False  # already decided (e.g. from the CLI) - nothing to ask
    text, buttons = render(conn, group_id, kind)
    message_id = telegram.send(text, buttons)
    with transaction(conn):
        conn.execute("UPDATE problem_groups SET tg_message_id = ?, updated_utc = ? WHERE id = ?",
                     (message_id, utc_now(), group_id))
    return True


def send_text(text: str) -> bool:
    if not telegram.configured():
        return False
    telegram.send(text)
    return True


# --- the user's own words (a report with a description) ------------------------

CONTACT_STATUS_RU = {"problem": "🐞 Отмечено как проблема", "idea": "💡 Отмечено как идея",
                     "closed": "✖️ Закрыто"}
CONTACT_TEXT_MAX = 1500
DRAFT_BODY_MAX = 1200
REPLY_HINT = "✏️ Поправить черновик: ответьте на это сообщение — первая строка заголовок, дальше описание."


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many


def screenshots(report: sqlite3.Row) -> list[dict]:
    return json.loads(report["screenshots_json"]) if report["screenshots_json"] else []


def has_message(report: sqlite3.Row) -> bool:
    """The user said something: words, pictures or both."""
    return bool((json.loads(report["envelope_json"]).get("description") or "").strip() or screenshots(report))


def render_report(conn: sqlite3.Connection, report_id: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """The description goes only to the author's private chat, with the LLM
    review and the ticket draft the author may edit before creating an issue."""
    r = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    description = (json.loads(r["envelope_json"]).get("description") or "").strip()
    version = r["app_version"] + (f" (build {r['app_build']})" if r["app_build"] is not None else "")
    if len(description) > CONTACT_TEXT_MAX:
        description = description[:CONTACT_TEXT_MAX] + f"…\n[полностью: reporthub contact show {report_id[:8]}]"
    row = review.latest_review(conn, report_id)
    result = json.loads(row["result_json"]) if row else {}
    llm = bool(row and row["source"] == "llm")
    lines = [f"✉️ Обращение · {r['app_id']} {version}", "", description or "(без текста)", ""]
    shots = screenshots(r)
    if shots:
        lines += [f"📎 Скриншотов: {len(shots)}", ""]
    if llm:
        kind = review.KIND_RU.get(result.get("kind"), "")
        head = f"{kind} (уверенность {round(100 * result.get('confidence', 0))}%)"
        if result.get("tone"):
            head += f" · тон: {result['tone']}"
        lines.append(head)
        if result.get("suggestion"):
            lines.append(f"Суть: {result['suggestion']}")
        if result.get("thoughts"):
            lines += ["", "Мысли:"] + [f"• {t[:300]}" for t in result["thoughts"]]
        if result.get("similar_issue"):
            reason = result.get("similar_issue_reason") or ""
            lines += ["", f"🔁 Похоже на issue #{result['similar_issue']}{': ' + reason if reason else ''}"]
        lines.append("")
    problems = conn.execute(
        "SELECT g.fingerprint FROM findings f JOIN problem_groups g ON g.id = f.group_id WHERE f.report_id = ?",
        (report_id,)).fetchall()
    if problems:
        labels = ", ".join(fingerprint.label(p["fingerprint"]) for p in problems[:5])
        n = len(problems)
        lines.append(f"В журналах: {n} {_plural(n, 'проблема', 'проблемы', 'проблем')} ({labels})")
    else:
        lines.append("Ошибок в журналах не найдено")

    if r["issue_number"]:
        lines += ["", f"Тикет #{r['issue_number']}: {r['issue_url'] or ''}".strip()]
        buttons: list[list[tuple[str, str]]] = []
    else:
        d = review.draft(conn, report_id)
        body = d["body"] if len(d["body"]) <= DRAFT_BODY_MAX else d["body"][:DRAFT_BODY_MAX] + "…"
        mark = " (правка автора)" if d.get("edited") else ""
        lines += ["", f"📝 Черновик тикета{mark}:", d["title"], body, "", REPLY_HINT]
        enhancement = ("💡 Тикет: доработка", f"rr:enh:{report_id}")
        bug = ("🐞 Тикет: ошибка", f"rr:bug:{report_id}")
        first = [bug, enhancement] if result.get("kind") == "problem" else [enhancement, bug]
        buttons = [first, [("Закрыть", f"rr:closed:{report_id}")]]
    by = "без LLM" if not llm else _analysis_by(row)
    lines += ["", f"Разбор: {by} · отчёт {report_id[:8]}"]
    return "\n".join(lines), buttons


def send_report(conn: sqlite3.Connection, report_id: str) -> bool:
    """Review (once) and send once (or skip when Telegram is not configured).
    Each screenshot follows as its own job: a failed one is retried alone."""
    if not telegram.configured():
        return False
    r = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if r is None or r["tg_message_id"] is not None or r["contact_status"] is not None:
        return False
    has_text = bool((json.loads(r["envelope_json"]).get("description") or "").strip())
    if has_text and review.latest_review(conn, report_id) is None:  # models never see the pictures
        review.run_review(conn, report_id)
    text, buttons = render_report(conn, report_id)
    message_id = telegram.send(text, buttons)
    with transaction(conn):
        conn.execute("UPDATE reports SET tg_message_id = ? WHERE id = ?", (message_id, report_id))
        now = utc_now()
        for index in range(len(screenshots(r))):
            conn.execute(
                "INSERT INTO jobs(kind, report_id, payload_json, run_after_utc, created_utc, updated_utc)"
                " VALUES ('notify_screenshot', ?, ?, ?, ?, ?)",
                (report_id, json.dumps({"index": index}), now, now, now))
    return True


def send_screenshot(settings: Settings, conn: sqlite3.Connection, report_id: str, index: int) -> bool:
    """One picture as a reply to the report message: only the author's private chat."""
    if not telegram.configured():
        return False
    r = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    shots = screenshots(r) if r is not None else []
    if index >= len(shots):
        return False
    shot = shots[index]
    image = archive.read_member(settings.reports_dir / report_id / "attachment.zip", shot["name"],
                                bundle.MAX_SCREENSHOT_BYTES)
    telegram.send_image(image, f"screenshot-{index + 1}.{bundle.IMAGE_EXTENSIONS[shot['type']]}", shot["type"],
                        f"📎 Скриншот {index + 1} из {len(shots)} · отчёт {report_id[:8]}", r["tg_message_id"])
    return True


def refresh_report(conn: sqlite3.Connection, report_id: str, outcome: str | None = None) -> None:
    """Re-render the report message in place (after a draft edit or an issue)."""
    r = conn.execute("SELECT tg_message_id FROM reports WHERE id = ?", (report_id,)).fetchone()
    if r is None or r["tg_message_id"] is None or not telegram.configured():
        return
    text, buttons = render_report(conn, report_id)
    telegram.edit(r["tg_message_id"], f"{text}\n\n— {outcome}" if outcome else text, buttons)


def set_contact_status(conn: sqlite3.Connection, report_id: str, status: str) -> str:
    if status not in CONTACT_STATUS_RU:
        raise ValueError(f"unknown status {status}")
    with transaction(conn):
        changed = conn.execute("UPDATE reports SET contact_status = ? WHERE id = ?",
                               (status, report_id)).rowcount
    if not changed:
        raise KeyError(report_id)
    return CONTACT_STATUS_RU[status]
