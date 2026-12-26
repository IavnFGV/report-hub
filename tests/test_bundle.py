from __future__ import annotations

import json
import time

import pytest

from reporthub import bundle, db, parsing, tokens, worker

from conftest import make_zip
from test_api import post
from vd_fixture import GEMINI_503, MOOV, recursion_traceback, vd_archive

FINISHED = "2026-12-08T13:04:16+00:00"


def envelope(app="video-descriptor", build=18, **extra) -> dict:
    data = {"format": 1, "app": app, "version": "0.9.6", "build": build, "kind": "bug",
            "description": "private user text", "created_utc": "2026-12-09T10:00:00Z",
            "installation_id": "inst-1"}
    data.update(extra)
    return data


def failed(event_id, traceback=None, message=None, etype=None, build=17, when=FINISHED, user_message=None):
    error = {k: v for k, v in (("type", etype), ("message", message), ("traceback", traceback)) if v}
    return {"id": event_id, "time_utc": when, "status": "failed", "operation": "speech",
            "build": build, "error": error, "user_message": user_message}


def ok(event_id, when="2026-12-08T14:00:00+00:00", build=17):
    return {"id": event_id, "time_utc": when, "status": "succeeded", "operation": "speech", "build": build}


def jsonl(events) -> str:
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"


def bundle_zip(events, env=None, extra_members=None) -> bytes:
    members = {"report-hub/envelope.json": json.dumps(env or envelope()),
               "report-hub/events.jsonl": events if isinstance(events, str) else jsonl(events)}
    members.update(extra_members or {})
    return make_zip(members)


VD_EVENTS = [
    failed("job:9faadbb8", recursion_traceback(3), user_message="Распознавание прервано"),
    failed("job:ebcc793a", recursion_traceback(4)),
    failed("job:1532bc22", recursion_traceback(2, line_shift=2)),
    failed("job:8d9ac40d", MOOV),
    failed("job:c6ed17bf", message=GEMINI_503),
    ok("job:0130e203"),
]


def analyze(settings, tmp_path, data: bytes, app="video-descriptor"):
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "b.zip"
    path.write_bytes(data)
    return parsing.extract_and_scan(settings, app, path, "t")


def test_bundle_groups_match_legacy_fingerprints(settings, tmp_path):
    _, legacy = analyze(settings, tmp_path, vd_archive())
    # The legacy files are still in the archive, but report-hub/ wins.
    scan, new = analyze(settings, tmp_path, bundle_zip(VD_EVENTS, extra_members={"report.json": "{}"}))
    by_class = {p.klass: p for p in new}
    assert by_class["code_bug"].count == 3
    assert by_class["bad_input"].rule == "bad-input/moov-atom"
    assert by_class["external_service"].rule == "external/http-5xx"
    legacy_fps = {p.fingerprint for p in legacy}
    assert {p.fingerprint for p in new} <= legacy_fps
    assert scan.installation == "inst-1" and scan.warnings == []
    assert by_class["code_bug"].successes_after_last == 1


def test_journal_lines_are_not_successful_runs(settings, tmp_path):
    lines = [dict(ok(f"j{i}"), operation=name) for i, name in enumerate(["start", "ready", "exit", "state", "place"])]
    _, [problem] = analyze(settings, tmp_path, bundle_zip([failed("e1", message="disk full", etype="OSError"), *lines]))
    assert problem.successes_after_last == 0
    _, [problem] = analyze(settings, tmp_path, bundle_zip([failed("e1", message="disk full", etype="OSError"), *lines, ok("job")]))
    assert problem.successes_after_last == 1


def test_event_without_traceback_uses_type_and_message(settings, tmp_path):
    events = [failed("e1", message="disk full", etype="OSError"),
              failed("e2", message="disk full", etype="OSError")]
    _, problems = analyze(settings, tmp_path, bundle_zip(events))
    [p] = problems
    assert p.count == 2 and p.klass == "unknown" and p.message == "OSError: disk full"


def test_invalid_lines_become_warnings(settings, tmp_path):
    text = jsonl(VD_EVENTS[:1]) + "not json\n" + json.dumps({"id": "x", "status": "failed",
                                                              "time_utc": FINISHED}) + "\n"
    scan, problems = analyze(settings, tmp_path, bundle_zip(text))
    assert len(problems) == 1
    assert [w.split(":")[0] for w in scan.warnings] == ["line 2", "line 3"]


def test_unregistered_app_works_with_generic_rules(settings, tmp_path):
    _, problems = analyze(settings, tmp_path, bundle_zip(VD_EVENTS, env=envelope(app="newapp")), app="newapp")
    classes = {p.klass for p in problems}
    # No own-code markers for an unknown app: tracebacks are "unknown", rules still work.
    assert "code_bug" not in classes and {"bad_input", "external_service"} <= classes


# --- intake ---------------------------------------------------------------------

def other_token(settings, app):
    conn = db.connect(settings.db_path)
    try:
        return tokens.create_token(conn, app)
    finally:
        conn.close()


