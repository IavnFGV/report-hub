"""Turning an extracted archive into problems (one per fingerprint).

Adapters (reporthub/adapters) find occurrences; this module classifies,
fingerprints and groups them. Everything a Problem exposes is anonymized.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import fingerprint, rules
from .anonymize import Anonymizer
from .tracebacks import Traceback


@dataclass
class Occurrence:
    key: str  # stable across reports: "job:<id>" or "log:<file>:<hash>:<n>"
    source: str  # "job:<id>" or "log:<archive path>"
    traceback: Traceback | None
    message: str  # raw: exception message or job error text
    extra: str = ""  # raw context for rules, e.g. the job's user-facing error
    job_id: str | None = None
    when_utc: str | None = None
    build: int | None = None  # build that ran the operation, when known


@dataclass
class ArchiveScan:
    occurrences: list[Occurrence]
    installation: str | None = None  # raw; only its hash is stored
    success_times: list[str] = field(default_factory=list)  # finished_utc of done jobs
    warnings: list[str] = field(default_factory=list)  # e.g. invalid event lines


@dataclass
class Problem:
    fingerprint: str
    label: str
    klass: str
    rule: str | None
    title: str
    exc_type: str | None
    signature: list[str]
    message: str  # anonymized sample
    path_lengths: list[int]
    count: int = 0
    jobs: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    first_seen_utc: str | None = None
    last_seen_utc: str | None = None
    # Done jobs that finished after the last failure: "maybe already fixed".
    successes_after_last: int | None = None
    occurrence_keys: list[tuple[str, str | None, int | None]] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("occurrence_keys")
        return data


@dataclass
class Adapter:
    app_id: str
    own_markers: tuple[str, ...]
    rules: tuple[rules.Rule, ...]

    def scan(self, root: Path, anonymizer: Anonymizer) -> ArchiveScan:
        raise NotImplementedError


def build_problems(app_id: str, scan: ArchiveScan, adapter_rules: tuple[rules.Rule, ...],
                   anonymizer: Anonymizer) -> list[Problem]:
    problems: dict[str, Problem] = {}
    for occ in scan.occurrences:
        tb = occ.traceback
        head = f"{tb.exc_type}: {tb.message}" if tb else occ.message
        rule = rules.classify(f"{head}\n{occ.extra}", tb, adapter_rules)
        if rule is not None:
            key, klass, title = fingerprint.key_for_rule(rule.id), rule.klass, rule.title
        elif tb is not None:
            key = fingerprint.key_for_traceback(tb)
            klass = rules.CODE_BUG if tb.own_frames else rules.UNKNOWN
            sig = fingerprint.signature(tb)
            where = sig[-1] if sig else "?"
            title = f"{fingerprint.short_type(tb.exc_type)} в {where}"
        else:
            key = fingerprint.key_for_message(occ.message)
            klass = rules.UNKNOWN
            title = anonymizer.scrub(fingerprint.normalize_message(occ.message))[:120]
        fp = fingerprint.digest(app_id, key)
        problem = problems.get(fp)
        if problem is None:
            problem = problems[fp] = Problem(
                fingerprint=fp,
                label=fingerprint.label(fp),
                klass=klass,
                rule=rule.id if rule else None,
                title=title,
                exc_type=fingerprint.short_type(tb.exc_type) if tb else None,
                signature=fingerprint.signature(tb) if tb else [],
                message=anonymizer.scrub(tb.message if tb else occ.message)[:2000],
                path_lengths=fingerprint.path_lengths(tb.message if tb else occ.message),
            )
        problem.count += 1
        problem.occurrence_keys.append((occ.key, occ.when_utc, occ.build))
        if occ.job_id and occ.job_id not in problem.jobs:
            problem.jobs.append(occ.job_id)
        if occ.source not in problem.sources:
            problem.sources.append(occ.source)
        if occ.when_utc:
            if problem.first_seen_utc is None or occ.when_utc < problem.first_seen_utc:
                problem.first_seen_utc = occ.when_utc
            if problem.last_seen_utc is None or occ.when_utc > problem.last_seen_utc:
                problem.last_seen_utc = occ.when_utc
    for problem in problems.values():
        if problem.last_seen_utc:
            problem.successes_after_last = sum(
                1 for t in scan.success_times if t > problem.last_seen_utc
            )
    order = {k: i for i, k in enumerate(rules.CLASSES)}
    return sorted(problems.values(), key=lambda p: (order[p.klass], -p.count, p.title))


def scan_dir(app_id: str, root: Path) -> tuple[ArchiveScan, list[Problem]]:
    """report-hub/ folder if present (any app), else the app's legacy adapter."""
    from . import apps, bundle
    from .adapters import get_adapter

    config = apps.get(app_id)
    anonymizer = Anonymizer()
    if bundle.has_bundle(root):
        scan, errors = bundle.scan(root, config, anonymizer)
        scan.warnings += errors
    else:
        adapter = get_adapter(app_id)
        if adapter is None:
            return ArchiveScan([], warnings=["no report-hub/ folder and no legacy adapter"]), []
        scan = adapter.scan(root, anonymizer)
    return scan, build_problems(app_id, scan, config.rules, anonymizer)


def analyze_dir(app_id: str, root: Path) -> list[Problem]:
    return scan_dir(app_id, root)[1]
