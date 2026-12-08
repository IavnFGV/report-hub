# Report Hub — guidance for agents

## What this is
A service on the VPS (`ssh vps1`) that receives problem reports and feedback
from the author's apps (Video Descriptor, EnglishBot, ...) in one envelope
format, stores them, groups duplicates by a deterministic fingerprint, runs an
LLM triage (OpenRouter `:free`) and, after confirmation in Telegram, files a
GitHub issue. Reliability first: the deterministic core works without an LLM.

## Read this first
1. `AGENTS.md` (this file)
2. `PLAN.md` — goals, acceptance, stages, open decisions
3. `CHANGELOG.md` — what is done, newest first

## Layout
- `reporthub/config.py` — settings from env (`REPORT_HUB_*`), archive limits
- `reporthub/db.py` — SQLite schema as an append-only `MIGRATIONS` list
  (`PRAGMA user_version`); never edit an applied migration, add a new one
- `reporthub/tokens.py` — per-app upload tokens (only SHA-256 stored)
- `reporthub/envelope.py` — envelope v1 (pydantic) + derivation from known
  archive formats (`DERIVERS`, e.g. Video Descriptor `report.json`)
- `reporthub/archive.py` — safe zip inspection/extraction (limits, no `..`,
  no absolute paths, no symlinks, ratio check, re-check of real sizes)
- `reporthub/intake.py` — accept a report: validate, dedupe by attachment
  hash per app, store, enqueue a `parse` job. No HTTP here
- `reporthub/api.py` — FastAPI: `GET /health`, `POST /v1/reports`
- `reporthub/upload.py` — stdlib-only CLI uploader (token from `REPORT_HUB_TOKEN`)
- `reporthub/__main__.py` — admin CLI: `serve`, `migrate`, `token create|list|revoke`

Data dir (`REPORT_HUB_DATA_DIR`, `/data` in the container,
`/srv/services/report-hub` on the server): `report-hub.sqlite3`,
`reports/<id>/attachment.zip`, `tmp/` (upload spool, same filesystem).

## Commands
- Tests: `python -m pytest` (venv: `uv venv && uv pip install -r requirements-dev.txt`)
- Local stack: `docker network create edge` (once), then
  `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build`
  → `http://127.0.0.1:8080`, data in `./.data`
- Token: `docker compose ... exec api python -m reporthub token create <app>`
- Upload: `REPORT_HUB_TOKEN=... python -m reporthub.upload --url <base>/v1/reports --file report.zip [--manifest m.json]`

## Rules
- Real user archives and any user data never go to git; test fixtures are
  synthetic (built in `tests/conftest.py`). `*.zip` is git-ignored.
- Secrets only in `.env` on the server; never print them in chat or logs.
- Report contents are untrusted input (archives, manifests, and later the LLM).
- The user's description never leaves the hub (not in issues, not to LLMs).
- VPS contract (infra-vps): compose without `container_name`, `expose` not
  `ports`, external network `edge`, alias `report-hub-app`; `SECURITY_REFRESH`
  build arg before the `apt-get upgrade` layer; nginx body limit 20m.
- Code, comments and identifiers in English; docs for the author in Russian.
- Task branches, meaningful commits; push only when the author asks.
- After each completed task: update `CHANGELOG.md` and the state line in `PLAN.md`.

## Traps
- `sqlite3.executescript()` commits implicitly; migrations run statement by
  statement inside `BEGIN IMMEDIATE` (no `;` inside string literals).
- Local Docker is Docker Desktop (Windows `docker.exe` from WSL); start it
  before `docker compose`.
