"""Video Descriptor support-report archive.

Layout: report.json, config.json, manifest.json, diagnostics/*.json,
logs/*.log, logs/events.jsonl, jobs/<id>/job.json, jobs/<id>/run.log,
jobs/worker.log.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .. import rules, tracebacks
from ..analysis import Adapter, ArchiveScan, Occurrence
from ..anonymize import Anonymizer

_MAX_TEXT = 32 * 1024 * 1024
_FAILED = {"error", "failed"}

VD_RULES: tuple[rules.Rule, ...] = rules.GENERIC_RULES + (
    rules.Rule("external/lm-studio-unavailable", rules.EXTERNAL, "LM Studio недоступен",
               re.compile(r"LM Studio недоступен|LM Studio (?:is )?unavailable", re.I)),
)


def _read_text(path: Path) -> str:
    with open(path, "rb") as fh:
        return fh.read(_MAX_TEXT).decode("utf-8", "replace")


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(_read_text(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _iso(ts) -> str | None:
    if not isinstance(ts, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


class VideoDescriptorAdapter(Adapter):
    def __init__(self) -> None:
        super().__init__("video-descriptor", ("video_descriptor", "windows-app"), VD_RULES)

    def scan(self, root: Path, anonymizer: Anonymizer) -> ArchiveScan:
        report = _read_json(root / "report.json")
        for name in ("report.json", "config.json", "manifest.json"):
            if (root / name).is_file():
                anonymizer.learn(_read_text(root / name))
        for path in sorted((root / "diagnostics").glob("*.json")):
            anonymizer.learn(_read_text(path))

        found: list[Occurrence] = []
        successes: list[str] = []
        jobs_dir = root / "jobs"
        for job_file in sorted(jobs_dir.glob("*/job.json")):
            job = _read_json(job_file)
            if job.get("status") == "done":
                when = _iso(job.get("finished"))
                if when:
                    successes.append(when)
                continue
            found.extend(self._job(job, job_file, anonymizer))
        logs = sorted((root / "logs").glob("*.log"))
        if (jobs_dir / "worker.log").is_file():
            logs.append(jobs_dir / "worker.log")
        for log in logs:
            text = _read_text(log)
            anonymizer.learn(text)
            rel = log.relative_to(root).as_posix()
            seen: dict[str, int] = {}
            for tb in tracebacks.parse(text, self.own_markers):
                # Logs grow across reports; identical blocks are told apart by order.
                seen[tb.raw_hash] = seen.get(tb.raw_hash, 0) + 1
                found.append(Occurrence(key=f"log:{rel}:{tb.raw_hash}:{seen[tb.raw_hash]}",
                                        source="log:" + rel, traceback=tb, message=tb.message))
        app = report.get("app") if isinstance(report.get("app"), dict) else {}
        installation = app.get("installation") or report.get("workspace") or None
        return ArchiveScan(found, str(installation) if installation else None, successes)

    def _job(self, job: dict, job_file: Path, anonymizer: Anonymizer) -> list[Occurrence]:
        if job.get("status") not in _FAILED or job.get("cancelled"):
            return []
        job_id = str(job.get("id") or job_file.parent.name)
        error = str(job.get("error") or "")
        anonymizer.learn(error)
        when = _iso(job.get("finished")) or _iso(job.get("created"))
        run_log = job_file.parent / "run.log"
        found = []
        if run_log.is_file():
            text = _read_text(run_log)
            anonymizer.learn(text)
            found = tracebacks.parse(text, self.own_markers)
        if found:
            # Retries repeat the traceback; the last one is what failed the job.
            tb = found[-1]
            return [Occurrence(key=f"job:{job_id}", source=f"job:{job_id}", traceback=tb, message=tb.message,
                               extra=error, job_id=job_id, when_utc=when)]
        if not error:
            return []
        return [Occurrence(key=f"job:{job_id}", source=f"job:{job_id}", traceback=None, message=error,
                           job_id=job_id, when_utc=when)]
