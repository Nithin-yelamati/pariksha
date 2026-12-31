"""The agent team. Every GitHub/test action goes through the MCP server's tools.

Flow:  PLANNER -> gather evidence via MCP tools -> for each part of the diff: SPECIALISTS (bugs,
security, quality; each may ask for more files once) -> VERIFIER -> post_review via MCP.

Big PRs are split into parts so every file is reviewed. Anything that still can't be covered is
named in the posted review.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from . import prompts
from .llm import chat_json

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIFF_BUDGET = int(os.environ.get("PARIKSHA_DIFF_CHARS", "24000"))
MAX_PARTS = max(1, int(os.environ.get("PARIKSHA_MAX_PARTS", "6")))
CONTEXT_FILE_CHARS = 6000
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}
AGENT_LABEL = {"bugs": "Bug", "security": "Security", "quality": "Quality"}

LLMFn = Callable[..., Any]


class ToolError(RuntimeError):
    pass


class ReviewFailed(RuntimeError):
    """No specialist agent could run (e.g. no API key, provider down): nothing honest to post."""


@dataclass
class ReviewResult:
    summary_markdown: str
    findings: list[dict[str, Any]]
    rejected: int
    posted: dict[str, Any] | None = None
    log: list[str] = field(default_factory=list)
    not_reviewed: list[str] = field(default_factory=list)


def default_server() -> StdioServerParameters:
    """Launch our MCP server as a subprocess (the standard MCP stdio transport)."""
    env = {k: v for k, v in os.environ.items() if k in ("GITHUB_TOKEN", "GH_TOKEN",
           "PARIKSHA_WORKSPACE", "GITHUB_API_URL", "PATH", "HOME", "SYSTEMROOT")}
    return StdioServerParameters(
        command=sys.executable, args=["-m", "reviewer_mcp.server"], env=env, cwd=str(PROJECT_ROOT)
    )


async def _tool(client: Client, name: str, args: dict[str, Any]) -> str:
    res = await client.call_tool(name, args)
    text = "\n".join(getattr(c, "text", "") for c in res.content)
    if res.is_error:
        raise ToolError(f"{name} failed: {text[:500]}")
    return text


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _normalize(raw: Any, agent: str, changed: set[str]) -> list[dict[str, Any]]:
    out = []
    for f in _as_list(raw.get("findings") if isinstance(raw, dict) else None):
        if not isinstance(f, dict):
            continue
        file = str(f.get("file", "")).strip().removeprefix("./")
        try:
            line = int(f.get("line", 0))
        except (TypeError, ValueError):
            line = 0
        sev = str(f.get("severity", "low")).lower()
        if file not in changed or not f.get("title"):
            continue
        out.append({
            "agent": agent,
            "file": file,
            "line": line,
            "severity": sev if sev in SEVERITY_ORDER else "low",
            "title": str(f.get("title"))[:120],
            "explanation": str(f.get("explanation", ""))[:1200],
            "suggestion": str(f.get("suggestion", ""))[:1500],
        })
    return out


def _comment_body(f: dict[str, Any]) -> str:
    body = (f"{SEVERITY_ICON[f['severity']]} **{f['title']}** "
            f"· _{AGENT_LABEL.get(f['agent'], f['agent'])} agent_\n\n{f['explanation']}")
    if f["suggestion"]:
        body += f"\n\n**Suggested fix:**\n{f['suggestion']}"
    return body


def _file_list(paths: list[str], limit: int = 15) -> str:
    shown = ", ".join(f"`{p}`" for p in paths[:limit])
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def _render_summary(plan: dict[str, Any], kept: list[dict[str, Any]], rejected: int,
                    verdict: str, lint: str, tests: str, agents: list[str],
                    failed: dict[str, list[str]] | None = None, total_files: int = 0,
                    parts: int = 1, not_reviewed: list[str] | None = None) -> str:
    failed = failed or {}
    not_reviewed = not_reviewed or []
    counts = {s: sum(1 for f in kept if f["severity"] == s) for s in SEVERITY_ORDER}
    lines = [
        "## 🧪 Pariksha AI Review",
        "",
        f"**What this PR does:** {plan.get('summary', 'n/a')}",
        f"**Risk:** {plan.get('risk', 'n/a')} · **Agents:** "
        + ", ".join(AGENT_LABEL.get(a, a) for a in agents) + " → Verifier",
        "",
        f"**Verdict:** {verdict}" if verdict else "",
        "",
        "| 🔴 High | 🟠 Medium | 🟡 Low | Filtered by verifier |",
        "|---|---|---|---|",
        f"| {counts['high']} | {counts['medium']} | {counts['low']} | {rejected} |",
    ]
    if total_files:
        lines += ["", f"**Coverage:** {total_files - len(not_reviewed)} of {total_files} file(s) "
                      f"fully read, in {parts} part(s)."]
    if failed:
        names = ", ".join(AGENT_LABEL.get(a, a) for a in failed)
        missed = sorted({p for paths in failed.values() for p in paths})
        where = f" on {_file_list(missed)}" if parts > 1 else ""
        lines += ["", f"> ⚠️ **Partial review:** the {names} agent(s) could not run{where} this "
                      "time, so their checks are missing. Re-run the workflow to get a full review."]
    if not_reviewed:
        lines += ["", f"> ⚠️ **Not fully reviewed ({len(not_reviewed)} of {total_files} files):** "
                      f"{_file_list(not_reviewed)}. This PR is too large to cover completely. "
                      "Split it, or raise `PARIKSHA_MAX_PARTS`."]
    if kept:
        lines += ["", "### Findings"]
        for f in kept:
            lines.append(f"- {SEVERITY_ICON[f['severity']]} `{f['file']}:{f['line']}` - {f['title']}")
    elif not failed and not not_reviewed:
        lines += ["", "✅ No problems worth flagging were found."]
    checks = [c for c in (lint, tests) if c]
    if checks:
        lines += ["", "<details><summary>Linter & test results</summary>", "", "```"]
        lines += [c[:2500] for c in checks]
        lines += ["```", "</details>"]
    lines += ["", ("<sub>Free multi-agent reviewer built on MCP · "
                   "AI can be wrong - treat comments as suggestions.</sub>")]
    return "\n".join(lines)


async def review_pr(*args: Any, **kwargs: Any) -> ReviewResult:
    """Run the whole review. Raises ReviewFailed if no agent could run."""
    try:
        return await _review_pr(*args, **kwargs)
    except BaseExceptionGroup as group:  # the MCP client's task group wraps errors
        inner: BaseException = group
        while isinstance(inner, BaseExceptionGroup) and inner.exceptions:
            inner = inner.exceptions[0]
        if isinstance(inner, ReviewFailed | ToolError):
            raise inner from None
        raise


async def _review_pr(
    repo: str,
    number: int,
    *,
    repo_path: str | None = None,
    dry_run: bool = False,
    server: Any = None,
    llm: LLMFn = chat_json,
    log: Callable[[str], None] = print,
) -> ReviewResult:
    steps: list[str] = []

    def note(msg: str) -> None:
        steps.append(msg)
        log(msg)

    async with Client(server or default_server()) as client:
        tool_names = [t.name for t in (await client.list_tools()).tools]
        note(f"🔌 Connected to MCP server · tools: {', '.join(tool_names)}")

        pr = json.loads(await _tool(client, "get_pull_request", {"repo": repo, "number": number}))
        changed = {f["path"] for f in pr["changed_files"] if not f["skipped_as_noise"]}
        note(f"📄 PR #{number}: {pr['title']!r} · {len(changed)} reviewable file(s)")
        if not changed:
            summary = "## 🧪 Pariksha AI Review\n\nNo reviewable code changes in this PR."
            posted = None
            if not dry_run:
                posted = json.loads(await _tool(client, "post_review", {
                    "repo": repo, "number": number, "summary": summary, "comments": []}))
            return ReviewResult(summary, [], 0, posted, steps)

        split = json.loads(await _tool(client, "get_pr_diff", {
            "repo": repo, "number": number, "max_chars": DIFF_BUDGET, "max_parts": MAX_PARTS}))
        parts: list[dict[str, Any]] = split["parts"]
        not_reviewed: list[str] = split["not_reviewed"]
        if len(parts) > 1:
            note(f"✂️ Large PR: reviewing it in {len(parts)} parts")
        if not_reviewed:
            note(f"⚠️ Not fully covered: {', '.join(not_reviewed)}")
        if not parts:
            raise ReviewFailed("GitHub returned no readable diff for this PR, so nothing was reviewed")
        header = (f"PR title: {pr['title']}\nPR description: {pr['body'][:1500] or '(none)'}\n"
                  f"Changed files: {', '.join(sorted(changed))}\n")

        started_all = time.monotonic()
        # 1) PLANNER decides which agents run and which extra files to read.
        try:
            plan = llm(prompts.PLANNER, header + "\nDIFF:\n" + parts[0]["diff"], max_tokens=1500)
            if not isinstance(plan, dict):
                plan = {}
        except Exception as e:  # noqa: BLE001 - planner failure shouldn't kill the review
            note(f"⚠️ Planner failed ({e}); running all agents")
            plan = {}
        agents = [a for a in _as_list(plan.get("agents")) if a in prompts.SPECIALISTS]
        agents = agents or list(prompts.SPECIALISTS)
        note(f"🧭 Planner: risk={plan.get('risk', '?')} · agents={agents} "
             f"({time.monotonic() - started_all:.0f}s)")

        context: dict[str, str] = {}

        async def read_context(paths: list[Any], limit: int, in_diff: set[str]) -> None:
            for path in [str(p) for p in paths if isinstance(p, str)][:limit]:
                if path in context or path in in_diff:
                    continue
                try:
                    context[path] = await _tool(client, "read_file", {
                        "repo": repo, "path": path, "ref": pr["head_sha"],
                        "max_chars": CONTEXT_FILE_CHARS})
                    note(f"📖 Read context file {path}")
                except ToolError:
                    note(f"   (could not read {path})")

        await read_context(_as_list(plan.get("extra_files")), 3, changed)

        # 2) Evidence from real tools (only when we have a local checkout).
        lint = tests = ""
        if repo_path:
            lint = await _tool(client, "run_linter",
                               {"files": sorted(changed), "repo_path": repo_path})
            note("🧹 " + lint.splitlines()[0])
            tests = await _tool(client, "run_tests", {"repo_path": repo_path})
            note("🧪 " + tests.splitlines()[0])

        def evidence(part: dict[str, Any], extra: list[str]) -> str:
            out = [header, f"Reviewer focus: {plan.get('focus', 'general review')}"]
            if len(parts) > 1:
                out.append(f"This is part {parts.index(part) + 1} of {len(parts)} of a large PR. "
                           f"Only judge the files in this part: {', '.join(part['files'])}")
            out.append("\nDIFF:\n" + part["diff"])
            files = [context[p] for p in [*base_context, *extra]]
            if files:
                out.append("\nCONTEXT FILES (for reference):\n" + "\n\n".join(files))
            if lint or tests:
                out.append(f"\nTOOL RESULTS:\n{lint}\n\n{tests}")
            return "\n".join(out)

        base_context = list(context)
        kept: list[dict[str, Any]] = []
        rejected = 0
        verdicts: list[str] = []
        failed: dict[str, list[str]] = {}  # agent -> files it could not check
        errors: list[BaseException] = []
        answers = 0

        # 3) SPECIALISTS run IN PARALLEL on each part; each can request more files once.
        #    Parts run one after another to stay inside free-tier rate limits.
        for index, part in enumerate(parts, 1):
            in_part = set(part["files"])
            label = f"[part {index}/{len(parts)}] " if len(parts) > 1 else ""
            findings: list[dict[str, Any]] = []
            extra: list[str] = []
            t0 = time.monotonic()

            async def ask(agent: str, text: str) -> Any:
                return await asyncio.to_thread(llm, prompts.SPECIALISTS[agent], text)

            text = evidence(part, extra)
            first = await asyncio.gather(*(ask(a, text) for a in agents), return_exceptions=True)
            outputs: dict[str, Any] = dict(zip(agents, first, strict=True))

            retry: list[str] = []
            for agent, out in outputs.items():
                if isinstance(out, dict):
                    wanted = [p for p in _as_list(out.get("need_files"))
                              if isinstance(p, str) and p not in base_context]
                    if wanted:
                        note(f"🔁 {label}{agent} agent asked for {wanted}")
                        await read_context(wanted, 2, in_part)
                        extra += [p for p in wanted[:2] if p in context and p not in extra]
                        retry.append(agent)
            if retry:
                text = evidence(part, extra)
                again = await asyncio.gather(*(ask(a, text) for a in retry), return_exceptions=True)
                outputs.update(zip(retry, again, strict=True))

            for agent, out in outputs.items():
                if isinstance(out, BaseException):
                    note(f"⚠️ {label}{agent} agent failed: {out}")
                    failed.setdefault(agent, []).extend(part["files"])
                    errors.append(out)
                    continue
                answers += 1
                got = _normalize(out, agent, in_part)
                findings += got
                note(f"🤖 {label}{AGENT_LABEL[agent]} agent: {len(got)} finding(s)")
            note(f"⏱️ {label}Specialists finished together in {time.monotonic() - t0:.0f}s")
            if not findings:
                continue

            # 4) VERIFIER filters false positives and duplicates.
            part_kept: list[dict[str, Any]] = []
            candidates = [{"id": i, **{k: f[k] for k in ("agent", "file", "line", "severity",
                          "title", "explanation")}} for i, f in enumerate(findings)]
            try:
                v = llm(prompts.VERIFIER, "CANDIDATE FINDINGS:\n" + json.dumps(candidates, indent=1)
                        + "\n\nEVIDENCE:\n" + evidence(part, extra), max_tokens=2000)
                if isinstance(v, dict) and v.get("verdict"):
                    verdicts.append(str(v["verdict"]))
                for k in _as_list(v.get("keep") if isinstance(v, dict) else None):
                    if isinstance(k, dict) and isinstance(k.get("id"), int) \
                            and 0 <= k["id"] < len(findings):
                        f = dict(findings[k["id"]])
                        sev = str(k.get("severity", f["severity"])).lower()
                        f["severity"] = sev if sev in SEVERITY_ORDER else f["severity"]
                        if f not in part_kept:
                            part_kept.append(f)
            except Exception as e:  # noqa: BLE001
                note(f"⚠️ {label}Verifier failed ({e}); keeping only high/medium findings")
                part_kept = [f for f in findings if f["severity"] != "low"]
            kept += part_kept
            rejected += len(findings) - len(part_kept)
            note(f"✅ {label}Verifier kept {len(part_kept)}, filtered {len(findings) - len(part_kept)}")

        if not answers:
            reason = str(errors[0]) if errors else ""
            raise ReviewFailed(f"every AI agent failed, so no review was posted. Cause: {reason}")
        if verdicts:
            verdict = " ".join(verdicts)
        elif failed or not_reviewed:
            verdict = "No issues found in the parts that were checked."
        else:
            verdict = "No issues found by the specialist agents."
        note(f"⏱️ AI review took {time.monotonic() - started_all:.0f}s in total")

        kept.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["file"], f["line"]))
        summary = _render_summary(plan, kept, rejected, verdict, lint, tests, agents, failed,
                                  len(changed), len(parts), not_reviewed)

        # 5) Post through MCP.
        posted = None
        if dry_run:
            note("🧾 Dry run - nothing posted")
        else:
            comments = [{"path": f["file"], "line": f["line"], "body": _comment_body(f)}
                        for f in kept]
            posted = json.loads(await _tool(client, "post_review", {
                "repo": repo, "number": number, "summary": summary, "comments": comments}))
            note(f"📬 Posted {posted.get('posted')} · {posted.get('url', '')}")

    return ReviewResult(summary, kept, rejected, posted, steps, not_reviewed)
