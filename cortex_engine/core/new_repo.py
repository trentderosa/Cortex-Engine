"""Create New Repo: a private GitHub repository with a README, cloned into the new folder ~/code/<name>.

Only the user can start this, with two clicks in the project panel: plan() returns what the card shows, create() does exactly that. The agent
has no tool for it, also not with Full Autonomy. The name is the only thing that is chosen. The folder is always a new one directly in ~/code,
the repository is always private and belongs to the account that gh is signed in to, and nothing that exists is ever used or overwritten.
GitHub itself makes the first commit, with the README: nothing is pushed.
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from .local_git import GitError, GitRepo
from .local_github import PROTOCOL, _gh_path, gh, gh_json, look_up
from .local_workspace import Workspace, WorkspaceError, _true_path, is_sensitive

NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?")


def _base() -> Path:
    """~/code as the disk spells it, because to a Mac ~/Code is the same folder. A link is not followed: who uses this refuses it."""
    base = _true_path(Path.home()) / "code"
    return _true_path(base) if base.is_dir() and not base.is_symlink() else base


def _place(name: str) -> Path:
    """Where the new folder will be. Raises WorkspaceError if the name can't be used or is taken."""
    if not NAME.fullmatch(name):
        raise WorkspaceError("Use 1 to 50 lowercase letters, digits and hyphens for the name, for example my-project. It can't start or end with a hyphen.")
    if is_sensitive([name]):
        raise WorkspaceError("A folder with this name may hold secrets, so Cortex would not open it. Choose another name.")
    base = _base()
    if base.is_symlink() or (os.path.lexists(base) and not base.is_dir()):
        raise WorkspaceError("~/code is not an ordinary folder, so no new project is made in it.")
    if os.path.lexists(base / name):
        raise _taken(name)
    return base / name


def _taken(name: str) -> WorkspaceError:
    return WorkspaceError(f"~/code/{name} already exists. Choose another name, or attach that folder.")


def _on_github(repo: str) -> bool:
    found = gh_json(["api", f"repos/{repo}"], ok=(0, 1))  # for a missing one, gh prints GitHub's answer and fails
    if isinstance(found, dict) and str(found.get("status")) == "404":
        return False
    if isinstance(found, dict) and found.get("full_name"):
        return True
    raise GitError("GitHub did not say whether this repository exists. Try again.")


def plan(name: str) -> dict:
    """What would be made. Only looks: at the folder, and with gh at the account and whether the name is free there."""
    path = _place(name)
    account = gh_json(["api", "user"])["login"]
    repo = f"{account}/{name}"
    if _on_github(repo):
        raise GitError(f"{repo} already exists on GitHub. Choose another name.")
    return {"name": name, "path": str(path), "repo": repo, "account": account}


def create(shown: dict) -> dict:
    """Does what plan() returned, after the click. {"path", "connection": for Connect GitHub or None, "problem": why there is none}"""
    if plan(shown["name"]) != shown:
        raise GitError("The account on GitHub has changed since this was shown. Look at it again.")
    root = _make_folder(shown["name"])
    try:
        repo = GitRepo(Workspace(str(root)))  # before anything is on GitHub: whether it could be attached at all
        gh(["repo", "create", shown["repo"], "--private", "--add-readme", "--clone"], folder=root.parent, extra=_git_settings())
        if not repo.dir.is_dir():
            raise GitError("GitHub's gh program did not clone it.")
    except WorkspaceError as exc:
        try:
            root.rmdir()  # only works while it is empty
            left = ""
        except OSError:
            left = f"The folder {root} is still there, maybe incomplete."
        raise GitError(" ".join(part for part in (str(exc), _left_on_github(shown["repo"]), left) if part)) from exc
    try:
        repo.check()
        now = look_up(shown["repo"])
        if now["public"] or now["account"] != shown["account"]:
            raise GitError("GitHub does not show it as a private repository of this account.")
    except WorkspaceError as exc:
        return {"path": str(root), "connection": None, "problem": f"The repository and the folder were made, but GitHub is not connected yet. {exc}"}
    return {"path": str(root), "connection": {key: now[key] for key in ("repo", "account", "public")}, "problem": None}


def _left_on_github(repo: str) -> str:
    try:
        return f"https://github.com/{repo} exists now, so look at it there before you try again." if _on_github(repo) else ""
    except GitError:
        return f"Look at https://github.com/{repo} to see whether it exists now."


def _make_folder(name: str) -> Path:
    """An empty folder, which keeps the place: mkdir never takes over something that is there."""
    base = _base()
    try:
        base.mkdir(exist_ok=True)
        # Through the opened folder, so that it can't be swapped for a link in between.
        inside = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.mkdir(name, 0o755, dir_fd=inside)
        finally:
            os.close(inside)
    except FileExistsError as exc:
        raise _taken(name) from exc
    except OSError as exc:
        raise WorkspaceError(f"The folder ~/code/{name} could not be made.") from exc
    return base / name


def _git_settings() -> dict[str, str]:
    """For the clone that gh runs: like every other git command here, without the user's own settings, templates and hooks, and only over https."""
    settings = {
        "core.hooksPath": os.devnull, "init.templateDir": "", "credential.helper": f"!{shlex.quote(_gh_path())} auth git-credential",
        "url.https://github.com/.insteadOf": "git@github.com:", "protocol.allow": "never", f"protocol.{PROTOCOL}.allow": "always",
    }  # fmt: skip
    numbered = {f"GIT_CONFIG_{what}_{n}": text for n, pair in enumerate(settings.items()) for what, text in zip(("KEY", "VALUE"), pair)}
    return {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(len(settings)), **numbered}
