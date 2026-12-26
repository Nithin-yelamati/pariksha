"""The agent team. Every GitHub/test action goes through the MCP server's tools.

Flow:  PLANNER -> gather evidence via MCP tools -> SPECIALISTS (bugs, security,
quality; each may ask for more files once) -> VERIFIER -> post_review via MCP.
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


def _render_summary(plan: dict[str, Any], kept: list[dict[str, Any]], rejected: int,
                    verdict: str, lint: str, tests: str, agents: list[str],
                    failed: list[str] | None = None) -> str:
    failed = failed or []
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
    if failed:
        names = ", ".join(AGENT_LABEL.get(a, a) for a in failed)
        lines += ["", f"> ⚠️ **Partial review:** the {names} agent(s) could not run this time, "
                      "so their checks are missing. Re-run the workflow to get a full review."]
    if kept:
        lines += ["", "### Findings"]
        for f in kept:
            lines.append(f"- {SEVERITY_ICON[f['severity']]} `{f['file']}:{f['line']}` - {f['title']}")
    elif not failed:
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

        diff = await _tool(client, "get_pr_diff",
                           {"repo": repo, "number": number, "max_chars": DIFF_BUDGET})
        header = (f"PR title: {pr['title']}\nPR description: {pr['body'][:1500] or '(none)'}\n"
                  f"Changed files: {', '.join(sorted(changed))}\n")

        started_all = time.monotonic()
        # 1) PLANNER decides which agents run and which extra files to read.
        try:
            plan = llm(prompts.PLANNER, header + "\nDIFF:\n" + diff, max_tokens=1500)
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

        async def read_context(paths: list[Any], limit: int) -> None:
            for path in [str(p) for p in paths if isinstance(p, str)][:limit]:
                if path in context or path in changed:
                    continue
                try:
                    context[path] = await _tool(client, "read_file", {
                        "repo": repo, "path": path, "ref": pr["head_sha"],
                        "max_chars": CONTEXT_FILE_CHARS})
                    note(f"📖 Read context file {path}")
                except ToolError:
                    note(f"   (could not read {path})")

        await read_context(_as_list(plan.get("extra_files")), 3)

        # 2) Evidence from real tools (only when we have a local checkout).
        lint = tests = ""
        if repo_path:
            lint = await _tool(client, "run_linter",
                               {"files": sorted(changed), "repo_path": repo_path})
            note("🧹 " + lint.splitlines()[0])
            tests = await _tool(client, "run_tests", {"repo_path": repo_path})
            note("🧪 " + tests.splitlines()[0])

        def evidence() -> str:
            parts = [header, f"Reviewer focus: {plan.get('focus', 'general review')}",
                     "\nDIFF:\n" + diff]
            if context:
                parts.append("\nCONTEXT FILES (unchanged, for reference):\n"
                             + "\n\n".join(context.values()))
            if lint or tests:
                parts.append(f"\nTOOL RESULTS:\n{lint}\n\n{tests}")
            return "\n".join(parts)

        # 3) SPECIALISTS run IN PARALLEL; each can request more files once (agentic tool use).
        findings: list[dict[str, Any]] = []
        t0 = time.monotonic()

        async def ask(agent: str) -> Any:
            return await asyncio.to_thread(llm, prompts.SPECIALISTS[agent], evidence())

        first = await asyncio.gather(*(ask(a) for a in agents), return_exceptions=True)
        outputs: dict[str, Any] = dict(zip(agents, first, strict=True))

        retry: list[str] = []
        for agent, out in outputs.items():
            if isinstance(out, dict):
                wanted = [p for p in _as_list(out.get("need_files")) if p not in context]
                if wanted:
                    note(f"🔁 {agent} agent asked for {wanted}")
                    await read_context(wanted, 2)
                    retry.append(agent)
        if retry:
            again = await asyncio.gather(*(ask(a) for a in retry), return_exceptions=True)
            outputs.update(zip(retry, again, strict=True))

        failed: list[str] = []
        for agent, out in outputs.items():
            if isinstance(out, BaseException):
                note(f"⚠️ {agent} agent failed: {out}")
                failed.append(agent)
                continue
            got = _normalize(out, agent, changed)
            findings += got
            note(f"🤖 {AGENT_LABEL[agent]} agent: {len(got)} finding(s)")
        note(f"⏱️ Specialists finished together in {time.monotonic() - t0:.0f}s")
        if len(failed) == len(agents):
            reason = next((str(o) for o in outputs.values() if isinstance(o, BaseException)), "")
            raise ReviewFailed(f"every AI agent failed, so no review was posted. Cause: {reason}")

        # 4) VERIFIER filters false positives and duplicates.
        kept: list[dict[str, Any]] = []
        rejected = 0
        verdict = ""
        if findings:
            candidates = [{"id": i, **{k: f[k] for k in ("agent", "file", "line", "severity",
                          "title", "explanation")}} for i, f in enumerate(findings)]
            try:
                v = llm(prompts.VERIFIER, "CANDIDATE FINDINGS:\n" + json.dumps(candidates, indent=1)
                        + "\n\nEVIDENCE:\n" + evidence(), max_tokens=2000)
                verdict = str(v.get("verdict", "")) if isinstance(v, dict) else ""
                for k in _as_list(v.get("keep") if isinstance(v, dict) else None):
                    if isinstance(k, dict) and isinstance(k.get("id"), int) \
                            and 0 <= k["id"] < len(findings):
                        f = dict(findings[k["id"]])
                        sev = str(k.get("severity", f["severity"])).lower()
                        f["severity"] = sev if sev in SEVERITY_ORDER else f["severity"]
                        if f not in kept:
                            kept.append(f)
                rejected = len(findings) - len(kept)
            except Exception as e:  # noqa: BLE001
                note(f"⚠️ Verifier failed ({e}); keeping only high/medium findings")
                kept = [f for f in findings if f["severity"] != "low"]
                rejected = len(findings) - len(kept)
            note(f"✅ Verifier kept {len(kept)}, filtered {rejected}")
        elif failed:
            verdict = "No issues found by the agents that ran."
        else:
            verdict = "No issues found by the specialist agents."
        note(f"⏱️ AI review took {time.monotonic() - started_all:.0f}s in total")

        kept.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["file"], f["line"]))
        summary = _render_summary(plan, kept, rejected, verdict, lint, tests, agents, failed)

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

    return ReviewResult(summary, kept, rejected, posted, steps)
