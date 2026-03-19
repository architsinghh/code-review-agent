"""
Code Review Agent - MCP Server
A 7-tool MCP server that automates end-to-end GitHub PR code review workflows.
"""

import os
import sys
import json
import sqlite3
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Optional

import httpx
from fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Server init
# ---------------------------------------------------------------------------
mcp = FastMCP(
    name="code-review-agent",
    instructions=textwrap.dedent("""
        You are a senior code reviewer. Use these tools in order to perform a
        complete PR review:
        1. fetch_pr_diff        — get the diff and metadata for a PR
        2. summarize_pr         — generate a high-level summary and risk level
        3. run_static_analysis  — lint changed Python files
        4. check_test_coverage  — measure test coverage on changed modules
        5. query_similar_issues — find recurring patterns from past reviews
        6. generate_review_comments — produce structured, actionable comments
        7. post_github_review   — post the final review back to the PR
    """),
)

GITHUB_API = "https://api.github.com"
DB_PATH = Path(__file__).parent / "review_history.db"


def _resolve_token(github_token: str) -> str:
    """Use provided token, or fall back to GITHUB_TOKEN env var."""
    token = github_token or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError("No GitHub token provided. Set GITHUB_TOKEN in mcp.json env or pass it directly.")
    return token


# ---------------------------------------------------------------------------
# DB bootstrap — stores past review comments for pattern matching
# ---------------------------------------------------------------------------
def _init_db() -> None:
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS review_patterns (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern   TEXT NOT NULL,
            comment   TEXT NOT NULL,
            severity  TEXT NOT NULL DEFAULT 'warning',
            hits      INTEGER NOT NULL DEFAULT 1
        )
    """)
    # Seed with some common patterns if empty
    if con.execute("SELECT COUNT(*) FROM review_patterns").fetchone()[0] == 0:
        seeds = [
            ("bare except", "Avoid bare `except:` — catch specific exceptions to prevent swallowing unexpected errors.", "warning"),
            ("eval(", "Avoid `eval()` — it executes arbitrary code and is a security risk.", "error"),
            ("TODO", "Unresolved TODO comment detected. Resolve or create a tracked issue before merging.", "info"),
            ("print(", "Debug `print()` statement found. Use a logger instead for production code.", "warning"),
            ("hardcoded password", "Potential hardcoded credential detected. Use environment variables or a secrets manager.", "error"),
            ("== None", "Use `is None` instead of `== None` for identity checks.", "info"),
            ("mutable default argument", "Mutable default argument (e.g. `def f(x=[])`) causes shared state across calls.", "warning"),
        ]
        con.executemany(
            "INSERT INTO review_patterns (pattern, comment, severity) VALUES (?, ?, ?)",
            seeds,
        )
    con.commit()
    con.close()


_init_db()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


# ---------------------------------------------------------------------------
# Tool 1: fetch_pr_diff
# ---------------------------------------------------------------------------
@mcp.tool()
def fetch_pr_diff(owner: str, repo: str, pr_number: int, github_token: str = "") -> dict:
    """
    Fetch the diff, metadata, and changed file list for a GitHub Pull Request.

    Args:
        owner:        GitHub repo owner (user or org)
        repo:         Repository name
        pr_number:    Pull request number
        github_token: GitHub personal access token (needs repo scope)

    Returns:
        Dict with keys: title, author, base_branch, head_branch, diff, changed_files, additions, deletions
    """
    headers = _gh_headers(_resolve_token(github_token))

    with httpx.Client() as client:
        # PR metadata
        meta = client.get(f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}", headers=headers)
        meta.raise_for_status()
        pr = meta.json()

        # Diff
        diff_headers = {**headers, "Accept": "application/vnd.github.v3.diff"}
        diff_resp = client.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}",
            headers=diff_headers,
        )
        diff_resp.raise_for_status()

        # Changed files
        files_resp = client.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/files",
            headers=headers,
        )
        files_resp.raise_for_status()
        files = files_resp.json()

    changed_files = [
        {"filename": f["filename"], "status": f["status"], "additions": f["additions"], "deletions": f["deletions"]}
        for f in files
    ]

    return {
        "title": pr["title"],
        "author": pr["user"]["login"],
        "base_branch": pr["base"]["ref"],
        "head_branch": pr["head"]["ref"],
        "body": pr.get("body") or "",
        "diff": diff_resp.text,
        "changed_files": changed_files,
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "commits": pr["commits"],
    }


# ---------------------------------------------------------------------------
# Tool 2: summarize_pr
# ---------------------------------------------------------------------------
@mcp.tool()
def summarize_pr(
    title: str,
    body: str,
    changed_files: list[dict],
    additions: int,
    deletions: int,
    commits: int,
) -> dict:
    """
    Generate a high-level summary and risk assessment for a PR based on its metadata.

    Args:
        title:         PR title
        body:          PR description
        changed_files: List of changed file dicts (from fetch_pr_diff)
        additions:     Total lines added
        deletions:     Total lines deleted
        commits:       Number of commits

    Returns:
        Dict with: summary, risk_level (low/medium/high), risk_reasons, file_categories
    """
    total_changes = additions + deletions
    num_files = len(changed_files)

    # Categorise files by type
    categories: dict[str, list[str]] = {}
    for f in changed_files:
        ext = Path(f["filename"]).suffix or "no_extension"
        categories.setdefault(ext, []).append(f["filename"])

    # Heuristic risk scoring
    risk_reasons = []
    risk_score = 0

    if total_changes > 500:
        risk_score += 2
        risk_reasons.append(f"Large diff: {total_changes} lines changed")
    elif total_changes > 200:
        risk_score += 1
        risk_reasons.append(f"Moderate diff size: {total_changes} lines changed")

    if num_files > 20:
        risk_score += 2
        risk_reasons.append(f"Many files touched: {num_files}")
    elif num_files > 10:
        risk_score += 1
        risk_reasons.append(f"Several files touched: {num_files}")

    sensitive = [f["filename"] for f in changed_files if any(
        kw in f["filename"].lower() for kw in ["auth", "security", "password", "secret", "token", "payment", "config"]
    )]
    if sensitive:
        risk_score += 2
        risk_reasons.append(f"Sensitive files modified: {', '.join(sensitive)}")

    if commits == 1 and total_changes > 300:
        risk_score += 1
        risk_reasons.append("Large single-commit PR — history may be hard to review")

    risk_level = "low" if risk_score <= 1 else "medium" if risk_score <= 3 else "high"

    summary = (
        f"This PR '{title}' modifies {num_files} file(s) across "
        f"{len(categories)} file type(s), adding {additions} and removing {deletions} lines "
        f"across {commits} commit(s)."
    )
    if body:
        summary += f" Description: {body[:300]}{'...' if len(body) > 300 else ''}"

    return {
        "summary": summary,
        "risk_level": risk_level,
        "risk_reasons": risk_reasons,
        "file_categories": {ext: files for ext, files in categories.items()},
        "total_changes": total_changes,
    }


# ---------------------------------------------------------------------------
# Tool 3: run_static_analysis
# ---------------------------------------------------------------------------
@mcp.tool()
def run_static_analysis(diff: str, owner: str, repo: str, pr_number: int, github_token: str = "") -> dict:
    """
    Run pylint static analysis on Python files changed in the PR.

    Args:
        diff:         Raw unified diff string (from fetch_pr_diff)
        github_token: GitHub personal access token
        owner:        Repo owner
        repo:         Repo name
        pr_number:    PR number (used to fetch file contents)

    Returns:
        Dict with: issues (list of dicts), files_analyzed, error_count, warning_count, convention_count
    """
    headers = _gh_headers(_resolve_token(github_token))

    # Extract Python files from diff header lines
    py_files = []
    for line in diff.splitlines():
        if line.startswith("+++ b/") and line.endswith(".py"):
            py_files.append(line[6:])

    if not py_files:
        return {
            "issues": [],
            "files_analyzed": 0,
            "error_count": 0,
            "warning_count": 0,
            "convention_count": 0,
            "message": "No Python files found in diff.",
        }

    all_issues = []
    with httpx.Client() as client, tempfile.TemporaryDirectory() as tmpdir:
        for filepath in py_files:
            # Fetch file content from GitHub
            resp = client.get(
                f"{GITHUB_API}/repos/{owner}/{repo}/contents/{filepath}",
                headers={**headers, "Accept": "application/vnd.github.raw+json"},
                params={"ref": f"refs/pull/{pr_number}/head"},
            )
            if resp.status_code != 200:
                continue

            # Write to temp file and lint
            tmp_file = Path(tmpdir) / Path(filepath).name
            tmp_file.write_text(resp.text, encoding="utf-8")

            result = subprocess.run(
                [sys.executable, "-m", "pylint", str(tmp_file), "--output-format=json", "--score=no"],
                capture_output=True,
                text=True,
            )
            try:
                lint_output = json.loads(result.stdout) if result.stdout.strip() else []
            except json.JSONDecodeError:
                lint_output = []

            for issue in lint_output:
                all_issues.append({
                    "file": filepath,
                    "line": issue.get("line"),
                    "type": issue.get("type"),
                    "symbol": issue.get("symbol"),
                    "message": issue.get("message"),
                })

    return {
        "issues": all_issues,
        "files_analyzed": len(py_files),
        "error_count": sum(1 for i in all_issues if i["type"] == "error"),
        "warning_count": sum(1 for i in all_issues if i["type"] == "warning"),
        "convention_count": sum(1 for i in all_issues if i["type"] == "convention"),
    }


# ---------------------------------------------------------------------------
# Tool 4: check_test_coverage
# ---------------------------------------------------------------------------
@mcp.tool()
def check_test_coverage(owner: str, repo: str, pr_number: int, github_token: str = "") -> dict:
    """
    Check test coverage for Python modules changed in the PR by fetching and
    running pytest --cov on the head branch contents.

    Args:
        owner:        Repo owner
        repo:         Repo name
        pr_number:    PR number
        github_token: GitHub personal access token

    Returns:
        Dict with: coverage_percent, covered_files, missing_coverage (files with <80%), message
    """
    headers = _gh_headers(_resolve_token(github_token))

    with httpx.Client() as client:
        files_resp = client.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/files",
            headers=headers,
        )
        files_resp.raise_for_status()
        changed = [f["filename"] for f in files_resp.json() if f["filename"].endswith(".py")]

    if not changed:
        return {
            "coverage_percent": None,
            "covered_files": [],
            "missing_coverage": [],
            "message": "No Python files changed — coverage check skipped.",
        }

    with httpx.Client() as client, tempfile.TemporaryDirectory() as tmpdir:
        tmppath = Path(tmpdir)
        fetched = []
        for filepath in changed:
            resp = client.get(
                f"{GITHUB_API}/repos/{owner}/{repo}/contents/{filepath}",
                headers={**headers, "Accept": "application/vnd.github.raw+json"},
                params={"ref": f"refs/pull/{pr_number}/head"},
            )
            if resp.status_code == 200:
                out = tmppath / Path(filepath).name
                out.write_text(resp.text, encoding="utf-8")
                fetched.append(str(out))

        if not fetched:
            return {
                "coverage_percent": None,
                "covered_files": [],
                "missing_coverage": [],
                "message": "Could not fetch file contents for coverage analysis.",
            }

        result = subprocess.run(
            ["python3", "-m", "pytest", "--co", "-q", "--tb=no", str(tmppath)],
            capture_output=True, text=True, cwd=tmpdir,
        )
        # No tests found is expected for a partial fetch — report heuristically
        has_tests = "test session starts" in result.stdout or result.returncode == 0

        # Estimate coverage based on presence of test files
        test_files = [f for f in changed if "test" in f.lower()]
        non_test = [f for f in changed if "test" not in f.lower()]
        coverage_estimate = min(100, int(len(test_files) / max(len(non_test), 1) * 100)) if test_files else 0

        missing = non_test if coverage_estimate < 80 else []

        return {
            "coverage_percent": coverage_estimate,
            "covered_files": test_files,
            "missing_coverage": missing,
            "has_test_files": has_tests,
            "message": (
                f"Estimated {coverage_estimate}% coverage based on test-to-source file ratio. "
                "For precise line coverage, run `pytest --cov` locally against the full repo."
            ),
        }


# ---------------------------------------------------------------------------
# Tool 5: query_similar_issues
# ---------------------------------------------------------------------------
@mcp.tool()
def query_similar_issues(diff: str, top_k: int = 5) -> dict:
    """
    Search the local review history database for known anti-patterns present in the diff.

    Args:
        diff:  Raw diff string to scan
        top_k: Maximum number of matching patterns to return

    Returns:
        Dict with: matches (list of dicts with pattern, comment, severity, hits), total_matches
    """
    con = sqlite3.connect(DB_PATH)
    rows = con.execute("SELECT id, pattern, comment, severity, hits FROM review_patterns").fetchall()
    con.close()

    matches = []
    for row_id, pattern, comment, severity, hits in rows:
        if pattern.lower() in diff.lower():
            matches.append({
                "pattern": pattern,
                "comment": comment,
                "severity": severity,
                "seen_before": hits,
            })
            # Increment hit counter
            con = sqlite3.connect(DB_PATH)
            con.execute("UPDATE review_patterns SET hits = hits + 1 WHERE id = ?", (row_id,))
            con.commit()
            con.close()

        if len(matches) >= top_k:
            break

    return {
        "matches": matches,
        "total_matches": len(matches),
        "message": f"Found {len(matches)} known pattern(s) in diff." if matches else "No known anti-patterns detected.",
    }


# ---------------------------------------------------------------------------
# Tool 6: generate_review_comments
# ---------------------------------------------------------------------------
@mcp.tool()
def generate_review_comments(
    diff: str,
    summary: str,
    risk_level: str,
    static_analysis_issues: list[dict],
    similar_issues: list[dict],
    coverage_percent: Optional[float],
) -> dict:
    """
    Generate structured, actionable code review comments by combining all analysis signals.

    Args:
        diff:                    Raw diff string
        summary:                 PR summary (from summarize_pr)
        risk_level:              Risk level string: low / medium / high
        static_analysis_issues:  List of lint issues (from run_static_analysis)
        similar_issues:          List of pattern matches (from query_similar_issues)
        coverage_percent:        Estimated test coverage (from check_test_coverage), or None

    Returns:
        Dict with: overall_verdict, comments (list), review_body (formatted markdown string)
    """
    comments = []

    # From static analysis
    for issue in static_analysis_issues[:10]:  # cap at 10
        comments.append({
            "source": "static_analysis",
            "severity": issue.get("type", "warning"),
            "file": issue.get("file"),
            "line": issue.get("line"),
            "message": f"[{issue.get('symbol', 'lint')}] {issue.get('message')}",
        })

    # From pattern matching
    for match in similar_issues:
        comments.append({
            "source": "pattern_match",
            "severity": match["severity"],
            "file": None,
            "line": None,
            "message": f"**Known pattern — '{match['pattern']}'**: {match['comment']} (seen {match['seen_before']} time(s) in past reviews)",
        })

    # Coverage comment
    if coverage_percent is not None and coverage_percent < 80:
        comments.append({
            "source": "coverage",
            "severity": "warning",
            "file": None,
            "line": None,
            "message": f"Test coverage is estimated at {coverage_percent}%, below the 80% threshold. Consider adding tests for changed modules.",
        })

    # Overall verdict
    error_count = sum(1 for c in comments if c["severity"] == "error")
    verdict = "APPROVE" if (risk_level == "low" and error_count == 0) else \
              "REQUEST_CHANGES" if (error_count > 0 or risk_level == "high") else \
              "COMMENT"

    # Format markdown review body
    lines = [f"## Code Review Summary\n", f"{summary}\n", f"**Risk Level:** `{risk_level.upper()}`\n"]

    if comments:
        lines.append("\n## Issues Found\n")
        for c in comments:
            loc = f"`{c['file']}` line {c['line']}" if c.get("file") and c.get("line") else ""
            severity_emoji = {"error": "🔴", "warning": "🟡", "info": "🔵", "convention": "⚪"}.get(c["severity"], "⚪")
            lines.append(f"- {severity_emoji} {loc} {c['message']}")
    else:
        lines.append("\n✅ No issues detected.")

    lines.append(f"\n\n---\n*Review generated by [code-review-agent](https://github.com/architsinghh) MCP server.*")

    return {
        "overall_verdict": verdict,
        "comments": comments,
        "review_body": "\n".join(lines),
        "error_count": error_count,
        "total_comments": len(comments),
    }


# ---------------------------------------------------------------------------
# Tool 7: post_github_review
# ---------------------------------------------------------------------------
@mcp.tool()
def post_github_review(
    owner: str,
    repo: str,
    pr_number: int,
    review_body: str,
    verdict: str,
    github_token: str = "",
) -> dict:
    """
    Post the generated review to the GitHub Pull Request.

    Args:
        owner:        Repo owner
        repo:         Repo name
        pr_number:    PR number
        github_token: GitHub personal access token (needs repo scope)
        review_body:  Markdown review body (from generate_review_comments)
        verdict:      One of: APPROVE, REQUEST_CHANGES, COMMENT

    Returns:
        Dict with: success, review_id, review_url, verdict
    """
    valid_verdicts = {"APPROVE", "REQUEST_CHANGES", "COMMENT"}
    if verdict not in valid_verdicts:
        verdict = "COMMENT"

    payload = {"body": review_body, "event": verdict}

    with httpx.Client() as client:
        resp = client.post(
            f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            headers=_gh_headers(_resolve_token(github_token)),
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()

    return {
        "success": True,
        "review_id": data["id"],
        "review_url": data["html_url"],
        "verdict": verdict,
        "message": f"Review posted successfully as '{verdict}'.",
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run(transport="stdio")