def test_intake_takes_envelope_from_bundle_for_any_app(client, settings, conn):
    token = other_token(settings, "newapp")
    resp = post(client, token, attachment=bundle_zip(VD_EVENTS, env=envelope(app="newapp")))
    assert resp.status_code == 201, resp.text
    row = conn.execute("SELECT * FROM reports").fetchone()
    assert (row["app_version"], row["app_build"], row["envelope_source"]) == ("0.9.6", 18, "derived")


def test_events_field_without_archive(client, settings, conn):
    token = other_token(settings, "englishbot")
    manifest = json.dumps(envelope(app="englishbot", build=None))
    events = jsonl([failed("update:1", message="boom", etype="RuntimeError")])
    first = client.post("/v1/reports", data={"manifest": manifest, "events": events},
                        headers={"Authorization": f"Bearer {token}"})
    second = client.post("/v1/reports", data={"manifest": manifest, "events": events},
                         headers={"Authorization": f"Bearer {token}"})
    assert first.status_code == 201, first.text
    assert second.json() == {"id": first.json()["id"], "duplicate": True}
    worker.run_until_idle(settings, conn)
    group = conn.execute("SELECT * FROM problem_groups").fetchone()
    assert group["occurrence_count"] == 1 and group["installation_count"] == 1


def test_events_field_validation(client, settings):
    token = other_token(settings, "englishbot")
    headers = {"Authorization": f"Bearer {token}"}
    manifest = json.dumps(envelope(app="englishbot"))
    bad = client.post("/v1/reports", data={"manifest": manifest, "events": "nope\n"}, headers=headers)
    assert bad.status_code == 422 and "line 1" in bad.json()["detail"]
    alone = client.post("/v1/reports", data={"events": jsonl(VD_EVENTS)}, headers=headers)
    assert alone.status_code == 400


# --- builds and source ----------------------------------------------------------

def test_event_build_decides_regression(client, token, conn, settings):
    post(client, token, attachment=bundle_zip(VD_EVENTS, env=envelope(build=17)))
    worker.run_until_idle(settings, conn)
    group = conn.execute("SELECT * FROM problem_groups WHERE class = 'code_bug'").fetchone()
    parsing.mark_fixed(conn, group["id"], build=18)
    later = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))

    def send(event_id, build):
        post(client, token, attachment=bundle_zip([failed(event_id, recursion_traceback(3), build=build,
                                                          when=later)], env=envelope(build=18)))
        worker.run_until_idle(settings, conn)
        return conn.execute("SELECT status FROM problem_groups WHERE id = ?", (group["id"],)).fetchone()[0]

    # Report from build 18, but the job itself ran on build 17: not a regression.
    assert send("job:old-build", 17) == "fixed"
    assert send("job:new-build", 18) == "regression"


def test_report_source(client, token, conn, settings):
    post(client, token, attachment=vd_archive())  # legacy: no source -> tag from registry
    post(client, token, attachment=bundle_zip(VD_EVENTS, env=envelope(
        source={"repo": "IavnFGV/video-descriptor", "commit": "9ba608bc8aa80bbde92912a6bc5aa471ce554300"})))
    worker.run_until_idle(settings, conn)
    sources = [json.loads(r[0]) for r in conn.execute("SELECT source_json FROM reports ORDER BY received_utc, id")]
    assert {"repo": "IavnFGV/video-descriptor", "ref": "v0.9.5-build.0017"} in sources
    assert {"repo": "IavnFGV/video-descriptor", "commit": "9ba608bc8aa80bbde92912a6bc5aa471ce554300"} in sources


# --- validator ------------------------------------------------------------------

def test_validate_zip(tmp_path):
    good = tmp_path / "good.zip"
    good.write_bytes(bundle_zip(VD_EVENTS, env=envelope(source={"repo": "a/b", "ref": "v1"})))
    result = bundle.validate_zip(good)
    assert result["ok"] and result["events"] == {"failed": 5, "succeeded": 1}
    assert result["failed_with_traceback"] == 4
    assert "description" not in result["envelope"]

    bad = tmp_path / "bad.zip"
    bad.write_bytes(bundle_zip(jsonl(VD_EVENTS) + '{"id": "x"}\n', env=dict(envelope(), kind="oops")))
    result = bundle.validate_zip(bad)
    assert not result["ok"]
    assert any(e.startswith("envelope:") for e in result["errors"])
    assert any(e.startswith("line 7:") for e in result["errors"])

    missing = tmp_path / "missing.zip"
    missing.write_bytes(make_zip({"report.json": "{}"}))
    assert not bundle.validate_zip(missing)["ok"]


@pytest.mark.parametrize("event", [
    {"id": "x", "time_utc": "2026-12-08T13:04:16", "status": "succeeded"},  # no timezone
    {"id": "x", "time_utc": FINISHED, "status": "cancelled"},
    {"id": "", "time_utc": FINISHED, "status": "succeeded"},
    {"id": "x", "time_utc": FINISHED, "status": "failed", "error": {}},
])
def test_event_rules(event):
    _, errors = bundle.parse_events(json.dumps(event))
    assert errors
