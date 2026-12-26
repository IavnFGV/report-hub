# Report Hub bundle format, version 1

Any application can be onboarded without hub code: it adds a `report-hub/`
folder to its own support archive (or, for server apps, sends the same
files without an archive). The hub reads only this folder; everything else in
the archive stays for humans and for the code-reading triage agent.

```
report.zip
├── report-hub/
│   ├── envelope.json    who/what/which code
│   ├── events.jsonl     what happened, one JSON object per line
│   └── screenshots/     optional pictures the user attached (01.png, 02.jpg, ...)
└── ... the application's own files (logs, diagnostics), untouched
```

Upload: `POST /v1/reports`, `Authorization: Bearer <app token>`,
`multipart/form-data` with `attachment` (the zip). Without an archive:
`manifest` (= envelope.json), `events` (= events.jsonl) and repeated
`screenshots` files as form fields.
Limits: 20 MB request; see `reporthub/config.py` for archive limits.

## envelope.json

```json
{
  "format": 1,
  "app": "video-descriptor",
  "version": "0.9.6",
  "build": 18,
  "kind": "bug",
  "description": "text written by the user",
  "created_utc": "2026-12-09T10:00:00Z",
  "contact": null,
  "installation_id": "3f1c2a9e-8d7b-4c55-9a51-0e6f2b7d4c10",
  "source": {
    "repo": "IavnFGV/video-descriptor",
    "ref": "v0.9.6-build.0018",
    "commit": "9ba608bc8aa80bbde92912a6bc5aa471ce554300"
  },
  "platform": {"os": "Windows-11-10.0.26100", "arch": "AMD64", "runtime": "Python 3.12.10"}
}
```

| Field | Required | Meaning |
|---|---|---|
| `format` | yes | `1` |
| `app` | yes | app id registered in the hub; must match the token |
| `version` | yes | version string shown to users |
| `build` | no | integer build number |
| `kind` | yes | `bug`, `feedback` or `crash` |
| `description` | no | user's text, up to 20 000 chars. Never copied into public issues. Anonymized, it goes to an LLM that judges whether it is a suggestion, a problem or a question and drafts a ticket; the text, the review and the draft go to the author's private Telegram chat, and an issue is created only by the author's button |
| `created_utc` | yes | ISO 8601 with timezone |
| `contact` | no | optional contact, stays in the hub |
| `installation_id` | no | random UUID created once per installation; no personal data. Lets the hub count affected installations |
| `source` | no | which code produced the report: GitHub `repo`, `ref` (tag/branch) and/or `commit` (40 hex). The triage agent reads this exact code. If omitted, the hub derives it from its registry (e.g. tag template) |
| `platform` | no | short strings, no host or user names |

Unknown fields are ignored (forward compatible).

## events.jsonl

UTF-8, one JSON object per line. Each line is one operation outcome.

```json
{"id": "job:9faadbb8cabe48f8982c0637ba7abb97", "time_utc": "2026-12-08T13:04:16Z",
 "status": "failed", "operation": "speech", "build": 17,
 "error": {"type": "FileNotFoundError",
           "message": "[Errno 2] No such file or directory: 'D:\\\\...\\\\.vad.json.x1.tmp'",
           "traceback": "Traceback (most recent call last):\n  File \"...\", line 623, in <module>\n..."},
 "user_message": "Распознавание прервано из-за ошибки обработчика.",
 "attributes": {"engine": "whisper-local", "device": "GPU"}}
{"id": "job:0130e203bd34497b9a084d4196e47e8c", "time_utc": "2026-12-08T12:10:00Z",
 "status": "succeeded", "operation": "speech", "build": 17}
```

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | **stable** id of the operation: the same job in a later report has the same id. The hub counts each id once per problem |
| `time_utc` | yes | when the operation finished (ISO 8601 with timezone) |
| `status` | yes | `failed` or `succeeded` (cancelled operations are not events) |
| `operation` | no | short kind of operation (`speech`, `postprocess`, `http`, ...) |
| `build` | no | build of the app **that ran the operation** (may differ from the envelope's build for old jobs); `null` if unknown |
| `error.type` | failed: at least one of type / message / traceback | exception class name (`FileNotFoundError`), or a stable error code |
| `error.message` | failed: see above | exception message |
| `error.traceback` | no | full Python traceback text as printed (`traceback.format_exception`), the one that failed the operation, up to 64 KB |
| `user_message` | no | error text as shown to the user |
| `attributes` | no | up to 20 small scalar values (engine, device, mode) |

Rules for applications:
- Failed events: include the traceback when there is one; it is what the hub
  fingerprints (exception type + the app's own frames).
- Succeeded events: include them (last 500 are enough). They let the hub say
  "no failures in N successful runs since — maybe already fixed".
- `start`, `ready`, `exit`, `state` and `place` are reserved for lines that tell
  how the app was run (its settings, its environment). They stay in the report
  for the developer and are not counted as successful runs.
- No secrets, prompts, transcripts or media content in any field. Paths may
  contain user names: the hub anonymizes them, but do not add more.
- Do not report a client closing an HTTP connection as a failure.

## screenshots/

Optional. Pictures the user attached to the message, sent in name order.

- PNG, JPEG or WebP, recognized by content, not by extension; at most 5
  pictures, 5 MB each; the whole request still has to fit into 20 MB.
- In an archive a bad picture (type, size, sixth and later) is skipped with a
  parse warning and the report is still accepted. As form fields the request
  is refused with `422`, so check before sending.
- A report with screenshots and an empty `description` is a valid message.
- The hub cannot anonymize a picture. Screenshots go only to the author's
  private Telegram chat, as replies to the report message: never to an LLM
  (it is told only how many there are) and never to a GitHub issue. File
  names are not forwarded.
- The application attaches only what the user added and saw, never a capture
  made on its own.

What to build in each application: `docs/client-screenshots.md`.

## Hub side

- Registry entry per app (`reporthub/apps.py`): own code markers (package
  names in traceback paths), GitHub repo, tag template for `source.ref`.
- Classification rules (bad input, external services, noise) apply to every
  app; an app may add its own rules in the registry.
- Archives without `report-hub/` are still accepted through legacy adapters
  (Video Descriptor support archives up to build 17).

## Ответы на загрузку

`201` принят · `200` с `duplicate: true` — этот архив уже был · `401` токен ·
`411` нет `Content-Length` · `413` больше 20 МБ · `422` архив не принят ·
`429` слишком часто (лимит на адрес в час и общий; заголовок `Retry-After`).
