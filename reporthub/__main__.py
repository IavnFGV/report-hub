"""Admin CLI: `python -m reporthub <command>`.

  serve                              run the intake API
  worker                             run the background worker
  run-queue                          process queued jobs until idle, then exit
  migrate                            create/upgrade the database
  token create <app> [--label] | list | revoke <id>
  analyze <zip> [--app ID] [--json]  parse an archive locally, no database
  validate <zip>                     check a report-hub/ bundle against the format
  parse <report_id>                  (re)parse a stored report into groups
  models list | stats | set <entry>... | catalog | sync
  group list [--all] | show <label|id> | fixed <label|id> [--build N] [--released]
        | ignore <label|id>
  triage <label|id>                  (re)run triage for a group now
  bot                                run the Telegram bot (buttons)
  notify <label|id> [--kind new|regression]   send the Telegram message now
  issue <label|id>                   create (or link) the GitHub issue now
  sync-issues                        poll GitHub for closed issues
  contact list [--all] | show <id prefix> | notify <id prefix>   the users' own words
                                                (notify: review and send to Telegram if not sent yet)
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from pathlib import Path

from . import db, fingerprint, models, parsing, tokens, triage
from .config import load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reporthub")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "worker", "bot", "run-queue", "migrate", "sync-issues"):
        sub.add_parser(name)

    token = sub.add_parser("token").add_subparsers(dest="action", required=True)
    create = token.add_parser("create")
    create.add_argument("app")
    create.add_argument("--label", default="")
    token.add_parser("list")
    token.add_parser("revoke").add_argument("id", type=int)

    analyze = sub.add_parser("analyze")
    analyze.add_argument("zip", type=Path)
    analyze.add_argument("--app", default="video-descriptor")
    analyze.add_argument("--json", action="store_true")
    sub.add_parser("parse").add_argument("report_id")
    sub.add_parser("validate").add_argument("zip", type=Path)

    mdl = sub.add_parser("models").add_subparsers(dest="action", required=True)
    mdl.add_parser("list")
    mdl.add_parser("stats")
    mdl.add_parser("catalog")
    mdl.add_parser("sync")
    mdl.add_parser("set").add_argument("entries", nargs="+")

    grp = sub.add_parser("group").add_subparsers(dest="action", required=True)
    grp.add_parser("list").add_argument("--all", action="store_true")
    grp.add_parser("show").add_argument("group")
    fixed = grp.add_parser("fixed")
    fixed.add_argument("group")
    fixed.add_argument("--build", type=int)
    fixed.add_argument("--released", action="store_true",
                       help="the fix is already in the latest build seen")
    grp.add_parser("ignore").add_argument("group")

    sub.add_parser("triage").add_argument("group")
    note = sub.add_parser("notify")
    note.add_argument("group")
    note.add_argument("--kind", default="new", choices=["new", "regression"])
    sub.add_parser("issue").add_argument("group")

    contact = sub.add_parser("contact").add_subparsers(dest="action", required=True)
    contact.add_parser("list").add_argument("--all", action="store_true",
                                            help="include closed messages")
    contact.add_parser("show").add_argument("report")
    contact.add_parser("notify").add_argument("report")
    return parser


def find_group(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    if ref.isdigit():
        row = conn.execute("SELECT * FROM problem_groups WHERE id = ?", (int(ref),)).fetchone()
        if row:
            return row
    prefix = ref.removeprefix("rh:")
    rows = conn.execute("SELECT * FROM problem_groups WHERE fingerprint LIKE ?", (prefix + "%",)).fetchall()
    if len(rows) != 1:
        raise SystemExit(f"group not found or ambiguous: {ref}")
    return rows[0]


def print_problems(problems) -> None:
    for p in problems:
        jobs = ",".join(j[:8] for j in p.jobs) or ",".join(p.sources)
        print(f"{p.label}\t{p.klass}\t{p.count}\t{p.title}\t[{jobs}]")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings()

    if args.command == "serve":
        from .api import main as serve

        serve()
        return 0
    if args.command == "worker":
        from .worker import main as work

        work()
        return 0
    if args.command == "bot":
        from .bot import main as run_bot

        run_bot()
        return 0
    if args.command == "analyze":
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        problems = parsing.extract_and_analyze(settings, args.app, args.zip, uuid.uuid4().hex)
        if args.json:
            print(json.dumps([p.to_dict() for p in problems], ensure_ascii=False, indent=2))
        else:
            print_problems(problems)
        return 0
    if args.command == "validate":
        from .bundle import validate_zip

        result = validate_zip(args.zip)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.command == "models" and args.action == "catalog":
        for m in models.fetch_free_text_models():
            print(f"{m['entry']}\t{m['context_length']}\t{m['name']}")
        return 0

    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    db.migrate(settings.db_path)
    if args.command == "migrate":
        return 0
    conn = db.connect(settings.db_path)
    try:
        return dispatch(args, settings, conn)
    finally:
        conn.close()


def dispatch(args, settings, conn: sqlite3.Connection) -> int:
    if args.command == "run-queue":
        from .worker import recover_running, run_until_idle

        recover_running(conn)
        print(f"processed {run_until_idle(settings, conn)} job(s)")
    elif args.command == "parse":
        print_problems(parsing.process_report(settings, conn, args.report_id))
    elif args.command == "token":
        if args.action == "create":
            print(tokens.create_token(conn, args.app, args.label))
        elif args.action == "list":
            for row in tokens.list_tokens(conn):
                state = f"revoked {row['revoked_utc']}" if row["revoked_utc"] else "active"
                print(f"{row['id']}\t{row['app_id']}\t{row['label']}\t{row['created_utc']}\t{state}")
        elif not tokens.revoke_token(conn, args.id):
            print("no such active token", file=sys.stderr)
            return 1
    elif args.command == "models":
        if args.action == "list":
            print("\n".join(models.get_queue(conn)))
        elif args.action == "set":
            print("\n".join(models.set_queue(conn, args.entries)))
        elif args.action == "stats":
            print(json.dumps(models.get_stats(conn), ensure_ascii=False, indent=2))
        elif args.action == "sync":
            available = [m["entry"] for m in models.fetch_free_text_models()]
            print(json.dumps(models.sync_queue(conn, available), ensure_ascii=False, indent=2))
    elif args.command == "group":
        return group_command(args, conn)
    elif args.command == "triage":
        group = find_group(conn, args.group)
        outcome = triage.run_triage(conn, group["id"])
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
    elif args.command == "notify":
        from . import notify

        print("sent" if notify.send_group(conn, find_group(conn, args.group)["id"], args.kind)
              else "not sent (Telegram not configured or already decided)")
    elif args.command == "issue":
        from . import actions

        print(json.dumps(actions.create_issue(conn, find_group(conn, args.group)["id"]), ensure_ascii=False))
    elif args.command == "sync-issues":
        from . import actions

        print(json.dumps(actions.sync_issues(conn), ensure_ascii=False))
    elif args.command == "contact":
        return contact_command(args, conn)
    return 0


def contact_command(args, conn: sqlite3.Connection) -> int:
    """Reports with the user's own words (sent to Telegram for review)."""
    from . import notify

    if args.action == "list":
        where = "" if args.all else " AND (contact_status IS NULL OR contact_status != 'closed')"
        for r in conn.execute("SELECT * FROM reports WHERE tg_message_id IS NOT NULL"
                              f"{where} ORDER BY received_utc"):
            text = (json.loads(r["envelope_json"]).get("description") or "").strip().replace("\n", " ")
            print(f"{r['id'][:8]}\t{r['received_utc'][:16]}\t{r['contact_status'] or 'new'}\t"
                  f"{r['app_version']}\t{text[:80]}")
        return 0
    rows = conn.execute("SELECT * FROM reports WHERE id LIKE ?", (args.report + "%",)).fetchall()
    if len(rows) != 1:
        raise SystemExit(f"report not found or ambiguous: {args.report}")
    r = rows[0]
    if args.action == "notify":
        if r["status"] != "parsed" or not notify.has_message(r):
            raise SystemExit("report is not parsed or has neither a description nor screenshots")
        now = db.utc_now()
        with db.transaction(conn):
            conn.execute("INSERT INTO jobs(kind, report_id, run_after_utc, created_utc, updated_utc)"
                         " VALUES ('notify_report', ?, ?, ?, ?)", (r["id"], now, now, now))
        print(f"queued notify_report for {r['id']}")
        return 0
    print(f"{r['id']} · {r['app_id']} {r['app_version']} · {r['received_utc']} · "
          f"{r['contact_status'] or 'new'}\n")
    print(json.loads(r["envelope_json"]).get("description") or "")
    for shot in notify.screenshots(r):
        print(f"[{shot['name']} · {shot['type']} · {shot['size']} bytes]")
    return 0


