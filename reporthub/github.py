"""Minimal GitHub Issues client (stdlib). The token needs Issues: read/write only."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 30


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub {status}: {message}")
        self.status = status


def _api() -> str:
    return os.environ.get("REPORT_HUB_GITHUB_API", "https://api.github.com").rstrip("/")


def token() -> str:
    return os.environ.get("GITHUB_TOKEN", "").strip()


def _call(method: str, path: str, body: dict | None = None):
    if not token():
        raise GitHubError(0, "GITHUB_TOKEN is not set")
    request = urllib.request.Request(
        _api() + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "report-hub",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read() or b"{}").get("message", exc.reason)
        except ValueError:
            message = exc.reason
        raise GitHubError(exc.code, str(message)[:300]) from None
    except (OSError, ValueError) as exc:
        raise GitHubError(0, f"{type(exc).__name__}: {exc}") from None


def ensure_label(repo: str, name: str, color: str = "5319e7", description: str = "") -> None:
    try:
        _call("POST", f"/repos/{repo}/labels", {"name": name, "color": color, "description": description[:100]})
    except GitHubError as exc:
        if exc.status != 422:  # already exists
            raise


def issues_with_label(repo: str, label: str) -> list[dict]:
    query = urllib.parse.urlencode({"labels": label, "state": "all", "per_page": 20})
    return [i for i in _call("GET", f"/repos/{repo}/issues?{query}") or [] if "pull_request" not in i]


TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def recent_issues(repo: str, limit: int = 60) -> list[dict]:
    """Recently updated issues (open and closed), compact. Text of issues by
    outsiders is marked untrusted: anyone can open an issue in a public repo."""
    query = urllib.parse.urlencode({"state": "all", "sort": "updated", "per_page": min(limit, 100)})
    out = []
    for issue in _call("GET", f"/repos/{repo}/issues?{query}") or []:
        if "pull_request" in issue:
            continue
        labels = [lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in issue.get("labels") or []]
        by_hub = any(name.startswith("rh:") for name in labels)
        out.append({
            "number": issue["number"],
            "title": str(issue.get("title", ""))[:150],
            "state": issue.get("state"),
            "state_reason": issue.get("state_reason"),
            "labels": labels[:6],
            "trusted": by_hub or issue.get("author_association") in TRUSTED_ASSOCIATIONS,
            "excerpt": " ".join(str(issue.get("body") or "").split())[:400],
        })
    return out


def create_issue(repo: str, title: str, body: str, labels: list[str]) -> dict:
    for label in labels:
        ensure_label(repo, label, description="Report Hub" if label.startswith("rh:") else "")
    return _call("POST", f"/repos/{repo}/issues", {"title": title, "body": body, "labels": labels})


def add_labels(repo: str, number: int, labels: list[str]) -> None:
    for label in labels:
        ensure_label(repo, label, description="Report Hub" if label.startswith("rh:") else "")
    _call("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": labels})


def get_issue(repo: str, number: int) -> dict:
    return _call("GET", f"/repos/{repo}/issues/{number}")


def comment(repo: str, number: int, body: str) -> dict:
    return _call("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})


def reopen(repo: str, number: int) -> dict:
    return _call("PATCH", f"/repos/{repo}/issues/{number}", {"state": "open"})
