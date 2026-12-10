"""Codex triager: runs Codex CLI for Report Hub triage jobs (reporthub/codex.py).

Runs in its own container with the Codex login and nothing else of the hub:
no tokens, no database. Shared folder protocol:
  jobs/<id>.json -> results/<id>.json, status.json as a heartbeat,
  sources/<repo@ref>/ - code trees prepared by the hub (read-only here).
Codex runs inside the source tree. Its own sandbox (bubblewrap) cannot start in
Docker on this server, so the container is the sandbox (as EnglishBot's
heroine-artist): read-only root, sources mounted :ro, and the internal network
`egress-report-hub-codex` whose only way out is infra-vps' egress-proxy (OpenAI domains only).
Before each job the triager checks that there is no direct way out and refuses
to run Codex unsandboxed otherwise. Standard library only.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("CODEX_TRIAGE_DIR", "/work"))
CODEX = os.environ.get("CODEX_BIN", "codex")
# "container": no Codex sandbox, the container isolates it; or a Codex mode (read-only, ...).
SANDBOX = os.environ.get("CODEX_TRIAGE_SANDBOX", "container")
PROBE = os.environ.get("CODEX_TRIAGE_PROBE", "1.1.1.1:443")  # must be unreachable directly
IDLE_SECONDS = 3
AUTH_RETRY_SECONDS = 60
LIMIT_RETRY_SECONDS = 30 * 60
HEARTBEAT_SECONDS = 30
UNSAFE_RETRY_SECONDS = 10 * 60
AUTH_MARKERS = ("unauthorized", "401", "not logged in", "sign in again", "log in again",
                "refresh token", "login required")
LIMIT_MARKERS = ("usage limit", "rate limit", "429", "too many requests")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class Heartbeat:
    def __init__(self) -> None:
        self.state = "ready"
        self.lock = threading.Lock()

    def set(self, state: str) -> None:
        with self.lock:
            self.state = state
            self.write()

    def write(self) -> None:
        atomic_write(ROOT / "status.json", {"state": self.state, "updated_utc": now()})

    def loop(self) -> None:
        while True:
            time.sleep(HEARTBEAT_SECONDS)
            with self.lock:
                self.write()


def logged_in() -> bool:
    try:
        return subprocess.run([CODEX, "login", "status"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def classify(output: str) -> str:
    lowered = output.lower()
    if any(m in lowered for m in AUTH_MARKERS):
        return "auth"
    if any(m in lowered for m in LIMIT_MARKERS):
        return "limit"
    return "error"


def direct_internet() -> bool:
    """True if the container can reach the internet without the proxy."""
    host, _, port = PROBE.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=3).close()
        return True
    except OSError:
        return False


def sandbox_flags() -> list[str]:
    if SANDBOX == "container":
        return ["--dangerously-bypass-approvals-and-sandbox"]
    return ["--sandbox", SANDBOX]


def source_dir(job: dict) -> Path | None:
    rel = job.get("source")
    if not rel:
        return None
    path = (ROOT / rel).resolve()
    sources = (ROOT / "sources").resolve()
    if sources not in path.parents or not path.is_dir():
        return None
    return path


def run(job: dict) -> dict:
    timeout = int(job.get("timeout") or 900)
    if SANDBOX == "container" and direct_internet():
        return {"status": "failed", "kind": "unsafe",
                "error": "direct internet access: run only on the egress-report-hub-codex network (infra-vps)"}
    with tempfile.TemporaryDirectory(prefix="triage-") as tmp:
        workdir = source_dir(job) or Path(tmp)
        out = Path(tmp) / "last.txt"
        command = [CODEX, "exec", "--skip-git-repo-check", "--ephemeral", *sandbox_flags(),
                   "-C", str(workdir), "-o", str(out)]
        if job.get("model"):
            command += ["-m", str(job["model"])]
        command.append(str(job["prompt"]))
        try:
            done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"status": "failed", "kind": "timeout", "error": f"timed out after {timeout} s"}
        output = f"{done.stdout}\n{done.stderr}"
        answer = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
        if done.returncode != 0 or not answer.strip():
            return {"status": "failed", "kind": classify(output),
                    "error": output.strip()[-500:] or f"exit code {done.returncode}"}
        return {"status": "ok", "output": answer}


def next_job() -> tuple[Path, dict] | None:
    jobs = ROOT / "jobs"
    if not jobs.is_dir():
        return None
    for path in sorted(jobs.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            return path, json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
    return None


def main() -> None:
    heartbeat = Heartbeat()
    heartbeat.write()
    threading.Thread(target=heartbeat.loop, daemon=True).start()
    while True:
        if not logged_in():
            heartbeat.set("auth_required")
            time.sleep(AUTH_RETRY_SECONDS)
            continue
        found = next_job()
        if found is None:
            heartbeat.set("ready")
            time.sleep(IDLE_SECONDS)
            continue
        path, job = found
        job_id = str(job.get("id") or path.stem)
        heartbeat.set("busy")
        print(f"[triager] job {job_id} source={job.get('source')}", flush=True)
        result = run(job)
        atomic_write(ROOT / "results" / f"{job_id}.json", result)
        path.unlink(missing_ok=True)
        print(f"[triager] job {job_id}: {result['status']} {result.get('kind', '')}", flush=True)
        if result.get("kind") == "auth":
            heartbeat.set("auth_required")
            time.sleep(AUTH_RETRY_SECONDS)
        elif result.get("kind") == "unsafe":
            heartbeat.set("unsafe_network")
            time.sleep(UNSAFE_RETRY_SECONDS)
        elif result.get("kind") == "limit":
            heartbeat.set("limited")
            time.sleep(LIMIT_RETRY_SECONDS)


if __name__ == "__main__":
    main()
