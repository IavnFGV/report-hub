"""Registry of onboarded applications. A new app is an entry here plus the
`report-hub/` folder in its reports (docs/report-format.md); no other code."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import rules


@dataclass(frozen=True)
class AppConfig:
    app_id: str
    # Path segments that mark the app's own code in traceback frames.
    own_markers: tuple[str, ...] = ()
    repo: str | None = None  # GitHub "owner/name"
    # Names before a rename: installed versions still send them, old groups are linked by them.
    former_repos: tuple[str, ...] = ()
    # Tag of a build, e.g. "v{version}-build.{build:04}"; None = no tags.
    tag_template: str | None = None
    extra_rules: tuple[rules.Rule, ...] = field(default_factory=tuple)

    @property
    def rules(self) -> tuple[rules.Rule, ...]:
        # App rules first: they are more specific.
        return self.extra_rules + rules.GENERIC_RULES

    def source_ref(self, version: str | None, build: int | None) -> str | None:
        if not self.tag_template or version is None:
            return None
        if "{build" in self.tag_template and build is None:
            return None
        return self.tag_template.format(version=version, build=build)


REGISTRY: dict[str, AppConfig] = {
    "video-descriptor": AppConfig(
        app_id="video-descriptor",
        own_markers=("video_descriptor", "windows-app"),
        repo="IavnFGV/video-descriptor",
        tag_template="v{version}-build.{build:04}",
        extra_rules=(
            rules.Rule("external/lm-studio-unavailable", rules.EXTERNAL, "LM Studio недоступен",
                       re.compile(r"LM Studio недоступен|LM Studio (?:is )?unavailable", re.I)),
        ),
    ),
    "englishbot": AppConfig(
        app_id="englishbot",
        own_markers=("englishbot",),
        repo="IavnFGV/EnglishBot-with-agents",
    ),
    "limits-meter": AppConfig(
        app_id="limits-meter",
        own_markers=("LimitsMeter", "AppSupport"),
        repo="IavnFGV/limits-meter",
        tag_template="v{version}-build.{build:04}",
    ),
    "handy-steno": AppConfig(
        app_id="handy-steno",
        own_markers=("handy-steno",),
        repo="IavnFGV/busy-daisy",
        former_repos=("IavnFGV/handy-steno",),
        tag_template="v{version}-build.{build:04}",
    ),
    "pocket-iris": AppConfig(
        app_id="pocket-iris",
        own_markers=("LayoutFixer", "Palisadnik"),
        repo="IavnFGV/pocket-iris",
        tag_template="v{version}-build.{build:04}",
    ),
    "lockblock": AppConfig(
        app_id="lockblock",
        own_markers=("LockBlock", "BusyGarden"),
        repo="IavnFGV/LockBlock",
        tag_template="v{version}-build.{build:04}",
    ),
    "busy-eyebright": AppConfig(
        app_id="busy-eyebright",
        own_markers=("BusyEyebright", "BusyGarden"),
        repo="IavnFGV/busy-eyebright",
        tag_template="v{version}-build.{build:04}",
    ),
    "busy-sunflower": AppConfig(
        app_id="busy-sunflower",
        own_markers=("BusySunflower", "DiskSpaceMonitor", "BusyGarden"),
        repo="IavnFGV/DirStat",
        tag_template="v{version}-build.{build:04}",
    ),
    "forget-me-not": AppConfig(
        app_id="forget-me-not",
        own_markers=("io.github.iavnfgv.forgetmenot",),
        repo="IavnFGV/busy-chat",
        tag_template="android-v{version}-build.{build:04}",
    ),
}


def get(app_id: str) -> AppConfig:
    """Unknown apps still work: no own-code markers, generic rules only."""
    return REGISTRY.get(app_id) or AppConfig(app_id=app_id)


def current_repo(repo: str) -> str:
    """The present name of a renamed repository. GitHub redirects the old one, but urllib turns
    a redirected POST into a GET, so a comment would be lost without an error."""
    for config in REGISTRY.values():
        if repo in config.former_repos and config.repo:
            return config.repo
    return repo
