"""Pariksha MCP server.

Exposes GitHub pull-request tools plus local linter/test runners over the
Model Context Protocol, so ANY MCP client (Pariksha's agents, Claude Desktop,
Cursor, VS Code...) can review code with them.

Run:  python -m reviewer_mcp.server        (stdio transport)
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import github_api as gh
from .diff_utils import annotate_patch, commentable_lines, should_skip, split_diff
from .local_checks import run_linter as _run_linter
from .local_checks import run_tests as _run_tests

mcp = MCPServer(
    "pariksha-tools",
    instructions=(
        "Tools for reviewing GitHub pull requests. Typical flow: get_pull_request -> "
        "get_pr_diff -> read_file for context -> run_linter/run_tests on a local checkout -> "
        "post_review. Diff lines are prefixed with new-file line numbers; use those for comments."
    ),
)


@mcp.tool()
def get_pull_request(repo: str, number: int) -> str:
    """Get a pull request's title, description, author, head commit and changed-file list.

    Args:
        repo: "owner/name", e.g. "Nithin-yelamati/ai-agent"
        number: pull request number
    """
    pr = gh.get_pr(repo, number)
    files = gh.get_pr_files(repo, number)
    return json.dumps(
        {
            "title": pr.get("title"),
            "body": (pr.get("body") or "")[:3000],
            "author": (pr.get("user") or {}).get("login"),
            "head_sha": pr["head"]["sha"],
            "head_ref": pr["head"]["ref"],
            "base_ref": pr["base"]["ref"],
            "changed_files": [
                {
                    "path": f["filename"],
                    "status": f["status"],
                    "additions": f["additions"],
                    "deletions": f["deletions"],
                    "skipped_as_noise": should_skip(f["filename"]),
                }
                for f in files
            ],
        },
        indent=1,
    )


@mcp.tool()
def get_pr_diff(repo: str, number: int, max_chars: int = 40000, max_parts: int = 0) -> str:
    """Get the PR diff, annotated with new-file line numbers, skipping lock/generated files.

    Args:
        repo: "owner/name"
        number: pull request number
        max_chars: stop adding files after this many characters
        max_parts: if above 0, return JSON that covers the PR in up to this many parts of
            max_chars each: {"parts": [{"files", "diff"}], "not_reviewed": [paths]}
    """
    if max_parts > 0:
        return json.dumps(split_diff(gh.get_pr_files(repo, number), max_chars, max_parts))
    parts: list[str] = []
    used = 0
    omitted: list[str] = []
    for f in gh.get_pr_files(repo, number):
        path = f["filename"]
        if should_skip(path):
            continue
        block = f"### {path} ({f['status']}, +{f['additions']}/-{f['deletions']})\n"
        block += annotate_patch(f.get("patch")) + "\n"
        if used + len(block) > max_chars:
            omitted.append(path)
            continue
        parts.append(block)
        used += len(block)
    if omitted:
        parts.append("(omitted, diff budget exceeded: " + ", ".join(omitted) + ")")
    return "\n".join(parts) if parts else "(no reviewable changes)"


@mcp.tool()
def read_file(repo: str, path: str, ref: str = "", max_chars: int = 20000) -> str:
    """Read a whole file from the repo (at a branch/commit) for extra context.

    Args:
        repo: "owner/name"
        path: file path inside the repo
        ref: branch, tag or commit SHA (default branch if empty)
        max_chars: truncate long files
    """
    text = gh.get_file(repo, path, ref)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n...(truncated, {len(text)} chars total)"
    numbered = "\n".join(f"{i:>5}  {line}" for i, line in enumerate(text.splitlines(), 1))
    return f"### {path}\n{numbered}"


@mcp.tool()
def run_linter(files: list[str], repo_path: str = ".") -> str:
    """Run the ruff linter on changed Python files in a local checkout.

    Args:
        files: repo-relative file paths to lint
        repo_path: path to the local checkout (must be inside PARIKSHA_WORKSPACE)
    """
    try:
        return _run_linter(repo_path, files)
    except ValueError as e:
        raise ToolError(str(e)) from None


@mcp.tool()
def run_tests(repo_path: str = ".", timeout_seconds: int = 300) -> str:
    """Run the project's pytest suite in a local checkout and report pass/fail.

    Args:
        repo_path: path to the local checkout (must be inside PARIKSHA_WORKSPACE)
        timeout_seconds: kill the test run after this long
    """
    try:
        return _run_tests(repo_path, timeout_seconds)
    except ValueError as e:
        raise ToolError(str(e)) from None


@mcp.tool()
def post_review(repo: str, number: int, summary: str, comments: list[dict[str, Any]]) -> str:
    """Post a review on the PR: a summary plus inline comments.

    Comments on lines that are not part of the diff are moved into the summary
    (GitHub rejects the whole review otherwise).

    Args:
        repo: "owner/name"
        number: pull request number
        summary: markdown review body
        comments: list of {"path": str, "line": int, "body": str}
    """
    pr = gh.get_pr(repo, number)
    valid = {f["filename"]: commentable_lines(f.get("patch")) for f in gh.get_pr_files(repo, number)}

    inline, leftovers = [], []
    for c in comments:
        path, body = str(c.get("path", "")), str(c.get("body", "")).strip()
        try:
            line = int(c.get("line", 0))
        except (TypeError, ValueError):
            line = 0
        if not body:
            continue
        if line in valid.get(path, set()):
            inline.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        else:
            leftovers.append(f"- **{path}:{line or '?'}** - {body}")

    body = summary
    if leftovers:
        body += "\n\n<details><summary>Comments outside the diff</summary>\n\n"
        body += "\n".join(leftovers) + "\n</details>"

    try:
        review = gh.create_review(repo, number, pr["head"]["sha"], body, inline)
        url = review.get("html_url", "")
        return json.dumps({"posted": "review", "inline_comments": len(inline), "url": url})
    except gh.GitHubError as e:
        # Fallback: one plain PR comment so the work is never lost.
        everything = body + "\n\n" + "\n".join(
            f"- **{c['path']}:{c['line']}** - {c['body']}" for c in inline
        )
        res = gh.create_issue_comment(repo, number, everything)
        return json.dumps({"posted": "comment", "reason": str(e)[:300], "url": res.get("html_url")})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
