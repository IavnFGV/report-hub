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
- `docs/report-format.md` — the bundle contract (`report-hub/envelope.json` +
  `events.jsonl`) every app follows; `reporthub/bundle.py` — its models, the
  generic adapter, `make_zip`, `validate_zip`
- `docs/client-screenshots.md` — what each app has to do to attach screenshots
- `reporthub/apps.py` — app registry: own-code markers, repo, tag template,
  app-specific rules. Onboarding an app = an entry here
- `reporthub/anonymize.py` — scrub user names (learned from profile paths),
  emails, keys/tokens; everything stored in findings is scrubbed
- `reporthub/tracebacks.py` — best-effort traceback extraction from logs,
  frame → stable module name (own code via adapter markers), recursion collapse
- `reporthub/fingerprint.py` — group keys: `tb|type|own frames` (no line numbers,
  paths, depth), `rule|<id>`, `msg|<normalized text>`; label `rh:<12 hex>`
- `reporthub/rules.py` — classes `code_bug`, `bad_input`, `external_service`,
  `noise`, `unknown`; first matching rule wins and becomes the group key
- `reporthub/analysis.py` — occurrences → problems; `report-hub/` folder wins,
  else a legacy adapter from `reporthub/adapters/` (`video_descriptor.py`:
  archives up to build 17)
- `reporthub/parsing.py` — extract, analyze, store groups/findings (idempotent);
  unique `occurrences` per (group, key); group lifecycle (`new`/`known`,
  `mark_fixed`, regression check), `group_events` for notifications
- `reporthub/models.py` — model queue (`openrouter:<id>:free` only), stats,
  catalog sync; mirrors EnglishBot `ai_models.py`
- `reporthub/triage.py` — LLM triage: context (anonymized, no raw logs, no
  user description), strict `TriageResult`, model chain, fallback, scrubbing
  of model output (no @mentions / clickable links), `issue_draft()` built by the hub
- `reporthub/codex.py` + `infra/codex-triager/` — Codex CLI (ChatGPT
  subscription) in an isolated container: shared-folder jobs, heartbeat;
  the container is Codex's sandbox (`--dangerously-bypass-approvals-and-sandbox`:
  read-only root, sources `:ro`, only the internal network `egress-report-hub-codex`
  (infra-vps egress profile `report-hub-codex`) whose way out is infra-vps' `egress-proxy`, OpenAI domains only; the triager refuses
  jobs if it can reach the internet directly); `reporthub/sources.py` fetches
  the reported version's code (only the app's registered repo, public tarball)
- `reporthub/github.py`, `reporthub/telegram.py` — stdlib API clients
  (base URLs overridable: `REPORT_HUB_GITHUB_API`, `REPORT_HUB_TELEGRAM_API`)
- `reporthub/actions.py` — decisions on a group: create/link issue (label
  `rh:<hex>` is the dedupe key on GitHub), already fixed, ignore, reopen,
  `sync_issues` (closed completed → fixed, not_planned → ignored),
  `link_issue` (to the issue triage found similar; closed → reopened)
- `reporthub/review.py` — LLM review of the user's own words (every report
  with a description): kind (suggestion/problem/question), tone, suggestion,
  thoughts, ticket draft; same model chain as triage (`triage.run_chain`);
  the draft lives in `reports.draft_json`, the author's reply replaces it
- `reporthub/notify.py` — Telegram text + buttons (`rh:<action>:<group>`),
  plain text only; a report with a description becomes a message with the
  review, the draft and `rr:<enh|bug|closed>:<report>` buttons; `enh`/`bug`
  create an issue from the draft (`actions.create_report_issue`, labels
  `enhancement`/`bug`); old `rr:problem|idea` buttons only set the status;
  `reporthub/bot.py` — long polling, allowed users/chat only
- `reporthub/worker.py` — SQLite job queue (`parse`, `triage`, `notify`,
  `notify_report` (review + send), `notify_screenshot` (one picture as a reply
  to the report message, retried alone), `github_sync` every 30 min); unknown kinds
  stay pending; retries with backoff; `recover_running` on start
- `reporthub/api.py` — FastAPI: `GET /health`, `POST /v1/reports`
- `reporthub/upload.py` — stdlib-only CLI uploader (token from `REPORT_HUB_TOKEN`)
- `reporthub/__main__.py` — admin CLI: `serve`, `worker`, `run-queue`, `migrate`,
  `token …`, `analyze <zip>` (no DB), `parse <id>`, `models …`, `group …`, `triage <label>`,
  `contact list|show|notify <id>` (notify: review and send an unsent report)

