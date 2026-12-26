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
