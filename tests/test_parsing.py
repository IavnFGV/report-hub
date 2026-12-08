from __future__ import annotations

import json

import pytest

from reporthub import fingerprint, parsing, rules, tracebacks
from reporthub.anonymize import Anonymizer

from conftest import make_zip
from test_api import post
from vd_fixture import DISCONNECT, recursion_traceback, vd_archive

OWN = ("video_descriptor", "windows-app")


def analyze(settings, tmp_path, data: bytes):
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "report.zip"
    path.write_bytes(data)
    return parsing.extract_and_analyze(settings, "video-descriptor", path, "t")


def by_class(problems, klass):
    return [p for p in problems if p.klass == klass]


# --- tracebacks / fingerprints ------------------------------------------------

def test_parse_traceback_frames_and_own_modules():
    [tb] = tracebacks.parse(recursion_traceback(2), OWN)
    assert tb.exc_type == "FileNotFoundError"
    assert tb.frames[0].module == "<frozen runpy>" and not tb.frames[0].own
    assert tb.frames[1].module == "video_descriptor.speech" and tb.frames[1].own
    assert tb.frames[-1].module == "tempfile" and not tb.frames[-1].own


def test_signature_ignores_depth_lines_and_install_path():
    a = tracebacks.parse(recursion_traceback(1), OWN)[0]
    b = tracebacks.parse(recursion_traceback(5, line_shift=7), OWN)[0]
    c = tracebacks.parse(recursion_traceback(2).replace("alice", "bob"), OWN)[0]
    keys = {fingerprint.key_for_traceback(t) for t in (a, b, c)}
    assert len(keys) == 1
    assert fingerprint.signature(a)[-3:] == [
        "video_descriptor.jobs:write_json",
        "video_descriptor.atomic_file:write_json",
        "video_descriptor.atomic_file:write_text",
    ]


@pytest.mark.parametrize(
    "seq,expected",
    [
        (list("ababab") + ["c"], ["a", "b", "c"]),
        (list("xabcabcy"), list("xabcy")),
        (list("aaab"), ["a", "b"]),
        (list("abc"), list("abc")),
    ],
)
def test_collapse_cycles(seq, expected):
    assert tracebacks.collapse_cycles(seq) == expected


def test_interleaved_log_is_best_effort():
    text = "Traceback (most recent call last):\n  File \"a.py\", line 1, in f\n" + DISCONNECT
    found = tracebacks.parse(text, OWN)
    assert [t.exc_type for t in found] == ["ConnectionAbortedError"]


def test_normalize_message():
    msg = r"[Errno 2] No such file: 'D:\\x\\y\\speech-9faadbb8cabe48f8\\.vad.json.q1w2.tmp' at 0x7f00aa12 after 3.5s"
    assert fingerprint.normalize_message(msg) == "[Errno <n>] No such file: '<path>' at <hex> after <n>s"


def test_path_lengths_unescapes_repr():
    assert fingerprint.path_lengths("'C:\\\\ab\\\\cd.txt'") == [len(r"C:\ab\cd.txt")]


# --- rules ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,rule_id",
    [
        ("RuntimeError: ffprobe: [mov @ 0] moov atom not found", "bad-input/moov-atom"),
        ("Gemini HTTP 503: проверьте доступ", "external/http-5xx"),
        ("Gemini: ошибка соединения; готовые блоки сохранены", "external/connection"),
        ("HTTPConnectionPool(host='127.0.0.1', port=11434): Read timed out. (read timeout=6)", "external/timeout"),
        ("HTTPConnectionPool(host='127.0.0.1', port=11435): Max retries exceeded with url: /v1", "external/connection"),
        ("ValueError: HTTP 503 from my own code", None),
        ("Лекция не помещается в контекст", None),
    ],
)
def test_generic_rules(text, rule_id):
    rule = rules.classify(text, None, rules.GENERIC_RULES)
    assert (rule.id if rule else None) == rule_id


# --- anonymization --------------------------------------------------------------