def group_command(args, conn: sqlite3.Connection) -> int:
    if args.action == "list":
        where = "" if args.all else " WHERE status NOT IN ('known', 'ignored')"
        for g in conn.execute(f"SELECT * FROM problem_groups{where} ORDER BY id"):
            print(f"{g['id']}\t{fingerprint.label(g['fingerprint'])}\t{g['status']}\t{g['class']}\t"
                  f"{g['occurrence_count']}/{g['report_count']}/{g['installation_count']}\t{g['title']}")
        return 0
    group = find_group(conn, args.group)
    if args.action == "show":
        row = triage.latest_triage(conn, group["id"])
        print(json.dumps({
            "group": dict(group),
            "triage": json.loads(row["result_json"]) if row else None,
            "triage_source": row["source"] if row else None,
            "triage_model": row["model"] if row else None,
            "triage_attempts": json.loads(row["attempts_json"]) if row else None,
        }, ensure_ascii=False, indent=2))
        draft = triage.issue_draft(conn, group["id"])
        print(f"\n=== issue draft: {draft['title']}  {draft['labels']}\n{draft['body']}")
    elif args.action == "fixed":
        build = parsing.mark_fixed(conn, group["id"], args.build, args.released)
        print(f"fixed in build {build}")
    elif args.action == "ignore":
        parsing.set_status(conn, group["id"], "ignored")
    return 0


if __name__ == "__main__":
    sys.exit(main())