Data dir (`REPORT_HUB_DATA_DIR`, `/data` in the container,
`/srv/services/report-hub` on the server): `report-hub.sqlite3`,
`reports/<id>/attachment.zip`, `tmp/` (upload spool, same filesystem).

## Commands
- CI/CD: `.github/workflows/ci.yml` (tests, pip-audit, both images; `deploy` on
  `main` over SSH, secrets `VPS_*`); service card `infra/service.env`; backups:
  `reporthub/backup.py` + `infra/scheduled-tasks/backup-to-drive-sync.sh`
- Tests: `python -m pytest` (venv: `uv venv && uv pip install -r requirements-dev.txt`)
- Local stack: `docker network create edge && docker network create --internal egress-report-hub-codex` (once), then
  `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build`
  → `http://127.0.0.1:8080`, data in `./.data`
- Token (local stack): `docker compose ... exec api python -m reporthub token create <app>`
- Token (server, `ssh vps1`): `docker exec report-hub-api-1 python -m reporthub token create <app> --label <label>`.
  The compose stack is `/opt/dockge/stacks/report-hub`; `/srv/services/report-hub`
  holds only data, so `docker compose` there fails with "no configuration file".
  The command prints only the token: pipe it straight into its consumer
  (e.g. `gh secret set`) and check it is non-empty first.
- Upload: `REPORT_HUB_TOKEN=... python -m reporthub.upload --url <base>/v1/reports --file report.zip [--manifest m.json]`

## Rules
- Real user archives and any user data never go to git; test fixtures are
  synthetic (built in `tests/conftest.py`). `*.zip` is git-ignored.
- Secrets: committed only encrypted in `deploy/secrets.env` (`enc:` with the
  infra-vps master key, `~/projects/infra-vps/scripts/encrypt-value.sh`); the
  deploy renders `.env` via `deploy/render-env.sh`. Never print plain values.
  The repo is public: if the master key leaks, rotate the tokens themselves.
- Report contents are untrusted input (archives, manifests, and later the LLM).
- The user's description never goes to GitHub issues and never with raw logs.
  It leaves the hub only (1) to the author's private Telegram chat
  (`TELEGRAM_CHAT_ID`) and (2) anonymized (`anonymize.py`) to the review model
  queue (author's decision 2026-12-10: ideas sent as bugs must not be lost).
  A public issue from a report is created only by the author's button, from
  the draft the author has seen; the draft must not quote the user verbatim.
- Screenshots (`report-hub/screenshots/`) cannot be anonymized: only to the
  author's private Telegram chat, never to an LLM (only their number) or GitHub.
- VPS contract (infra-vps): compose without `container_name`, `expose` not
  `ports`, external network `edge`, alias `report-hub-app`; `SECURITY_REFRESH`
  build arg before the `apt-get upgrade` layer; nginx body limit 20m.
- Code, comments and identifiers in English; docs for the author in Russian.
- Task branches, meaningful commits; push only when the author asks.
- After each completed task: update `CHANGELOG.md` and the state line in `PLAN.md`.
- Content for the author's channel: after each stage (or any notable finding,
  number, failure or author's question) append raw material to
  `~/projects/channel/posts/report-hub-materials.md` (private repo, Russian,
  facts and numbers, no secrets/user data) and commit it there.

## Traps
- Tests must never reach GitHub/Telegram: `tests/test_stage4.py` points both
  base URLs at an in-process fake; the bot token is part of the Telegram URL,
  so client errors never include the URL.
- `source` in an envelope is untrusted: code is fetched only from the repo in
  `reporthub/apps.py`, never from an arbitrary repo named by a report.
- The Codex container holds the ChatGPT login (`~/.codex/auth.json`) and runs
  commands from a model that reads untrusted text: keep it free of hub
  secrets and never attach it to any network but `egress-report-hub-codex` (that would open a
  direct way out for the login). Codex's own bubblewrap sandbox cannot start
  in Docker here (user namespaces denied by Docker seccomp and Ubuntu
  AppArmor). Model output is scrubbed (JWT/keys) before storage.
- Tests must never reach OpenRouter: `tests/test_triage.py` replaces the
  transport with a function that fails; pass `transport=` explicitly.
- Changing normalization or signature rules changes fingerprints and splits
  existing groups (and their GitHub labels): bump `fingerprint.VERSION`
  deliberately and plan a migration of groups.
- Byte-replacing inside a zip does nothing (it is compressed): build test
  archives from members (`tests/vd_fixture.py`).
- `sqlite3.executescript()` commits implicitly; migrations run statement by
  statement inside `BEGIN IMMEDIATE` (no `;` inside string literals).
- Local Docker is Docker Desktop (Windows `docker.exe` from WSL); start it
  before `docker compose`.