def test_anonymizer():
    anon = Anonymizer()
    anon.learn(r"C:\Users\alice\AppData and /home/bob/x")
    text = (r"C:\\Users\\alice\\x alice wrote to alice@example.com with sk-or-v1-abcdefghijklmnopqrstuv "
            "token=abcd1234efgh Bearer abc.def.ghi1234 /home/bob/file malice")
    out = anon.scrub(text)
    for secret in ("alice", "bob", "example.com", "abcdefghijklmnop", "abcd1234efgh", "abc.def.ghi1234"):
        assert secret not in out.replace("malice", "")
    assert "malice" in out  # whole words only
    assert r"C:\\Users\\<user>\\x" in out


# --- whole archive (acceptance shape, synthetic) ------------------------------

def test_vd_archive_grouping(settings, tmp_path):
    problems = analyze(settings, tmp_path, vd_archive())

    [bug] = by_class(problems, rules.CODE_BUG)
    assert bug.exc_type == "FileNotFoundError"
    assert sorted(j[:8] for j in bug.jobs) == ["1532bc22", "9faadbb8", "ebcc793a"]
    assert bug.count == 3
    assert bug.path_lengths and bug.path_lengths[0] > 100

    [bad] = by_class(problems, rules.BAD_INPUT)
    assert bad.rule == "bad-input/moov-atom"
    assert sorted(j[:8] for j in bad.jobs) == ["044dce16", "8d9ac40d"]

    external = {p.rule: sorted(j[:8] for j in p.jobs) for p in by_class(problems, rules.EXTERNAL)}
    assert external == {
        "external/http-5xx": ["77f4294d", "c6ed17bf"],
        "external/connection": ["d9203f33"],
        "external/timeout": ["fbe452cb"],
        "external/lm-studio-unavailable": ["8d6080c3"],
    }

    [noise] = by_class(problems, rules.NOISE)
    assert noise.count == 3 and noise.sources == ["log:logs/desktop-backend.log"]

    [unknown] = by_class(problems, rules.UNKNOWN)
    assert unknown.jobs == ["eba00861000000000000000000000006"]

    dumped = json.dumps([p.to_dict() for p in problems], ensure_ascii=False)
    assert "alice" not in dumped and "private user text" not in dumped


def test_fingerprints_are_stable_across_reports(settings, tmp_path):
    assert vd_archive() != vd_archive(user="carol")
    first = {p.fingerprint for p in analyze(settings, tmp_path, vd_archive())}
    second = {p.fingerprint for p in analyze(settings, tmp_path, vd_archive(user="carol"))}
    assert first == second


def test_unknown_app_yields_no_problems(settings, tmp_path):
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "x.zip"
    path.write_bytes(make_zip({"a.txt": "x"}))
    assert parsing.extract_and_analyze(settings, "englishbot", path, "t") == []


# --- storage --------------------------------------------------------------------

def test_process_report_stores_groups_idempotently(client, token, conn, settings):
    report_id = post(client, token, attachment=vd_archive()).json()["id"]
    parsing.process_report(settings, conn, report_id)
    parsing.process_report(settings, conn, report_id)  # re-parse: no double counting

    status = conn.execute("SELECT status FROM reports WHERE id = ?", (report_id,)).fetchone()[0]
    assert status == "parsed"
    groups = {r["class"]: r for r in conn.execute(
        "SELECT * FROM problem_groups WHERE class IN ('code_bug', 'noise')")}
    assert groups["code_bug"]["occurrence_count"] == 3
    assert groups["code_bug"]["report_count"] == 1
    assert groups["noise"]["occurrence_count"] == 3
    assert conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == \
        conn.execute("SELECT COUNT(*) FROM problem_groups").fetchone()[0]
    assert list(settings.tmp_dir.iterdir()) == []


def test_second_report_joins_existing_group(client, token, conn, settings):
    first = post(client, token, attachment=vd_archive()).json()["id"]
    second = post(client, token, attachment=vd_archive(user="carol")).json()["id"]
    assert first != second
    for report_id in (first, second):
        parsing.process_report(settings, conn, report_id)
    row = conn.execute("SELECT * FROM problem_groups WHERE class = 'code_bug'").fetchone()
    # Both archives carry the same three jobs: counted once; two installations.
    assert (row["report_count"], row["occurrence_count"], row["installation_count"]) == (2, 3, 2)
