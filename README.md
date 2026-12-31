# 🧪 Pariksha: a free multi-agent AI code reviewer built on MCP

**Pariksha** (పరీక్ష, "examination") reviews every GitHub pull request using a **team of AI agents**.
They read the diff, run your linter and tests, discuss what they find, filter out false alarms,
and post inline review comments on the PR.

All of its GitHub and code-checking actions go through its own **MCP (Model Context Protocol) server**.
That same server also works in Claude Desktop, Cursor or VS Code.

**Cost: ₹0.** It runs on free LLM tiers (Groq, Gemini) and free GitHub Actions.

---

## See it in action

These are real screenshots of Pariksha reviewing [a demo pull request](https://github.com/Nithin-yelamati/pariksha/pull/1) with bugs added on purpose.

**The review summary**

![Pariksha's review summary: 3 high and 1 medium finding, 1 filtered by the verifier](docs/images/review-summary.png)

**Comments on the exact lines**

| Hard-coded API key | SQL injection |
|---|---|
| ![Inline comment on a hard-coded API key](docs/images/finding-api-key.png) | ![Inline comment on an SQL injection risk](docs/images/finding-sql-injection.png) |

![Inline comment on a loop that skips the first order and can divide by zero](docs/images/finding-off-by-one.png)

It isn't perfect: it missed that `get_user` crashes when no user is found, and the Quality agent failed during this run. Reviews now show a warning when an agent fails.

---

## How it works

```mermaid
flowchart LR
    PR[Pull request opened] --> GA[GitHub Action]
    GA --> P[🧭 Planner agent]
    P -->|MCP tools| MCP[(Pariksha MCP server)]
    MCP --> GH[GitHub API: PR, diff, files]
    MCP --> LT[ruff linter + pytest]
    P --> B[🐞 Bug agent]
    P --> S[🔐 Security agent]
    P --> Q[✨ Quality agent]
    B & S & Q -->|may request more files| MCP
    B & S & Q --> V[✅ Verifier agent]
    V -->|post_review tool| MCP
    MCP --> C[Inline comments on the PR]
```

1. The **Planner** reads the PR, rates the risk, picks which specialists to run, and chooses extra files to read for context.
2. The **MCP tools** gather evidence: an annotated diff, context files, and *real* linter and test results.
3. **Specialist agents** (Bugs, Security, Quality) review the code. Each one can ask for more files before it decides, which makes this agentic tool use, not a single prompt.
4. The **Verifier** checks every finding against the evidence and drops duplicates, speculation and style nitpicks.
5. The review is posted with inline comments on the exact lines plus a summary table.

### MCP server tools

| Tool | What it does |
|---|---|
| `get_pull_request` | Gets the PR title, description, author, head commit and changed files |
| `get_pr_diff` | Gets the diff with new-file line numbers, split into parts for large PRs (skips lock and generated files) |
| `read_file` | Reads any repo file at any commit, for context |
| `run_linter` | Runs `ruff` on changed Python files |
| `run_tests` | Runs the project's `pytest` suite |
| `post_review` | Posts a review with inline comments; comments on lines outside the diff go into the summary instead |

---

## Quick start (local)

```bash
git clone https://github.com/Nithin-yelamati/pariksha.git
cd pariksha
python -m venv .venv
.venv\Scripts\activate          # Windows   (Linux/Mac: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env          # Windows   (Linux/Mac: cp .env.example .env)
```

Fill in `.env`:

| Key | Where to get it (free) |
|---|---|
| `GITHUB_TOKEN` | github.com → Settings → Developer settings → Personal access tokens |
| `GROQ_API_KEY` | https://console.groq.com/keys (no card needed) |
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey (optional fallback) |

Review any PR without posting anything:

```bash
python review.py OWNER/REPO 12 --dry-run
```

Include linting and tests by pointing at a local checkout of the PR branch, and post the review for real:

```bash
python review.py OWNER/REPO 12 --repo-path ../that-repo
```

---

## Automatic reviews with GitHub Actions

1. Push this project to GitHub as `pariksha` (or change `PARIKSHA_REPO` in the workflow).
2. Copy `.github/workflows/pariksha-review.yml` into the repo you want reviewed.
3. In that repo, go to **Settings → Secrets and variables → Actions** and add `GROQ_API_KEY` (and optionally `GEMINI_API_KEY`).
4. Open a PR. A few minutes later, the review appears.

`GITHUB_TOKEN` is provided automatically by Actions.

---

## Use the MCP server in Claude Desktop / Cursor

```bash
pip install -e .
```

Add this to your client's MCP config (in Claude Desktop: Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "pariksha": {
      "command": "pariksha-mcp",
      "env": { "GITHUB_TOKEN": "ghp_...", "PARIKSHA_WORKSPACE": "C:\\Users\\you\\code" }
    }
  }
}
```

Then ask: *"Review PR #3 in Nithin-yelamati/ai-agent and post your comments."*

---

## Free LLMs with automatic fallback

Providers and models are tried in order. If a model is rate-limited, overloaded or slow, the next one takes over, and a busy model is skipped for 5 minutes.

| Provider | Default model | Override |
|---|---|---|
| Groq | `openai/gpt-oss-120b`, then `openai/gpt-oss-20b` | `GROQ_MODEL` (comma list) |
| Gemini | `gemini-flash-latest`, then `gemini-flash-lite-latest` | `GEMINI_MODEL` (comma list) |
| Any OpenAI-compatible API (your own LLM router, Ollama, OpenRouter…) | — | `CUSTOM_LLM_URL`, `CUSTOM_LLM_MODEL` |

A small PR uses about 5–7 LLM calls (planner, up to 3 specialists, verifier). A large PR is split into parts, and each part uses up to 3 specialist calls (more if an agent asks for extra files) plus a verifier call when there are findings, so very large PRs can hit free-tier limits.
Free providers sometimes retire models. If you get a "model not found" error, set the `*_MODEL` variable to a current model.

> Note: Gemini's free tier may use your prompts to improve Google's products. Use it with public code, or stick to Groq.

---

## Large pull requests

Each agent reads about 24,000 characters of diff at a time. Larger PRs are split into parts, app code first, then tests and docs, and every part is reviewed.

| Variable | Default | What it does |
|---|---|---|
| `PARIKSHA_DIFF_CHARS` | `24000` | Diff characters per part |
| `PARIKSHA_MAX_PARTS` | `6` | Most parts to review in one PR |

Every review shows its coverage. If a file can't be covered, or an agent fails on some files, the review names them and never says "No problems" about the PR.

---

## Safety

- **Workspace boundary:** `run_linter`/`run_tests` refuse paths outside `PARIKSHA_WORKSPACE`.
- **Forked PRs are skipped** in Actions, so untrusted code never runs with your secrets.
- **Verifier agent + line validation:** wrong or out-of-diff comments are filtered or moved to the summary, never posted on the wrong line.
- **Minimal permissions:** the Action only gets `contents: read`, `pull-requests: write`.

---

## Project structure

```
pariksha/
├── reviewer_mcp/          # the MCP server
│   ├── server.py          #   6 MCP tools
│   ├── github_api.py      #   GitHub REST client (stdlib only)
│   ├── diff_utils.py      #   diff parsing + line numbers
│   └── local_checks.py    #   ruff + pytest runners (sandboxed to workspace)
├── pr_agents/             # the agent team
│   ├── orchestrator.py    #   planner → specialists → verifier, talks to MCP
│   ├── prompts.py         #   agent prompts
│   └── llm.py             #   Groq → Gemini → custom fallback
├── review.py              # CLI entry point
├── tests/                 # offline end-to-end tests (fake GitHub + fake LLM)
└── .github/workflows/     # PR review + CI
```

## Tests

```bash
pytest -q
```

The tests run fully offline. They fake GitHub and the LLM, but use the real MCP server, the real diff parser, and real ruff/pytest runs.

## Roadmap

- [ ] Language support beyond Python (eslint, go vet)
- [ ] `/pariksha fix` comment command that opens a fix PR
- [ ] Remember past false positives per repo
- [ ] Web dashboard of review history

---

Built by **Nithin Yelamati** ([GitHub](https://github.com/Nithin-yelamati) · [LinkedIn](https://www.linkedin.com/in/nithinyelamati)). MIT License.
