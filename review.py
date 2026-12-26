#!/usr/bin/env python3
"""Pariksha - free multi-agent AI code reviewer for GitHub pull requests.

Usage:
    python review.py OWNER/REPO PR_NUMBER [--repo-path PATH] [--dry-run] [--out FILE]

Examples:
    python review.py Nithin-yelamati/ai-agent 3 --dry-run
    python review.py Nithin-yelamati/ai-agent 3 --repo-path ../ai-agent
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=value lines) so no extra package is needed."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main() -> int:
    load_dotenv(ROOT / ".env")
    load_dotenv(Path.cwd() / ".env")

    ap = argparse.ArgumentParser(description="Free multi-agent AI reviewer for GitHub PRs")
    ap.add_argument("repo", help="owner/name, e.g. Nithin-yelamati/ai-agent")
    ap.add_argument("pr", type=int, help="pull request number")
    ap.add_argument("--repo-path", help="local checkout of the PR branch (enables lint + tests)")
    ap.add_argument("--dry-run", action="store_true", help="print the review, don't post it")
    ap.add_argument("--out", help="also save the review summary to this markdown file")
    args = ap.parse_args()

    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # emoji-safe output on Windows

    repo_path = None
    if args.repo_path:
        repo_path = str(Path(args.repo_path).resolve())
        os.environ.setdefault("PARIKSHA_WORKSPACE", repo_path)

    from pr_agents.orchestrator import review_pr

    try:
        result = asyncio.run(
            review_pr(args.repo, args.pr, repo_path=repo_path, dry_run=args.dry_run,
                      log=lambda m: print(m, flush=True))
        )
    except BaseException as e:  # show a readable error, not a traceback
        if isinstance(e, KeyboardInterrupt):
            raise
        root = e
        while isinstance(root, BaseExceptionGroup) and root.exceptions:
            root = root.exceptions[0]
        print(f"\n❌ Review failed: {root}", file=sys.stderr)
        return 1
    print("\n" + "=" * 70 + "\n" + result.summary_markdown)
    if args.dry_run and result.findings:
        print("\n### Inline comments that would be posted")
        for f in result.findings:
            print(f"\n--- {f['file']}:{f['line']} [{f['severity']}] {f['title']}\n"
                  f"{f['explanation']}\nFix: {f['suggestion']}")
    if args.out:
        Path(args.out).write_text(result.summary_markdown, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
