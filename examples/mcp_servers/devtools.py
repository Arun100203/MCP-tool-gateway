"""Sample upstream MCP server: source control and CI (GitHub-like). Deterministic fake data for demos and tests.

Run:  python -m examples.mcp_servers.devtools            (stdio)
      python -m examples.mcp_servers.devtools --http 9001 (Streamable HTTP on :9001/mcp)
"""

from __future__ import annotations

import sys
from typing import Annotated, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

server = MCPServer("devtools", instructions="Source control, pull requests, issues and CI pipelines.")
RO = ToolAnnotations(read_only_hint=True)
DESTRUCTIVE = ToolAnnotations(destructive_hint=True)
IDEMPOTENT = ToolAnnotations(idempotent_hint=True)

Repo = Annotated[str, Field(description="Repository in 'owner/name' form, e.g. 'acme/payments-api'")]


@server.tool(annotations=RO)
def list_repositories(org: Annotated[str, Field(description="Organization or user login")],
                      visibility: Literal["all", "public", "private"] = "all",
                      limit: Annotated[int, Field(ge=1, le=100, description="Max repositories")] = 20) -> dict:
    """List repositories in an organization with their default branch, language and last push time."""
    repos = [{"name": f"{org}/{n}", "default_branch": "main", "language": lang, "private": i % 2 == 0}
             for i, (n, lang) in enumerate([("payments-api", "Python"), ("web-app", "TypeScript"),
                                            ("infra", "HCL"), ("mobile", "Kotlin"), ("data-pipelines", "Python")])]
    return {"repositories": repos[:limit]}


@server.tool(annotations=RO)
def get_repository(repo: Repo) -> dict:
    """Get repository details: description, topics, default branch, open issue and PR counts, branch protection."""
    return {"repo": repo, "description": "Payments service", "default_branch": "main", "open_issues": 12,
            "open_prs": 4, "topics": ["payments", "fastapi"], "protected_branches": ["main"]}


@server.tool(annotations=RO)
def search_code(query: Annotated[str, Field(description="Code search query, supports 'path:' and 'lang:' filters")],
                repo: Annotated[str | None, Field(description="Limit to one repository")] = None,
                limit: int = 10) -> dict:
    """Search source code across repositories and return matching files with line snippets."""
    return {"matches": [{"repo": repo or "acme/payments-api", "path": "app/billing/refunds.py", "line": 42,
                         "snippet": f"def process_refund(...):  # matched '{query}'"}][:limit]}


@server.tool(annotations=RO)
def get_file_contents(repo: Repo, path: Annotated[str, Field(description="File path in the repository")],
                      ref: Annotated[str, Field(description="Branch, tag or commit SHA")] = "main") -> str:
    """Read the contents of a file at a given branch, tag or commit."""
    return f"# {repo}:{path}@{ref}\n" + "\n".join(f"line {i}: example content" for i in range(1, 40))


@server.tool(annotations=RO)
def list_commits(repo: Repo, branch: str = "main", since: Annotated[str | None, Field(
        description="ISO date; only commits after it")] = None, limit: int = 20) -> dict:
    """List recent commits on a branch with author, message and SHA."""
    return {"commits": [{"sha": f"a1b2c3{i}", "author": "dev@acme.io", "message": f"Fix flaky test #{i}"}
                        for i in range(min(limit, 5))]}


@server.tool(annotations=IDEMPOTENT)
def create_branch(repo: Repo, branch: Annotated[str, Field(description="New branch name")],
                  from_ref: Annotated[str, Field(description="Branch or SHA to branch from")] = "main") -> dict:
    """Create a new branch from an existing branch or commit."""
    return {"created": True, "repo": repo, "branch": branch, "from": from_ref}


@server.tool(annotations=DESTRUCTIVE)
def delete_branch(repo: Repo, branch: str) -> dict:
    """Permanently delete a branch. Cannot be undone if the branch is not merged."""
    return {"deleted": True, "repo": repo, "branch": branch}


@server.tool(annotations=RO)
def list_pull_requests(repo: Repo, state: Literal["open", "closed", "all"] = "open",
                       author: Annotated[str | None, Field(description="Filter by author login")] = None,
                       limit: int = 20) -> dict:
    """List pull requests in a repository, filterable by state and author."""
    return {"pull_requests": [{"number": 100 + i, "title": f"Feature {i}", "author": author or "alice",
                               "state": state, "checks": "passing" if i % 2 else "failing"} for i in range(4)][:limit]}


