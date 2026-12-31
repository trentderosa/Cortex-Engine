"""The built-in GitHub connector: an MCP server over stdio that asks the `gh` command, with the account that is signed in there. It has no token of its own.

Local Cortex starts it (core/mcp_client.py). The tools that write are marked as such, and Cortex does them only after a click on a card.
"""
from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
from typing import Literal

SECONDS, MAX_ITEMS, MAX_BODY = 40, 50, 15_000
_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")


class GitHubError(Exception):
    """The message is for the user."""


def gh(*arguments: str, text: str | None = None) -> str:
    program = shutil.which("gh") or shutil.which("gh", path="/opt/homebrew/bin:/usr/local/bin")
    if not program:
        raise GitHubError("The gh command is not installed. In Terminal: brew install gh, then gh auth login")
    try:
        done = subprocess.run([program, *arguments], input=text or "", capture_output=True, text=True, timeout=SECONDS)
    except subprocess.TimeoutExpired:
        raise GitHubError("GitHub did not answer in time. If this was meant to write something, look at GitHub before you try again.") from None
    if done.returncode:
        if "auth login" in done.stderr:
            raise GitHubError("gh is not signed in. In Terminal: gh auth login")
        raise GitHubError(f"GitHub did not do this: {' '.join(done.stderr.split())[:300] or 'no reason given'}")
    return done.stdout


def _rows(*arguments: str) -> list[dict]:
    return json.loads(gh(*arguments) or "[]")


def _repo(name: str) -> str:
    """Only owner/name: never an address of another server, or an option for the command."""
    if not _REPO.fullmatch(name) or name.endswith("/.."):
        raise GitHubError("Name the repository as owner/name.")
    return name


def _number(number: int) -> str:
    if number < 1:
        raise GitHubError("The number must be at least 1.")
    return str(number)


def _limit(limit: int) -> str:
    return str(max(1, min(limit, MAX_ITEMS)))


def _body(text: str) -> str:
    if not text.strip() or len(text) > MAX_BODY:
        raise GitHubError(f"The text must have between 1 and {MAX_BODY} characters.")
    return text


def _lines(rows: list[str], nothing: str) -> str:
    return "\n".join(rows) or nothing


def gh_list_repos(limit: int = 30) -> str:
    """The user's own GitHub repositories, the last changed first."""
    rows = _rows("repo", "list", "--limit", _limit(limit), "--json", "nameWithOwner,description,isPrivate,pushedAt")
    return _lines([f"{r['nameWithOwner']} ({'private' if r['isPrivate'] else 'public'}, last push {(r['pushedAt'] or 'never')[:10]}) {r['description'] or ''}".strip() for r in rows], "No repositories.")


def gh_list_prs(repo: str, state: Literal["open", "closed", "merged", "all"] = "open", limit: int = 20) -> str:
    """The pull requests of a repository. repo: owner/name."""
    rows = _rows("pr", "list", "--repo", _repo(repo), "--state", state, "--limit", _limit(limit), "--json", "number,title,state,author,headRefName,updatedAt,isDraft")
    return _lines([f"#{r['number']} {r['title']} ({'draft' if r['isDraft'] else r['state'].lower()}, by {(r['author'] or {}).get('login', '?')}, branch {r['headRefName']}, updated {r['updatedAt'][:10]})" for r in rows], "No pull requests.")


def gh_pr_status(repo: str, number: int) -> str:
    """One pull request: its state, reviews, checks and description. repo: owner/name."""
    found = json.loads(gh("pr", "view", _number(number), "--repo", _repo(repo), "--json", "number,title,state,isDraft,mergeable,reviewDecision,statusCheckRollup,body,url"))
    checks = [f"- {c.get('name') or c.get('context')}: {(c.get('conclusion') or c.get('state') or c.get('status') or 'unknown').lower()}" for c in found["statusCheckRollup"] or []]
    return "\n".join([
        f"#{found['number']} {found['title']} ({'draft' if found['isDraft'] else found['state'].lower()})", found["url"], f"Mergeable: {found['mergeable'].lower()}", f"Reviews: {(found['reviewDecision'] or 'none').lower()}",
        "Checks:", *(checks or ["- none"]), "Description:", (found["body"] or "(none)")[:4000],
    ])  # fmt: skip


def gh_list_issues(repo: str, state: Literal["open", "closed", "all"] = "open", limit: int = 20) -> str:
    """The issues of a repository. repo: owner/name."""
    rows = _rows("issue", "list", "--repo", _repo(repo), "--state", state, "--limit", _limit(limit), "--json", "number,title,state,author,labels,updatedAt")
    return _lines([f"#{r['number']} {r['title']} ({r['state'].lower()}, by {(r['author'] or {}).get('login', '?')}, updated {r['updatedAt'][:10]}{''.join(', ' + label['name'] for label in r['labels'])})" for r in rows], "No issues.")


def gh_notifications(limit: int = 20) -> str:
    """The user's unread notifications on GitHub."""
    rows = _rows("api", "--method", "GET", "notifications", "-F", f"per_page={_limit(limit)}")
    return _lines([f"{r['updated_at'][:10]} {r['repository']['full_name']}: {r['subject']['title']} ({r['subject']['type']}, {r['reason']})" for r in rows], "No unread notifications.")


def gh_create_issue(repo: str, title: str, body: str) -> str:
    """Open a new issue. repo: owner/name."""
    if not title.strip() or len(title) > 256 or not title.isprintable():
        raise GitHubError("The title must be one line with at most 256 characters.")
    return "Created: " + gh("issue", "create", "--repo", _repo(repo), f"--title={title}", "--body-file=-", text=_body(body)).strip()


def gh_comment(repo: str, number: int, body: str) -> str:
    """Write a comment on an issue or a pull request. repo: owner/name."""
    return "Commented: " + gh("issue", "comment", _number(number), "--repo", _repo(repo), "--body-file=-", text=_body(body)).strip()


READS = (gh_list_repos, gh_list_prs, gh_pr_status, gh_list_issues, gh_notifications)
WRITES = (gh_create_issue, gh_comment)


def told(tool):
    """The SDK passes on only its own kind of error with its message."""
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(tool)
    def run(*arguments, **named):
        try:
            return tool(*arguments, **named)
        except GitHubError as exc:
            raise ToolError(str(exc)) from None

    return run


def build():
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer("GitHub")
    for tool in READS:
        server.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=False)(told(tool))
    for tool in WRITES:
        server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False), structured_output=False)(told(tool))
    return server


if __name__ == "__main__":
    build().run()
