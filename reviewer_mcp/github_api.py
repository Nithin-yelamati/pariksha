"""Tiny GitHub REST client built on the standard library (no extra deps)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
MAX_FILES = 300


class GitHubError(ToolError):
    """GitHub API error; its message is shown to the MCP client (not hidden as a crash)."""


def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
    raw: bool = False,
) -> Any:
    headers = {
        "Accept": accept,
        "User-Agent": "pariksha-ai-reviewer",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        hint = ""
        if e.code in (401, 403) and not token:
            hint = " (set GITHUB_TOKEN)"
        raise GitHubError(f"GitHub {method} {path} -> {e.code}{hint}: {detail}") from None
    except urllib.error.URLError as e:
        raise GitHubError(f"Could not reach GitHub: {e.reason}") from None

    if raw:
        return text
    return json.loads(text) if text else None


def _check_repo(repo: str) -> str:
    parts = repo.strip().split("/")
    if len(parts) != 2 or not all(parts):
        raise GitHubError(f"repo must look like 'owner/name', got {repo!r}")
    return "/".join(urllib.parse.quote(p, safe="") for p in parts)


def get_pr(repo: str, number: int) -> dict[str, Any]:
    return _request("GET", f"/repos/{_check_repo(repo)}/pulls/{int(number)}")


def get_pr_files(repo: str, number: int) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page = 1
    while len(files) < MAX_FILES:
        batch = _request(
            "GET",
            f"/repos/{_check_repo(repo)}/pulls/{int(number)}/files?per_page=100&page={page}",
        )
        files.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return files[:MAX_FILES]


def get_file(repo: str, path: str, ref: str = "") -> str:
    query = f"?ref={urllib.parse.quote(ref, safe='')}" if ref else ""
    quoted = urllib.parse.quote(path.lstrip("/"))
    return _request(
        "GET",
        f"/repos/{_check_repo(repo)}/contents/{quoted}{query}",
        accept="application/vnd.github.raw+json",
        raw=True,
    )


def create_review(
    repo: str,
    number: int,
    commit_id: str,
    body: str,
    comments: list[dict[str, Any]],
) -> dict[str, Any]:
    payload: dict[str, Any] = {"commit_id": commit_id, "body": body, "event": "COMMENT"}
    if comments:
        payload["comments"] = comments
    return _request("POST", f"/repos/{_check_repo(repo)}/pulls/{int(number)}/reviews", payload)


def create_issue_comment(repo: str, number: int, body: str) -> dict[str, Any]:
    return _request(
        "POST", f"/repos/{_check_repo(repo)}/issues/{int(number)}/comments", {"body": body}
    )
