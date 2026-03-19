# Code Review Agent

An MCP (Model Context Protocol) server that automates end-to-end GitHub PR code reviews. Connect it to any MCP-compatible AI client (Claude Desktop, Cursor, etc.) and get a full structured review with a single prompt.

## How It Works

The server exposes 7 chained tools that run in sequence to produce a complete code review:

| Tool | What It Does |
|------|-------------|
| `fetch_pr_diff` | Pulls PR diff, metadata, and changed file list from GitHub API |
| `summarize_pr` | Generates a high-level summary and risk assessment (low / medium / high) |
| `run_static_analysis` | Runs `pylint` on changed Python files fetched from the PR head branch |
| `check_test_coverage` | Estimates test coverage for changed modules |
| `query_similar_issues` | Scans the diff against a SQLite knowledge base of known anti-patterns |
| `generate_review_comments` | Combines all signals into structured, actionable Markdown review comments |
| `post_github_review` | Posts the final review to the PR via GitHub API (APPROVE / REQUEST_CHANGES / COMMENT) |

## Sample Prompt

Once connected to Cursor or Claude Desktop:
```
Review PR #5918 in pallets/flask. Fetch the diff, summarize it, run static analysis,
check test coverage, and scan for known issues. Do not post the review yet.
```

The agent will run all tools in order and return a full structured report covering summary, risk level, lint findings, coverage gaps, and any recurring anti-patterns detected.

## Key Features

- **End-to-end automation** — one prompt triggers the full review pipeline from diff fetch to posted review
- **Self-improving knowledge base** — the SQLite pattern database grows smarter with every review, tracking recurring anti-patterns across PRs and incrementing hit counts each time one is detected
- **Real GitHub integration** — reads live PR data and posts reviews directly via the GitHub REST API
- **Risk scoring** — heuristic risk assessment based on diff size, number of files touched, and presence of sensitive file paths (auth, payment, config, etc.)
- **Zero token exposure** — GitHub token is configured once in `mcp.json` and never passed through the chat interface

## Setup
```bash
git clone https://github.com/architsinghh/code-review-agent
cd code-review-agent
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Add to your `~/.cursor/mcp.json`:
```json
{
  "mcpServers": {
    "code-review-agent": {
      "command": "/path/to/venv/bin/python3",
      "args": ["/path/to/server.py"],
      "env": {
        "GITHUB_TOKEN": "ghp_yourtoken"
      }
    }
  }
}
```

## Requirements

- Python 3.11+
- GitHub personal access token with `repo` scope
- `fastmcp`, `httpx`, `pylint`, `sqlalchemy`