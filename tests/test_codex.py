from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
import tarfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from reporthub import codex, models, sources, triage

from test_api import post
from test_triage import VALID, code_bug_group, upload_and_parse
from vd_fixture import vd_archive

TRIAGER = Path(__file__).resolve().parents[1] / "infra" / "codex-triager" / "triager.py"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("REPORT_HUB_AI_MODELS", raising=False)
    monkeypatch.delenv("REPORT_HUB_CODEX_DIR", raising=False)


def load_triager(root: Path, codex_bin: str):
    os.environ["CODEX_TRIAGE_DIR"] = str(root)
    os.environ["CODEX_BIN"] = codex_bin
    spec = importlib.util.spec_from_file_location("triager_under_test", TRIAGER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.direct_internet = lambda: False  # as on the egress network
    return module


def fake_codex(tmp_path: Path, answer: str, exit_code: int = 0, stderr: str = "") -> str:
    """A stand-in `codex` binary: records argv, writes `answer` to the -o file."""
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, pathlib\n"
        "args = sys.argv[1:]\n"
        f"pathlib.Path({str(tmp_path / 'argv.json')!r}).write_text(json.dumps(args))\n"
        "if args[:2] == ['login', 'status']: sys.exit(0)\n"
        "out = args[args.index('-o') + 1]\n"
        f"pathlib.Path(out).write_text({answer!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def fresh_status(root: Path, state: str = "ready", age: int = 0) -> None:
    root.mkdir(parents=True, exist_ok=True)
    when = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(timespec="seconds")
    (root / "status.json").write_text(json.dumps({"state": state, "updated_utc": when}))


# --- triager script ---------------------------------------------------------------

def test_triager_runs_codex_in_source_tree_with_container_as_sandbox(tmp_path):
    root = tmp_path / "shared"
    (root / "sources" / "repo@v1").mkdir(parents=True)
    triager = load_triager(root, fake_codex(tmp_path, '{"ok": 1}'))
    result = triager.run({"id": "j1", "prompt": "hi", "source": "sources/repo@v1", "model": "gpt-x"})
    assert result == {"status": "ok", "output": '{"ok": 1}'}
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert "--dangerously-bypass-approvals-and-sandbox" in argv and "--sandbox" not in argv
    assert argv[argv.index("-C") + 1] == str((root / "sources" / "repo@v1").resolve())
    assert argv[argv.index("-m") + 1] == "gpt-x" and argv[-1] == "hi"


def test_triager_refuses_without_egress_isolation(tmp_path):
    triager = load_triager(tmp_path, fake_codex(tmp_path, '{"ok": 1}'))
    triager.direct_internet = lambda: True  # e.g. started on a normal network
    result = triager.run({"id": "j", "prompt": "p"})
    assert result["status"] == "failed" and result["kind"] == "unsafe"
    assert not (tmp_path / "argv.json").exists()  # Codex was not started


def test_triager_codex_sandbox_mode_is_still_available(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_TRIAGE_SANDBOX", "read-only")
    triager = load_triager(tmp_path, fake_codex(tmp_path, '{"ok": 1}'))
    triager.direct_internet = lambda: True  # not checked: Codex's own sandbox isolates
    assert triager.run({"id": "j", "prompt": "p"})["status"] == "ok"
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert argv[argv.index("--sandbox") + 1] == "read-only"


def test_triager_rejects_source_outside_sources(tmp_path):
    root = tmp_path / "shared"
    (root / "sources").mkdir(parents=True)
    triager = load_triager(root, fake_codex(tmp_path, "x"))
    assert triager.source_dir({"source": "../../etc"}) is None
    assert triager.source_dir({"source": "jobs"}) is None


def test_triager_classifies_failures(tmp_path):
    triager = load_triager(tmp_path, fake_codex(tmp_path, "", 1, "Error: usage limit reached"))
    assert triager.run({"id": "j", "prompt": "p"})["kind"] == "limit"
    triager = load_triager(tmp_path, fake_codex(tmp_path, "", 1, "401 Unauthorized"))
    assert triager.run({"id": "j", "prompt": "p"})["kind"] == "auth"


# --- hub side ---------------------------------------------------------------------

def test_check_available(tmp_path):
    with pytest.raises(codex.CodexUnavailable, match="not running"):
        codex.check_available(tmp_path)
    fresh_status(tmp_path, "auth_required")
    with pytest.raises(codex.CodexUnavailable, match="auth_required"):
        codex.check_available(tmp_path)
    fresh_status(tmp_path, "ready", age=600)
    with pytest.raises(codex.CodexUnavailable, match="silent"):
        codex.check_available(tmp_path)
    fresh_status(tmp_path, "busy")
    codex.check_available(tmp_path)


def test_hub_and_triager_round_trip(tmp_path):
    root = tmp_path / "shared"
    fresh_status(root)
    triager = load_triager(root, fake_codex(tmp_path, '{"answer": 42}'))

    def serve_one():
        while True:
            found = triager.next_job()
            if found:
                path, job = found
                triager.atomic_write(root / "results" / f"{job['id']}.json", triager.run(job))
                path.unlink()
                return

    thread = threading.Thread(target=serve_one)
    thread.start()
    output = codex.run(root, "prompt", None, None, timeout=30, sleep=lambda s: None)
    thread.join(5)
    assert output == '{"answer": 42}'
    assert list((root / "jobs").iterdir()) == [] and list((root / "results").iterdir()) == []


# --- sources ----------------------------------------------------------------------

def tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"video-descriptor-abc123/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def codeload(monkeypatch):
    requests: list[str] = []
    payload = tarball({"video_descriptor/speech_devices.py": "def recover():\n    pass\n"})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(sources, "CODELOAD", f"http://127.0.0.1:{server.server_port}")
    yield requests
    server.shutdown()


def test_sources_only_registered_repo():
    assert sources.resolve("video-descriptor", {"repo": "IavnFGV/video-descriptor", "ref": "v0.9.5-build.0017"}) \
        == ("IavnFGV/video-descriptor", "v0.9.5-build.0017")
    assert sources.resolve("video-descriptor", {"repo": "evil/repo", "ref": "main"}) is None
    assert sources.resolve("video-descriptor", {"repo": "IavnFGV/video-descriptor", "ref": "../x"}) is None
    assert sources.resolve("newapp", {"repo": "a/b", "ref": "main"}) is None


def test_renamed_repo_is_known_by_its_former_name():
    from reporthub import apps

    new = ("IavnFGV/busy-daisy", "v0.20.1-build.0032")
    for repo in ("IavnFGV/busy-daisy", "IavnFGV/handy-steno"):
        assert sources.resolve("handy-steno", {"repo": repo, "ref": new[1]}) == new
        assert apps.current_repo(repo) == new[0]
    assert sources.resolve("limits-meter", {"repo": "IavnFGV/handy-steno", "ref": "main"}) is None
    assert apps.current_repo("someone/else") == "someone/else"


def test_sources_fetch_and_cache(tmp_path, codeload):
    tree = sources.fetch(tmp_path, "IavnFGV/video-descriptor", "v0.9.5-build.0017")
    assert (tree / "video_descriptor" / "speech_devices.py").read_text().startswith("def recover")
    assert sources.fetch(tmp_path, "IavnFGV/video-descriptor", "v0.9.5-build.0017") == tree
    assert codeload == ["/IavnFGV/video-descriptor/tar.gz/v0.9.5-build.0017"]


# --- triage chain -----------------------------------------------------------------

def test_codex_first_with_source(client, token, conn, settings, tmp_path, monkeypatch, codeload):
    root = tmp_path / "shared"
    fresh_status(root)
    monkeypatch.setenv("REPORT_HUB_CODEX_DIR", str(root))
    upload_and_parse(client, token, settings, conn, vd_archive())
    group = code_bug_group(conn)
    seen = {}

    def runner(shared, prompt, source, model):
        seen.update(shared=shared, prompt=prompt, source=source, model=model)
        answer = dict(VALID, code_refs=["video_descriptor/speech_devices.py:185"])
        return "Готово.\n```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```"

    outcome = triage.run_triage(conn, group["id"], codex_runner=runner)
    assert outcome["model"] == "codex" and outcome["source"] == "llm"
    assert seen["source"] == root / "sources" / "IavnFGV_video-descriptor@v0.9.5-build.0017"
    assert "Исходники именно этой версии" in seen["prompt"]
    assert "private user text" not in seen["prompt"] and "alice" not in seen["prompt"]
    draft = triage.issue_draft(conn, group["id"])
    assert "`video_descriptor/speech_devices.py:185`" in draft["body"]
    assert "Codex, по коду версии" in draft["body"]


def test_codex_unavailable_falls_through(client, token, conn, settings, tmp_path, monkeypatch):
    root = tmp_path / "shared"
    fresh_status(root, "auth_required")
    monkeypatch.setenv("REPORT_HUB_CODEX_DIR", str(root))
    upload_and_parse(client, token, settings, conn, vd_archive())
    models.set_queue(conn, ["codex", "openrouter:m/one:free"])

    def transport(entry, messages, api_key):
        return json.dumps(VALID, ensure_ascii=False)

    outcome = triage.run_triage(conn, code_bug_group(conn)["id"], transport=transport, api_key="k")
    assert outcome["model"] == "openrouter:m/one:free"
    assert "auth_required" in outcome["attempts"][0]["error"]


def test_codex_queue_entries():
    assert models.is_allowed("codex") and models.is_allowed("codex:gpt-5.5")
    assert not models.is_allowed("codex:bad model!")
    assert models.normalize("codex") == "codex"
