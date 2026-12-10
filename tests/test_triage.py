from __future__ import annotations

import json
import time

import pytest

from reporthub import fingerprint, models, parsing, triage, worker

from test_api import post
from vd_fixture import vd_archive, vd_single_failure

VALID = {
    "summary": "Задание падает при записи vad.json: путь длиннее MAX_PATH",
    "class": "code_bug",
    "severity": "high",
    "module": "video_descriptor/speech_devices.py",
    "root_cause": "Вложенные папки recover() удлиняют путь до 265 символов.",
    "fix_directions": ["плоские папки восстановления", "OSError -> unresolved_entry"],
    "confidence": 0.8,
    "duplicate_of": None,
    "issue": {"title": "MAX_PATH при восстановлении участка", "body_markdown": "Разбор."},
}


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("REPORT_HUB_AI_MODELS", raising=False)
    monkeypatch.delenv("REPORT_HUB_CODEX_DIR", raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("real network call in tests")

    monkeypatch.setattr(triage, "openrouter_transport", refuse)


def upload_and_parse(client, token, settings, conn, data: bytes) -> str:
    report_id = post(client, token, attachment=data).json()["id"]
    claimed = worker.claim(conn, ["parse"])
    assert claimed["report_id"] == report_id
    parsing.process_report(settings, conn, report_id)
    conn.execute("UPDATE jobs SET status = 'done' WHERE id = ?", (claimed["id"],))
    return report_id


def code_bug_group(conn):
    return conn.execute("SELECT * FROM problem_groups WHERE class = 'code_bug'").fetchone()


def fake_transport(answers: dict[str, str]):
    calls = []

    def transport(entry, messages, api_key):
        calls.append(entry)
        assert api_key == "test-key"
        assert "private user text" not in messages[1]["content"]
        assert "alice" not in messages[1]["content"]
        return answers[entry]

    transport.calls = calls
    return transport


# --- lifecycle on parse ---------------------------------------------------------

def test_new_groups_get_triage_jobs_known_ones_do_not(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    statuses = {r["class"]: r["status"] for r in conn.execute("SELECT * FROM problem_groups")}
    assert statuses["code_bug"] == "new" and statuses["unknown"] == "new"
    assert statuses["bad_input"] == statuses["external_service"] == statuses["noise"] == "known"
    triaged = {r["group_id"] for r in conn.execute("SELECT group_id FROM jobs WHERE kind = 'triage'")}
    needing = {r["id"] for r in conn.execute("SELECT id FROM problem_groups WHERE status = 'new'")}
    assert triaged == needing


def test_known_fingerprint_in_next_report_is_quiet(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    jobs_before = conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'triage'").fetchone()[0]
    upload_and_parse(client, token, settings, conn, vd_archive(user="carol"))
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'triage'").fetchone()[0] == jobs_before
    assert code_bug_group(conn)["report_count"] == 2


def test_regression_rules(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())  # build 17
    group = code_bug_group(conn)
    assert parsing.mark_fixed(conn, group["id"]) == 18  # next after latest seen

    def status():
        return code_bug_group(conn)["status"]

    later = time.time() + 3600
    # Old archive again: same jobs -> history.
    upload_and_parse(client, token, settings, conn, vd_archive(user="dave"))
    assert status() == "fixed"
    # New job, but it ran before the fix.
    upload_and_parse(client, token, settings, conn, vd_single_failure("a" * 32, 18, 1796000000.0))
    assert status() == "fixed"
    # New job after the fix, but on the old build.
    upload_and_parse(client, token, settings, conn, vd_single_failure("b" * 32, 17, later))
    assert status() == "fixed"
    # New job after the fix on a build that has it -> regression.
    upload_and_parse(client, token, settings, conn, vd_single_failure("c" * 32, 18, later))
    assert status() == "regression"
    events = [r["kind"] for r in conn.execute(
        "SELECT kind FROM group_events WHERE group_id = ? ORDER BY id", (group["id"],))]
    assert events == ["new_group", "fixed", "regression"]


def test_mark_fixed_already_released(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    assert parsing.mark_fixed(conn, code_bug_group(conn)["id"], already_released=True) == 17


# --- triage ---------------------------------------------------------------------

def test_fallback_without_key(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    group = code_bug_group(conn)
    outcome = triage.run_triage(conn, group["id"])
    assert outcome["source"] == "fallback"
    errors = [a["error"] for a in outcome["attempts"]]
    assert errors[0] == "codex is not configured (REPORT_HUB_CODEX_DIR)"
    assert set(errors[1:]) == {"OPENROUTER_API_KEY is not set"}
    assert code_bug_group(conn)["status"] == "triaged"
    draft = triage.issue_draft(conn, group["id"])
    assert fingerprint.label(group["fingerprint"]) in draft["labels"]
    assert "video_descriptor.atomic_file:write_text" in draft["body"]
    assert "build 17" in draft["body"] and "265" not in draft["title"]
    assert "alice" not in draft["body"] and "private user text" not in draft["body"]


def test_model_chain_skips_invalid_answers(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    models.set_queue(conn, ["a/bad:free", "openrouter:b/good:free"])
    answer = dict(VALID, duplicate_of="rh:doesnotexist")
    answer["issue"] = {
        "title": "Ping @someone",
        "body_markdown": "See https://evil.example/x and mail me at bob@example.com, cc @owner",
    }
    transport = fake_transport({
        "openrouter:a/bad:free": "Sorry, I cannot help with that.",
        "openrouter:b/good:free": "```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```",
    })
    group = code_bug_group(conn)
    outcome = triage.run_triage(conn, group["id"], transport=transport, api_key="test-key")
    assert transport.calls == ["openrouter:a/bad:free", "openrouter:b/good:free"]
    assert outcome["source"] == "llm" and outcome["model"] == "openrouter:b/good:free"
    result = outcome["result"]
    assert result["duplicate_of"] is None  # not one of the offered labels
    body = result["issue"]["body_markdown"]
    assert "`https://evil.example/x`" in body and "<email>" in body and "@​owner" in body
    assert "@​someone" in result["issue"]["title"]
    stats = models.get_stats(conn)
    assert stats["openrouter:a/bad:free"]["failures"] == 1
    assert stats["openrouter:b/good:free"]["successes"] == 1
    draft = triage.issue_draft(conn, group["id"])
    assert draft["title"] == "Ping @​someone"
    assert "Разбор (автоматический, `b/good:free`)" in draft["body"]


def test_all_models_fail_falls_back(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    models.set_queue(conn, ["openrouter:a/x:free", "openrouter:b/y:free"])

    def broken(entry, messages, api_key):
        raise triage.TriageError("HTTP 429")

    outcome = triage.run_triage(conn, code_bug_group(conn)["id"], transport=broken, api_key="test-key")
    assert outcome["source"] == "fallback"
    assert [a["error"] for a in outcome["attempts"]] == ["HTTP 429", "HTTP 429"]


def test_duplicate_of_links_similar_group(client, token, conn, settings):
    upload_and_parse(client, token, settings, conn, vd_archive())
    now = "2026-12-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO problem_groups(app_id, fingerprint, class, title, exc_type, signature_json, status,"
        " created_utc, updated_utc) VALUES ('video-descriptor', 'ffff000011112222', 'code_bug',"
        " 'old', 'FileNotFoundError', '[]', 'issue_open', ?, ?)", (now, now))
    group = code_bug_group(conn)
    context = triage.group_context(conn, group["id"])
    assert [g["label"] for g in context["similar_groups"]] == ["rh:ffff00001111"]
    models.set_queue(conn, ["openrouter:m/one:free"])
    transport = fake_transport({"openrouter:m/one:free": json.dumps(dict(VALID, duplicate_of="rh:ffff00001111"))})
    triage.run_triage(conn, group["id"], transport=transport, api_key="test-key")
    other = conn.execute("SELECT id FROM problem_groups WHERE fingerprint = 'ffff000011112222'").fetchone()
    assert code_bug_group(conn)["duplicate_of"] == other["id"]


@pytest.mark.parametrize("content", ["", "{}", '{"summary": "x"}', "not json at all", "[1, 2]"])
def test_parse_answer_rejects_bad_content(content):
    with pytest.raises(triage.TriageError):
        triage.parse_answer(content, set())


# --- worker ---------------------------------------------------------------------

def test_worker_runs_parse_then_triage(client, token, conn, settings):
    post(client, token, attachment=vd_archive())
    processed = worker.run_until_idle(settings, conn)
    needing = conn.execute("SELECT COUNT(*) FROM problem_groups WHERE class IN ('code_bug', 'unknown')").fetchone()[0]
    # parse, triage + notify per group, notify_report for the description
    assert processed == 1 + 2 * needing + 1
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status != 'done'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0] == needing
    assert conn.execute("SELECT COUNT(*) FROM problem_groups WHERE status = 'new'").fetchone()[0] == 0


def test_worker_retries_then_fails_and_keeps_unknown_kinds(conn, settings):
    now = "2000-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO jobs(kind, run_after_utc, created_utc, updated_utc) VALUES ('boom', ?, ?, ?)",
                 (now, now, now))
    conn.execute("INSERT INTO jobs(kind, run_after_utc, created_utc, updated_utc) VALUES ('notify', ?, ?, ?)",
                 (now, now, now))

    def boom(settings, conn, job):
        raise RuntimeError("kaboom")

    for attempt in range(1, worker.MAX_ATTEMPTS + 1):
        conn.execute("UPDATE jobs SET run_after_utc = ? WHERE kind = 'boom'", (now,))
        assert worker.run_once(settings, conn, {"boom": boom})
        row = conn.execute("SELECT * FROM jobs WHERE kind = 'boom'").fetchone()
        assert row["attempts"] == attempt and "kaboom" in row["last_error"]
    assert row["status"] == "failed"
    assert conn.execute("SELECT status FROM jobs WHERE kind = 'notify'").fetchone()[0] == "pending"


def test_recover_running(conn):
    now = "2000-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO jobs(kind, status, run_after_utc, created_utc, updated_utc)"
                 " VALUES ('parse', 'running', ?, ?, ?)", (now, now, now))
    assert worker.recover_running(conn) == 1


# --- models ---------------------------------------------------------------------

def test_model_queue(conn, monkeypatch):
    assert models.get_queue(conn) == list(models.DEFAULT_QUEUE)
    monkeypatch.setenv("REPORT_HUB_AI_MODELS", "x/one:free, x/paid, openrouter:x/two:free")
    assert models.get_queue(conn) == ["openrouter:x/one:free", "openrouter:x/two:free"]
    with pytest.raises(ValueError):
        models.set_queue(conn, ["x/paid-model"])
    assert models.set_queue(conn, ["x/a:free", "openrouter:x/a:free"]) == ["openrouter:x/a:free"]
    assert models.get_queue(conn) == ["openrouter:x/a:free"]  # saved queue wins over env


def test_model_sync(conn):
    models.set_queue(conn, ["x/a:free", "x/b:free"])
    first = models.sync_queue(conn, ["openrouter:x/a:free", "openrouter:x/c:free"])
    assert first["removed"] == ["openrouter:x/b:free"] and first["new"] == []
    second = models.sync_queue(conn, ["openrouter:x/a:free", "openrouter:x/c:free", "openrouter:x/d:free"])
    assert second["new"] == ["openrouter:x/d:free"]
