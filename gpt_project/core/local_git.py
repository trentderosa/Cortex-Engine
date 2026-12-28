"""Git for the local agent, on this computer and only in the attached folder. This part only reads and never uses the network
(local_github.py does the rest).

The model never writes a git command: it fills in a few fields, and the commands here are fixed. A repository's own settings can
name programs that git runs, even for `git status`. So only repositories with settings from a list of harmless ones are used, the
user's global settings are not read, and hooks are off.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from .local_workspace import Workspace, WorkspaceError, is_sensitive, make_diff
from .stop_signal import StopSignal

SECONDS = 20.0
MAX_OUTPUT_BYTES = 4_000_000
MAX_DIFF_CHARS = 16_000
MAX_SHOWN_FILES = 60
MAX_SHOWN_COMMITS = 10
MAX_PATHS = 200  # per git command

# Settings that can't make git run a program, use other files or contact a server. Section and key are lower case here.
_HARMLESS = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|symlinks|ignorecase|precomposeunicode|autocrlf|eol|safecrlf"
    r"|quotepath|abbrev|longpaths|trustctime|checkstat|preloadindex|untrackedcache|commitgraph|fsmonitor|hookspath)"  # the last two: see _FIXED
    r"|remote\..+\.(url|fetch|prune|tagopt|gh-resolved)"
    r"|branch\..+\.(remote|merge|rebase|description|vscode-merge-base|gh-merge-base|gk-merge-base|github-pr-owner-number|github-pr-base-branch)"
    r"|remote\.pushdefault|user\.(name|email)|init\.defaultbranch|pull\.(rebase|ff)|push\.(default|autosetupremote)|fetch\.prune|merge\.(ff|conflictstyle)"
    r"|(color|advice|rerere)\..+|gc\.(auto|autodetach|autopacklimit|pruneexpire)"
)
_FIXED = ["-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", "-c", "core.quotePath=false", "-c", "color.ui=false"]
DIFF = ["--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=all"]  # no renames: every file is checked by its own name
_UNFINISHED = {
    "MERGE_HEAD": "merge", "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert", "rebase-merge": "rebase", "rebase-apply": "rebase", "BISECT_LOG": "bisect",
}  # fmt: skip
_LOGIN = re.compile(r"//[^/@\s]+@")  # in an address
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class GitError(WorkspaceError):
    """Git can't do this. The message is meant for the user and the model."""


def _environment() -> dict[str, str]:
    """Without this app's own settings and keys, and without anything that points git elsewhere (GIT_DIR and the like)."""
    kept = {name: os.environ[name] for name in ("HOME", "USER", "PATH", "TMPDIR", "SYSTEMROOT") if name in os.environ}
    return {
        **kept, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_LITERAL_PATHSPECS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
    }  # fmt: skip


def one_line(text: str) -> str:
    return _CONTROL.sub("?", text)


def split_paths(output: str) -> list[str]:
    return [path for path in output.split("\0") if path]


def may_show(path: str) -> bool:
    return not is_sensitive(path.split("/"))


def run_program(
    name: str, command: list[str], folder: Path | str, env: dict[str, str], seconds: float, limit: int, stop: StopSignal | None = None,
    ok: tuple[int, ...] = (0,), given: str = "",
) -> tuple[int, str, bool]:  # fmt: skip
    """Runs a program, without a shell. (exit code, output, whether it was cut off at the limit). given: what it can read from its input."""
    stop = stop or StopSignal()
    with tempfile.TemporaryFile() as problems, tempfile.TemporaryFile() as source:
        source.write(given.encode("utf-8"))
        source.seek(0)
        try:
            process = subprocess.Popen(command, cwd=folder, env=env, stdin=source, stdout=subprocess.PIPE, stderr=problems)
        except OSError as exc:
            raise GitError(f"{name} could not be started.") from exc
        late = threading.Event()
        timer = threading.Timer(seconds, lambda: (late.set(), process.kill()))
        timer.start()
        try:
            with process, stop.on_stop(process.kill):
                data = process.stdout.read(limit + 1)
                cut = len(data) > limit
                if cut:
                    process.kill()
        finally:
            timer.cancel()
        stop.check()
        if late.is_set():
            raise GitError(f"{name} took too long and was stopped.")
        if not cut and process.returncode not in ok:
            problems.seek(0)
            said = _LOGIN.sub("//", problems.read(4000).decode("utf-8", errors="replace")).strip()
            raise GitError(f"{name} reported a problem: {one_line(' '.join(said.split()))[:600] or f'exit code {process.returncode}'}")
    return process.returncode, data[:limit].decode("utf-8", errors="replace"), cut