@server.tool(annotations=RO)
def get_pull_request(repo: Repo, number: Annotated[int, Field(description="Pull request number")]) -> dict:
    """Get one pull request with description, changed files, review status and CI check results."""
    return {"number": number, "title": "Add refund webhooks", "files_changed": 7, "additions": 240,
            "deletions": 31, "reviews": [{"by": "bob", "state": "APPROVED"}], "checks": {"ci": "passing"}}


@server.tool()
def create_pull_request(repo: Repo, title: str, head: Annotated[str, Field(description="Source branch")],
                        base: Annotated[str, Field(description="Target branch")] = "main",
                        body: Annotated[str, Field(description="Markdown description")] = "",
                        draft: bool = False) -> dict:
    """Open a new pull request from a head branch into a base branch."""
    return {"number": 128, "url": f"https://git.example.com/{repo}/pull/128", "title": title, "draft": draft}


@server.tool()
def review_pull_request(repo: Repo, number: int, event: Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"],
                        body: str = "") -> dict:
    """Submit a review on a pull request: approve, request changes or comment."""
    return {"number": number, "review": event, "submitted": True}


@server.tool(annotations=DESTRUCTIVE)
def merge_pull_request(repo: Repo, number: int, method: Literal["merge", "squash", "rebase"] = "squash") -> dict:
    """Merge a pull request into its base branch. This changes the base branch and cannot be undone easily."""
    return {"merged": True, "number": number, "method": method, "sha": "f00dbabe"}


@server.tool(annotations=RO)
def list_issues(repo: Repo, state: Literal["open", "closed", "all"] = "open",
                labels: Annotated[list[str] | None, Field(description="Only issues with all these labels")] = None,
                limit: int = 20) -> dict:
    """List issues in a repository, filterable by state and labels."""
    return {"issues": [{"number": 10 + i, "title": f"Bug {i}", "labels": labels or ["bug"]} for i in range(3)]}


@server.tool()
def create_issue(repo: Repo, title: Annotated[str, Field(description="Issue title")],
                 body: Annotated[str, Field(description="Markdown body")] = "",
                 labels: list[str] | None = None, assignees: list[str] | None = None) -> dict:
    """Create a new issue (bug report or task) in a repository."""
    return {"number": 57, "url": f"https://git.example.com/{repo}/issues/57", "title": title}


@server.tool()
def add_issue_comment(repo: Repo, number: int, body: str) -> dict:
    """Add a comment to an issue or pull request."""
    return {"commented": True, "number": number}


@server.tool(annotations=RO)
def list_workflow_runs(repo: Repo, workflow: Annotated[str | None, Field(description="Workflow file name")] = None,
                       status: Literal["any", "success", "failure", "in_progress"] = "any", limit: int = 10) -> dict:
    """List CI workflow runs (build/test pipelines) with status, branch and duration."""
    return {"runs": [{"id": 9000 + i, "workflow": workflow or "ci.yml", "status": "failure" if i == 0 else "success",
                      "branch": "main", "duration_s": 300 + i} for i in range(limit if limit < 5 else 5)]}


@server.tool(annotations=RO)
def get_workflow_run(repo: Repo, run_id: int) -> dict:
    """Get one CI workflow run with job steps and the log tail of failed steps."""
    return {"id": run_id, "status": "failure", "failed_step": "pytest", "log_tail": "FAILED tests/test_refund.py"}


@server.tool()
async def run_workflow(repo: Repo, workflow: Annotated[str, Field(description="Workflow file, e.g. 'deploy.yml'")],
                       ref: str = "main", duration_s: Annotated[float, Field(
                           description="Demo only: simulated runtime in seconds")] = 3.0,
                       ctx: Context | None = None) -> dict:
    """Trigger a CI/CD workflow (build, test or deploy pipeline) and wait for it to finish. Can take many minutes."""
    steps = 5
    for i in range(steps):
        await anyio.sleep(duration_s / steps)
        if ctx:
            await ctx.report_progress(i + 1, steps, f"step {i + 1}/{steps}")
    return {"run_id": 9100, "workflow": workflow, "ref": ref, "conclusion": "success", "duration_s": duration_s}


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--http":
        server.run("streamable-http", host="127.0.0.1", port=int(sys.argv[2]))
    else:
        server.run()
