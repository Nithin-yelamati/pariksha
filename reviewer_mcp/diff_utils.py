"""Helpers for reading GitHub unified-diff patches."""

from __future__ import annotations

import fnmatch
import re

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

# Files that are noise for a reviewer (generated, vendored, lock files, binaries).
SKIP_PATTERNS = [
    "*.lock", "package-lock.json", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
    "*.min.js", "*.min.css", "*.map", "*.svg", "*.png", "*.jpg", "*.jpeg", "*.gif",
    "*.ico", "*.pdf", "*.zip", "*.ipynb", "dist/*", "build/*", "vendor/*",
    "node_modules/*", "*_pb2.py", "*.generated.*",
]


def should_skip(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(name, p) for p in SKIP_PATTERNS)


def _walk(patch: str):
    """Yield (kind, new_line_no or None, text) for each diff line."""
    new_line = 0
    for raw in patch.splitlines():
        m = HUNK_RE.match(raw)
        if m:
            new_line = int(m.group(1))
            yield "hunk", None, raw
            continue
        if raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        if raw.startswith("+"):
            yield "add", new_line, raw[1:]
            new_line += 1
        elif raw.startswith("-"):
            yield "del", None, raw[1:]
        else:
            yield "ctx", new_line, raw.removeprefix(" ")
            new_line += 1


def commentable_lines(patch: str | None) -> set[int]:
    """New-file line numbers GitHub accepts for inline review comments."""
    if not patch:
        return set()
    return {n for kind, n, _ in _walk(patch) if kind in ("add", "ctx") and n is not None}


def annotate_patch(patch: str | None) -> str:
    """Prefix each line with its new-file line number so LLMs cite real lines."""
    if not patch:
        return "(no textual diff - binary, renamed or too large)"
    out = []
    for kind, n, text in _walk(patch):
        if kind == "hunk":
            out.append(text)
        elif kind == "add":
            out.append(f"{n:>5} + {text}")
        elif kind == "ctx":
            out.append(f"{n:>5}   {text}")
        else:
            out.append(f"{'':>5} - {text}")
    return "\n".join(out)


def _is_secondary(path: str) -> bool:
    """Tests and docs: reviewed after the app code, so they are the first to go if a PR is huge."""
    name = path.rsplit("/", 1)[-1].lower()
    return (name.endswith((".md", ".rst", ".txt")) or name.startswith("test_")
            or path.startswith(("tests/", "docs/")) or "/tests/" in path)


def _split_lines(text: str, limit: int) -> list[str]:
    """Cut text into pieces of at most `limit` characters, only at line breaks where possible."""
    pieces: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # one enormous line (e.g. minified code)
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            pieces.append(current)
            current = ""
        current += line
    if current:
        pieces.append(current)
    return pieces


def split_diff(files: list[dict], max_chars: int, max_parts: int) -> dict:
    """Split a PR's changed files into parts that each fit an agent's diff budget.

    Returns {"parts": [{"files": [...], "diff": "..."}], "not_reviewed": [paths]}.
    A file larger than one part is cut across several. `not_reviewed` lists every file that is
    missing in whole or in part, so the review can say so instead of implying full coverage.
    """
    parts: list[dict] = []
    not_reviewed: list[str] = []
    reviewable = [f for f in files if not should_skip(f["filename"])]
    for f in sorted(reviewable, key=lambda f: _is_secondary(f["filename"])):
        path = f["filename"]
        added, deleted = f.get("additions", 0), f.get("deletions", 0)
        if not f.get("patch") and added + deleted > 0:  # GitHub leaves out very large patches
            not_reviewed.append(path)
            continue
        head = f"### {path} ({f.get('status', 'modified')}, +{added}/-{deleted})"
        room = max(max_chars - len(head) - 20, 200)
        pieces = _split_lines(annotate_patch(f.get("patch")), room) or [""]
        for i, piece in enumerate(pieces):
            block = f"{head}{' (continued)' if i else ''}\n{piece.rstrip()}\n"
            if not parts or len(parts[-1]["diff"]) + len(block) + 1 > max_chars:
                if len(parts) >= max_parts:
                    not_reviewed.append(path)
                    break
                parts.append({"files": [], "diff": ""})
            part = parts[-1]
            part["diff"] += ("\n" if part["diff"] else "") + block
            if path not in part["files"]:
                part["files"].append(path)
    return {"parts": parts, "not_reviewed": not_reviewed}
