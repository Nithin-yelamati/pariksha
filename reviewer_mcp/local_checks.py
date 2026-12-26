"""Run real tools (linter, tests) on a local checkout so agents verify, not guess."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

MAX_OUTPUT = 4000
_PROGRESS = re.compile(r"^[.sFExX]+\s*(\[\s*\d+%\])?$")


def workspace_root() -> Path:
    """Only paths inside this folder may be linted/tested (safety boundary)."""
    return Path(os.environ.get("PARIKSHA_WORKSPACE", os.getcwd())).resolve()


def safe_path(repo_path: str) -> Path:
    root = workspace_root()
    p = (root / repo_path).resolve() if not os.path.isabs(repo_path) else Path(repo_path).resolve()
    if p != root and root not in p.parents:
        raise ValueError(f"{p} is outside the allowed workspace {root} (set PARIKSHA_WORKSPACE)")
    if not p.is_dir():
        raise ValueError(f"{p} is not a directory")
    return p


def _tail(text: str, limit: int = MAX_OUTPUT) -> str:
    text = text.strip()
    return text if len(text) <= limit else "...(truncated)...\n" + text[-limit:]


def run_linter(repo_path: str, files: list[str]) -> str:
    root = safe_path(repo_path)
    py_files = []
    for f in files:
        full = (root / f).resolve()
        if f.endswith(".py") and full.is_file() and root in full.parents:
            py_files.append(str(full.relative_to(root)))
    if not py_files:
        return "LINT: skipped (no changed Python files found in checkout)"

    if shutil.which("ruff"):
        cmd = ["ruff"]
    else:
        cmd = [sys.executable, "-m", "ruff"]
    cmd += ["check", "--output-format=concise", "--no-cache", *py_files]
    try:
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=120, check=False,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return "LINT: skipped (ruff not installed - pip install ruff)"
    except subprocess.TimeoutExpired:
        return "LINT: timed out"
    out = (proc.stdout + proc.stderr).strip()
    if "No module named ruff" in out:
        return "LINT: skipped (ruff not installed - pip install ruff)"
    if proc.returncode == 0:
        return f"LINT: passed ({len(py_files)} file(s) checked)"
    return "LINT: issues found\n" + _tail(out)


def _has_tests(root: Path) -> bool:
    if (root / "pytest.ini").exists() or (root / "tests").is_dir() or (root / "test").is_dir():
        return True
    pyproject = root / "pyproject.toml"
    if pyproject.exists() and "pytest" in pyproject.read_text(errors="ignore"):
        return True
    return any(root.glob("test_*.py")) or any(root.glob("*_test.py"))


def run_tests(repo_path: str, timeout_seconds: int = 300) -> str:
    root = safe_path(repo_path)
    if not _has_tests(root):
        return "TESTS: skipped (no pytest tests found)"
    cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
           "--maxfail=20", "-rfE"]
    try:
        proc = subprocess.run(
            cmd, cwd=root, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
            timeout=max(10, int(timeout_seconds)),
        )
    except subprocess.TimeoutExpired:
        return f"TESTS: timed out after {timeout_seconds}s"
    out = proc.stdout + proc.stderr
    if "No module named pytest" in out:
        return "TESTS: skipped (pytest not installed)"
    status = {0: "passed", 1: "FAILED", 2: "interrupted", 3: "internal error",
              4: "usage error", 5: "no tests collected"}.get(proc.returncode, f"exit {proc.returncode}")
    # Drop pytest's progress-dot lines ("....s.. [ 42%]"); keep failures and the summary line.
    useful = [ln for ln in out.splitlines() if ln.strip() and not _PROGRESS.match(ln.strip())]
    return f"TESTS: {status}\n" + _tail("\n".join(useful))
