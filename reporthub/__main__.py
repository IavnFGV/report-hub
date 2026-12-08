"""Admin CLI: `python -m reporthub <command>`.

  serve                         run the intake API
  migrate                       create/upgrade the database
  token create <app> [--label]  print a new upload token (shown once)
  token list
  token revoke <id>
"""

from __future__ import annotations

import argparse
import sys

from . import db, tokens
from .config import load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reporthub")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    sub.add_parser("migrate")
    token = sub.add_parser("token").add_subparsers(dest="action", required=True)
    create = token.add_parser("create")
    create.add_argument("app")
    create.add_argument("--label", default="")
    token.add_parser("list")
    revoke = token.add_parser("revoke")
    revoke.add_argument("id", type=int)
    args = parser.parse_args(argv)

    if args.command == "serve":
        from .api import main as serve

        serve()
        return 0

    settings = load_settings()
    db.migrate(settings.db_path)
    if args.command == "migrate":
        return 0

    conn = db.connect(settings.db_path)
    try:
        if args.action == "create":
            print(tokens.create_token(conn, args.app, args.label))
        elif args.action == "list":
            for row in tokens.list_tokens(conn):
                state = f"revoked {row['revoked_utc']}" if row["revoked_utc"] else "active"
                print(f"{row['id']}\t{row['app_id']}\t{row['label']}\t{row['created_utc']}\t{state}")
        elif args.action == "revoke":
            if not tokens.revoke_token(conn, args.id):
                print("no such active token", file=sys.stderr)
                return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