def find_repo(folder: Workspace) -> "GitRepo | None":
    """None if the folder is not a repository, or this computer has no git. Whether it can be used is checked at every call."""
    return GitRepo(folder) if os.path.lexists(folder.root / ".git") and shutil.which("git") else None


class GitRepo:
    def __init__(self, folder: Workspace, stop: StopSignal | None = None):
        self.folder = folder
        self.dir = folder.root / ".git"
        self.stop = stop

    # -- running git ---------------------------------------------------------------------------
    def run(
        self, args: list[str], ok: tuple[int, ...] = (0,), limit: int | None = None, extra: dict[str, str] | None = None, seconds: float | None = None,
        given: str = "",
    ) -> tuple[int, str, bool]:
        """(exit code, output, whether it was cut off at the limit)"""
        command = [shutil.which("git") or "git", "--no-pager", *_FIXED, f"--git-dir={self.dir}", f"--work-tree={self.folder.root}", *args]
        return run_program("Git", command, self.folder.root, {**_environment(), **(extra or {})}, seconds or SECONDS, limit or MAX_OUTPUT_BYTES, self.stop, ok, given)

    def git(self, *args: str) -> str:
        _, output, cut = self.run(list(args))
        if cut:
            raise GitError("This repository has too many files or changes for this.")
        return output

    def find(self, *args: str) -> str | None:
        """For questions that git answers with exit code 1 when there is nothing."""
        code, output, _ = self.run(list(args), ok=(0, 1))
        return output.strip() or None if code == 0 else None

    def check(self) -> None:
        """Raises GitError unless the folder is the top of an ordinary repository whose settings are harmless."""
        if self.dir.is_symlink() or not self.dir.is_dir():
            raise GitError("This folder is a git worktree or submodule. Git only works here if the folder has its own .git folder.")
        # A link would make git read, and later write, somewhere else.
        inside = [entry for name in (".", "objects", "objects/info", "refs", "refs/remotes", "info") for entry in self._entries(name)]
        if any(entry.is_symlink() for entry in inside) or any(os.path.lexists(self.dir / name) for name in ("commondir", "objects/info/alternates")):
            raise GitError("This repository keeps part of its data in another folder, so it can't be used here.")
        config = self.dir / "config"
        if not config.is_file():
            raise GitError("This repository's settings can't be read.")
        # Read as a plain file: nothing it says is followed or run.
        for line in split_paths(self.git("config", "--file", str(config), "--no-includes", "--list", "-z")):
            key, _, value = line.partition("\n")
            section, _, rest = key.partition(".")
            name, dot, last = rest.rpartition(".")
            if not _HARMLESS.fullmatch(f"{section.lower()}.{name}{dot}{last.lower()}") or (key.lower() == "core.bare" and value.lower() != "false"):
                # Without the part in the middle, which can be an address with a password.
                shown = one_line(f"{section}{'...' if name else '.'}{last}")[:100]
                raise GitError(
                    f"This repository has the setting '{shown}' in .git/config, which could run a program or use another place. "
                    "Cortex only works with repositories that have none of these."
                )

    def _entries(self, name: str) -> list[os.DirEntry]:
        try:
            with os.scandir(self.dir / name) as found:
                return list(found)
        except OSError:
            return []

    # -- what is where -------------------------------------------------------------------------
    def branch(self) -> str | None:
        """None when no branch is checked out."""
        # Not --short: with a tag of the same name that gives heads/main.
        ref = self.find("symbolic-ref", "-q", "HEAD")
        return ref.removeprefix("refs/heads/") if ref else None

    def has_commits(self) -> bool:
        return self.find("rev-parse", "--verify", "-q", "HEAD^{commit}") is not None

    def default_branch(self) -> str | None:
        """The main branch on GitHub, as far as this repository knows."""
        head = self.find("symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        if head:
            return head.removeprefix("refs/remotes/origin/")
        return next((name for name in ("main", "master") if self.remote_ref(name)), None)

    def remote_ref(self, branch: str | None) -> str | None:
        ref = f"refs/remotes/origin/{branch}"
        return ref if branch and self.find("rev-parse", "--verify", "-q", f"{ref}^{{commit}}") else None

    def unfinished(self) -> str | None:
        """What the user started in this repository and has not finished."""
        return next((what for name, what in _UNFINISHED.items() if os.path.lexists(self.dir / name)), None)

    def changed_files(self) -> dict[str, str]:
        """Every file that differs from the last commit, with what happened to it. Secrets are included: filter before showing."""
        output = self.git("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=all")
        names = {"?": "new", "A": "new", "D": "deleted", "U": "conflict"}
        found = {}
        for entry in split_paths(output):
            state = entry[:2]
            found[entry[3:]] = "conflict" if state in ("AA", "DD") or "U" in state else names.get(state.strip()[-1:], "changed")
        return found

    def _range(self) -> tuple[str, str] | None:
        """(where this branch left what is on GitHub, a name for it) or None if there is nothing to compare with."""
        branch = self.branch()
        ref = self.remote_ref(branch)
        name = f"origin/{branch}" if ref else f"origin/{self.default_branch()}"
        ref = ref or self.remote_ref(self.default_branch())
        return (ref, name) if ref else None

    # -- tools ---------------------------------------------------------------------------------
    def git_status(self) -> tuple[str, str]:
        self.check()
        branch, default = self.branch(), self.default_branch()
        lines = [f"Branch: {one_line(branch)}" if branch else "No branch is checked out."]
        if branch and branch == default:
            lines[0] += " (the default branch: new work belongs on its own branch)"
        if self.unfinished():
            lines.append(f"A {self.unfinished()} is in progress. The user has to finish it first.")
        found = self.changed_files()
        shown = [f"{state}: {one_line(path)}" for path, state in sorted(found.items()) if may_show(path)]
        lines.append(f"Files that differ from the last commit: {len(shown) or 'none'}")
        lines += [f"  {row}" for row in shown[:MAX_SHOWN_FILES]]
        if len(shown) > MAX_SHOWN_FILES:
            lines.append(f"  [and {len(shown) - MAX_SHOWN_FILES} more]")
        if len(shown) < len(found):
            lines.append(f"  [{len(found) - len(shown)} more may hold secrets, so their names are not shown]")
        lines += self._commits()
        return "\n".join(lines), f"{one_line(branch or 'no branch')[:80]}, {len(shown)} changed files"

    def _commits(self) -> list[str]:
        if not self.has_commits():
            return ["There are no commits yet."]
        base = self._range()
        if not base:
            return ["There is no copy of this repository on GitHub to compare with."]
        ref, name = base
        ahead, behind = self.git("rev-list", "--left-right", "--count", f"HEAD...{ref}").split()
        lines = [f"Compared with {one_line(name)}, as it was last fetched: {ahead} commits not pushed, {behind} commits missing here."]
        if ahead != "0":
            log = self.git("log", "-z", "--no-show-signature", f"--max-count={MAX_SHOWN_COMMITS}", "--format=%h %s", f"{ref}..HEAD")
            lines += [f"  {one_line(row)[:200]}" for row in split_paths(log)]
            if int(ahead) > MAX_SHOWN_COMMITS:
                lines.append(f"  [and {int(ahead) - MAX_SHOWN_COMMITS} older ones]")
        return lines

    def git_diff(self, path: str = ".", scope: str = "uncommitted") -> tuple[str, str]:
        self.check()
        if scope not in ("uncommitted", "branch"):
            raise GitError("scope must be 'uncommitted' or 'branch'.")
        wanted = self.folder.locate(path or ".")
        if not self.has_commits():
            raise GitError("There are no commits yet to compare with.")
        base, end, title = "HEAD", [], "Not committed yet"
        if scope == "branch":
            default = self.default_branch()
            ref = self.remote_ref(default)
            start = ref and self.find("merge-base", ref, "HEAD")
            if not start:
                raise GitError("There is no main branch from GitHub to compare with.")
            base, end, title = start, ["HEAD"], f"Commits on this branch since origin/{default}"
        found = self._changed_between([base, *end])
        new = [] if end else split_paths(self.git("ls-files", "-z", "--others", "--exclude-standard"))

        def chosen(paths: list[str]) -> list[str]:
            within = wanted.casefold()  # on a Mac, SRC and src are the same folder
            return [p for p in paths if wanted == "." or p.casefold() == within or p.casefold().startswith(f"{within}/")]

        found, new = chosen(found), chosen(new)
        tracked, untracked = [p for p in found if may_show(p)], [p for p in new if may_show(p)]
        hidden = len(found) + len(new) - len(tracked) - len(untracked)
        names = tracked + untracked
        lines = [f"{one_line(title)}: {len(names) or 'no'} changed files" + (f" in {wanted}" if wanted != "." else "")]
        lines += [f"  {one_line(name)}" for name in names[:MAX_SHOWN_FILES]]
        if len(names) > MAX_SHOWN_FILES:
            lines.append(f"  [and {len(names) - MAX_SHOWN_FILES} more]")
        if hidden:
            lines.append(f"  [{hidden} more may hold secrets, so they are not shown]")
        text, cut = "", len(names) > MAX_PATHS
        if tracked:
            text, too_long = self._show_diff([base, *end], tracked[:MAX_PATHS], [p for p in found if not may_show(p)])
            cut = cut or too_long
        for name in untracked[:MAX_PATHS]:
            if len(text) > MAX_DIFF_CHARS:
                break
            try:
                text += make_diff(name, None, self.folder.read_text(name))
            except WorkspaceError:
                text += f"New file {one_line(name)}: not shown, because it is not a readable text file.\n"
        if cut or len(text) > MAX_DIFF_CHARS:
            text = text[:MAX_DIFF_CHARS] + "\n[Cut off here. Use path to see one file or folder.]"
        return "\n".join(lines) + (f"\n\n{text}" if text else ""), f"{len(names)} changed files"

    def _compare(self, args: list[str], limit: int | None = None) -> tuple[str, bool]:
        """git diff on a copy of the index, because it updates the index it uses."""
        with tempfile.TemporaryDirectory(prefix="cortex-git-") as folder:
            index = Path(folder) / "index"
            if (self.dir / "index").exists():
                shutil.copy2(self.dir / "index", index)  # with its time, by which git sees which files it must look into
            _, text, cut = self.run(["diff", *DIFF, *args], limit=limit, extra={"GIT_LITERAL_PATHSPECS": "0", "GIT_INDEX_FILE": str(index)})
        return text, cut

    def _changed_between(self, between: list[str]) -> list[str]:
        text, cut = self._compare(["--name-only", "-z", *between, "--"])
        if cut:
            raise GitError("This repository has too many files or changes for this.")
        return split_paths(text)

    def _show_diff(self, between: list[str], paths: list[str], hidden: list[str]) -> tuple[str, bool]:
        """(the diff of these files, whether it was cut off)"""
        # To git, a name also means everything below it: where a file replaced a folder, the folder's secrets have to be left out by name.
        below = [h for h in hidden if any(h.startswith(f"{p}/") for p in paths)]
        chosen = [*(f":(top,literal){p}" for p in paths), *(f":(top,exclude,literal){h}" for h in below)]
        return self._compare([*between, "--", *chosen], limit=MAX_DIFF_CHARS * 4)
