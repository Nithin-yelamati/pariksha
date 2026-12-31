"""Offline tests: no GitHub or LLM calls are made (both are faked)."""

from __future__ import annotations

import asyncio
import json
import textwrap

import pytest

from pr_agents import orchestrator
from pr_agents.llm import extract_json
from reviewer_mcp import github_api, local_checks
from reviewer_mcp.diff_utils import annotate_patch, commentable_lines, should_skip, split_diff
from reviewer_mcp.server import mcp

PATCH = textwrap.dedent("""\
    @@ -1,4 +1,6 @@
     def divide(a, b):
    -    return a / b
    +    if b == 0:
    +        return None
    +    return a / b
    +API_KEY = "sk-live-123"
     # end
    \\ No newline at end of file""")


def test_diff_line_numbers():
    assert commentable_lines(PATCH) == {1, 2, 3, 4, 5, 6}
    annotated = annotate_patch(PATCH)
    assert "    2 +     if b == 0:" in annotated
    assert "      -     return a / b" in annotated
    assert "No newline" not in annotated


def test_skip_noise_files():
    assert should_skip("package-lock.json")
    assert should_skip("web/dist/app.min.js")
    assert not should_skip("src/app.py")


@pytest.mark.parametrize("reply", [
    '{"a": 1}',
    '```json\n{"a": 1}\n```',
    'Sure! Here you go:\n{"a": 1}\nHope it helps',
])
def test_extract_json(reply):
    assert extract_json(reply) == {"a": 1}


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A local checkout with a lint error and a failing test."""
    (tmp_path / "calc.py").write_text(
        "import os\n\ndef divide(a, b):\n    if b == 0:\n        return None\n"
        "    return a / b\nAPI_KEY = 'sk-live-123'\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parent.parent))\n"
        "from calc import divide\n\ndef test_zero():\n    assert divide(1, 0) == 0\n"
    )
    monkeypatch.setenv("PARIKSHA_WORKSPACE", str(tmp_path))
    return tmp_path


def test_local_checks(fake_repo):
    lint = local_checks.run_linter(str(fake_repo), ["calc.py"])
    assert "issues found" in lint or "skipped" in lint
    tests = local_checks.run_tests(str(fake_repo))
    assert tests.startswith("TESTS: FAILED")


def test_workspace_boundary(fake_repo):
    with pytest.raises(ValueError):
        local_checks.safe_path("/etc")


def test_full_review_offline(fake_repo, monkeypatch):
    posted = {}
    monkeypatch.setattr(github_api, "get_pr", lambda r, n: {
        "title": "Handle divide by zero", "body": "Fixes crash", "user": {"login": "nithin"},
        "head": {"sha": "abc123", "ref": "fix"}, "base": {"ref": "main"}})
    monkeypatch.setattr(github_api, "get_pr_files", lambda r, n: [
        {"filename": "calc.py", "status": "modified", "additions": 4, "deletions": 1,
         "patch": PATCH},
        {"filename": "package-lock.json", "status": "modified", "additions": 900,
         "deletions": 10, "patch": "@@ -1 +1 @@\n-x\n+y"}])
    monkeypatch.setattr(github_api, "get_file", lambda r, p, ref="": "def helper():\n    pass\n")

    def fake_review(repo, number, sha, body, comments):
        posted.update(sha=sha, body=body, comments=comments)
        return {"html_url": "https://github.com/x/y/pull/1#review"}

    monkeypatch.setattr(github_api, "create_review", fake_review)

    calls = []

    def fake_llm(system, user, **kw):
        calls.append(system.split("\n")[0])
        if "PLANNER" in system:
            return {"summary": "Guards divide()", "risk": "medium",
                    "agents": ["bugs", "security"], "extra_files": ["utils.py"], "focus": "zero"}
        if "BUG HUNTER" in system:
            assert "TESTS: FAILED" in user  # agents see real tool evidence
            return {"findings": [
                {"file": "calc.py", "line": 3, "severity": "medium", "title": "Returns None",
                 "explanation": "Test expects 0", "suggestion": "return 0"},
                {"file": "calc.py", "line": 99, "severity": "low", "title": "Out of diff",
                 "explanation": "x", "suggestion": ""}]}
        if "SECURITY" in system:
            return {"findings": [{"file": "calc.py", "line": 5, "severity": "high",
                    "title": "Hard-coded API key", "explanation": "Secret in source",
                    "suggestion": "Use os.environ"}]}
        if "VERIFIER" in system:
            return {"keep": [{"id": 0, "severity": "medium"}, {"id": 2, "severity": "high"}],
                    "rejected": [{"id": 1, "reason": "speculative"}], "verdict": "Needs fixes."}
        raise AssertionError(system)

    result = asyncio.run(orchestrator.review_pr(
        "x/y", 1, repo_path=str(fake_repo), server=mcp, llm=fake_llm, log=lambda m: None))

    assert [f["title"] for f in result.findings] == ["Hard-coded API key", "Returns None"]
    assert result.rejected == 1
    assert posted["sha"] == "abc123"
    assert {c["line"] for c in posted["comments"]} == {3, 5}
    assert "Pariksha AI Review" in posted["body"]
    assert len(calls) == 4  # planner, 2 specialists, verifier


def test_post_review_moves_bad_lines_to_summary(monkeypatch):
    sent = {}
    monkeypatch.setattr(github_api, "get_pr", lambda r, n: {"head": {"sha": "s"}})
    monkeypatch.setattr(github_api, "get_pr_files", lambda r, n: [
        {"filename": "calc.py", "patch": PATCH}])
    monkeypatch.setattr(github_api, "create_review",
                        lambda *a: sent.update(body=a[3], comments=a[4]) or {"html_url": "u"})

    async def go():
        from mcp import Client
        async with Client(mcp) as c:
            r = await c.call_tool("post_review", {
                "repo": "x/y", "number": 1, "summary": "S",
                "comments": [{"path": "calc.py", "line": 2, "body": "ok"},
                             {"path": "calc.py", "line": 50, "body": "far away"}]})
            return json.loads(r.content[0].text)

    out = asyncio.run(go())
    assert out["inline_comments"] == 1
    assert "calc.py:50" in sent["body"]


def test_llm_falls_back_to_next_model(monkeypatch):
    import io
    import urllib.error

    from pr_agents import llm

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "busy-model,good-model")
    llm._SICK.clear()
    tried = []

    def fake_post(p, payload, timeout=60):
        tried.append(payload["model"])
        if payload["model"] == "busy-model":
            raise urllib.error.HTTPError("u", 503, "busy", {}, io.BytesIO(b"high demand"))
        return {"choices": [{"message": {"content": "OK"}}]}

    monkeypatch.setattr(llm, "_post", fake_post)
    assert llm.chat("s", "u") == "OK"
    assert tried == ["busy-model", "good-model"]
    assert llm.chat("s", "u") == "OK"  # busy model is now skipped first
    assert tried[-1] == "good-model" and tried[2] == "good-model"


def _fake_pr(monkeypatch, posted):
    monkeypatch.setattr(github_api, "get_pr", lambda r, n: {
        "title": "t", "body": "", "user": {"login": "n"},
        "head": {"sha": "s", "ref": "b"}, "base": {"ref": "main"}})
    monkeypatch.setattr(github_api, "get_pr_files", lambda r, n: [
        {"filename": "calc.py", "status": "modified", "additions": 4, "deletions": 1, "patch": PATCH}])
    monkeypatch.setattr(github_api, "create_review",
                        lambda *a: posted.append(a[3]) or {"html_url": "u"})


def test_all_agents_failing_posts_nothing_and_raises(monkeypatch):
    posted = []
    _fake_pr(monkeypatch, posted)

    def no_key(system, user, **kw):
        raise RuntimeError("No LLM configured")

    with pytest.raises(orchestrator.ReviewFailed, match="No LLM configured"):
        asyncio.run(orchestrator.review_pr("x/y", 1, server=mcp, llm=no_key, log=lambda m: None))
    assert posted == []  # never a fake "no problems found"


def test_partial_failure_is_reported_not_hidden(monkeypatch):
    posted = []
    _fake_pr(monkeypatch, posted)

    def flaky(system, user, **kw):
        if "PLANNER" in system:
            return {"agents": ["bugs", "security"]}
        if "SECURITY" in system:
            raise RuntimeError("503 busy")
        return {"findings": []}

    asyncio.run(orchestrator.review_pr("x/y", 1, server=mcp, llm=flaky, log=lambda m: None))
    body = posted[0]
    assert "Partial review" in body and "Security" in body
    assert "No problems worth flagging" not in body


def test_test_output_drops_progress_dots(fake_repo):
    (fake_repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n")
    out = local_checks.run_tests(str(fake_repo))
    assert out.startswith("TESTS: passed") and "1 passed" in out
    assert not any(set(line.split("[")[0].strip()) <= set(".sFExX") and line.strip()
                   for line in out.splitlines()[1:] if "%" in line)


def _big_file(name, lines, width=60):
    body = "\n".join(f"+x{i} = '{'a' * width}'" for i in range(lines))
    return {"filename": name, "status": "added", "additions": lines, "deletions": 0,
            "patch": f"@@ -0,0 +1,{lines} @@\n{body}"}


def test_split_diff_covers_every_line_within_budget():
    files = [_big_file("tests/test_a.py", 30), _big_file("app/huge.py", 200), _big_file("app/b.py", 20)]
    out = split_diff(files, 3000, 50)
    assert out["not_reviewed"] == []
    assert all(len(p["diff"]) <= 3000 for p in out["parts"])
    text = "\n".join(p["diff"] for p in out["parts"])
    for f in files:
        assert f["filename"] in text
    assert all(f"{n:>5} + x{n - 1} = " in text for n in range(1, 201))  # line numbers survive the cut
    assert out["parts"][0]["files"] == ["app/huge.py"]  # app code first
    assert out["parts"][-1]["files"] == ["tests/test_a.py"]  # tests last


def test_split_diff_names_what_it_leaves_out():
    files = [_big_file("app/a.py", 30), _big_file("app/huge.py", 200), _big_file("tests/test_a.py", 60),
             {"filename": "app/no_patch.py", "status": "modified", "additions": 9000, "deletions": 0},
             {"filename": "app/renamed.py", "status": "renamed", "additions": 0, "deletions": 0}]
    out = split_diff(files, 3000, 2)
    assert len(out["parts"]) == 2
    assert {"app/huge.py", "app/no_patch.py", "tests/test_a.py"} <= set(out["not_reviewed"])
    assert "app/a.py" not in out["not_reviewed"]


def _run_big_pr(monkeypatch, files, max_parts, llm):
    posted = []
    _fake_pr(monkeypatch, posted)
    monkeypatch.setattr(github_api, "get_pr_files", lambda r, n: files)
    monkeypatch.setattr(orchestrator, "DIFF_BUDGET", 3000)
    monkeypatch.setattr(orchestrator, "MAX_PARTS", max_parts)
    result = asyncio.run(orchestrator.review_pr("x/y", 1, server=mcp, llm=llm, log=lambda m: None))
    return posted[0], result


def test_bug_in_a_late_file_is_found(monkeypatch):
    late = _big_file("app/z.py", 5)
    late["patch"] += "\n+PASSWORD = 'hunter2'"
    late["additions"] = 6
    files = [_big_file("app/a.py", 35), _big_file("app/b.py", 35), late]

    def llm(system, user, **kw):
        if "PLANNER" in system:
            return {"agents": ["security"]}
        if "SECURITY" in system and "hunter2" in user:
            return {"findings": [{"file": "app/z.py", "line": 6, "severity": "high",
                                  "title": "Hard-coded password"}]}
        if "VERIFIER" in system:
            assert "hunter2" in user  # the verifier sees the part the finding came from
            return {"keep": [{"id": 0, "severity": "high"}], "verdict": "Remove the password."}
        return {"findings": []}

    body, result = _run_big_pr(monkeypatch, files, 6, llm)
    assert [f["title"] for f in result.findings] == ["Hard-coded password"]
    assert "3 of 3 file(s) fully read" in body and "Not fully reviewed" not in body


def test_uncovered_files_are_named_never_called_clean(monkeypatch):
    files = [_big_file("app/a.py", 35), _big_file("app/b.py", 35), _big_file("app/c.py", 35)]
    body, result = _run_big_pr(monkeypatch, files, 2, lambda s, u, **kw: {"findings": []})
    assert result.not_reviewed == ["app/c.py"]
    assert "Not fully reviewed (1 of 3 files)" in body and "`app/c.py`" in body
    assert "No problems worth flagging" not in body


def test_failure_on_one_part_names_its_files(monkeypatch):
    files = [_big_file("app/a.py", 35), _big_file("app/b.py", 35)]

    def llm(system, user, **kw):
        if "BUG HUNTER" in system and "part 2 of 2" in user:
            raise RuntimeError("429 rate limit")
        return {"findings": []}

    body, _ = _run_big_pr(monkeypatch, files, 6, llm)
    assert "Partial review" in body and "Bug agent(s) could not run on `app/b.py`" in body
    assert "No problems worth flagging" not in body
