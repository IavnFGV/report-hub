"""Turning an extracted archive into problems (one per fingerprint).

Adapters (reporthub/adapters) find occurrences; this module classifies,
fingerprints and groups them. Everything a Problem carries is anonymized.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import fingerprint, rules
from .anonymize import Anonymizer
from .tracebacks import Traceback


@dataclass
class Occurrence:
    source: str  # "job:<id>" or "log:<archive path>"
    traceback: Traceback | None
    message: str  # raw: exception message or job error text
    extra: str = ""  # raw context for rules, e.g. the job's user-facing error
    job_id: str | None = None
    when_utc: str | None = None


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

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Adapter:
    app_id: str
    own_markers: tuple[str, ...]
    rules: tuple[rules.Rule, ...]

    def occurrences(self, root: Path, anonymizer: Anonymizer) -> list[Occurrence]:
        raise NotImplementedError


def build_problems(app_id: str, occurrences: list[Occurrence], adapter_rules: tuple[rules.Rule, ...],
                   anonymizer: Anonymizer) -> list[Problem]:
    problems: dict[str, Problem] = {}
    for occ in occurrences:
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
        if occ.job_id and occ.job_id not in problem.jobs:
            problem.jobs.append(occ.job_id)
        if occ.source not in problem.sources:
            problem.sources.append(occ.source)
        if occ.when_utc:
            if problem.first_seen_utc is None or occ.when_utc < problem.first_seen_utc:
                problem.first_seen_utc = occ.when_utc
            if problem.last_seen_utc is None or occ.when_utc > problem.last_seen_utc:
                problem.last_seen_utc = occ.when_utc
    order = {k: i for i, k in enumerate(rules.CLASSES)}
    return sorted(problems.values(), key=lambda p: (order[p.klass], -p.count, p.title))


def analyze_dir(app_id: str, root: Path) -> list[Problem]:
    from .adapters import get_adapter

    adapter = get_adapter(app_id)
    if adapter is None:
        return []
    anonymizer = Anonymizer()
    occurrences = adapter.occurrences(root, anonymizer)
    return build_problems(app_id, occurrences, adapter.rules, anonymizer)
