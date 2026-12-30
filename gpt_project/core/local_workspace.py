"""The one folder a project's local agent may use: listing, reading, searching, and applying approved changes.

Every path is resolved first (.., symlinks) and must then lie inside the folder and not name a sensitive file. Nothing here
writes to disk except write() and restore(), which run only when the user approves or undoes a change.
"""
from __future__ import annotations

import difflib
import errno
import fnmatch
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

try:
    import fcntl
except ImportError:  # Windows, where Path.resolve() already gives the real spelling
    fcntl = None

SKIPPED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}
MAX_FILE_BYTES = 1_000_000
MAX_READ_LINES = 1000
MAX_READ_CHARS = 16_000  # per call, unless the reader has room for more (Workspace.read_chars)
MAX_LINE_CHARS = 1_000
MAX_LISTED = 400
MAX_LISTED_PER_FOLDER = 50  # files, in a tree: one folder full of data must not push the others out
MAX_DEPTH = 10
MAX_MATCHES = 50
MAX_SNIPPET_CHARS = 200
MAX_SCANNED = 20_000  # directory entries per call
SEARCH_SECONDS = 8.0
MAX_CHANGE_CHARS = 100_000
MAX_COPY_FILES = 10_000
MAX_COPY_BYTES = 200_000_000

_SENSITIVE_DIRS = {".git", ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", ".gcloud"}
_SENSITIVE_FILES = (
    ".env", ".env[._~-]*", ".envrc", "*.env",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    "*.pem", "*.pem.*", "*.key", "*.key.*", "*.p12", "*.pfx", "*.ppk", "*.jks", "*.keystore", "*.kdbx",
    "credentials", "credentials.*", ".credentials*", "*credentials*.json", ".git-credentials",
    "client_secret*.json", "service[-_]account*.json", "secrets.json", "secrets.y*ml", "secrets.toml", "secrets.ini",
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd", "auth.json", ".*_history",
)  # fmt: skip
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ONLINE_ONLY = 0x40000000  # macOS SF_DATALESS: a OneDrive or iCloud file that would have to be downloaded


class WorkspaceError(Exception):
    """A refused or failed file operation. The message is written for the model and the user."""


@dataclass(frozen=True)
class Change:
    kind: str  # "edit" or "new"
    path: str  # relative to the folder, with forward slashes
    old_text: str
    new_text: str
    reason: str
    diff: str


@dataclass(frozen=True)
class Snapshot:
    """A change worked out against the file as it is now."""

    path: str
    before: str | None  # None: the file doesn't exist yet
    after: str
    folders: list[str]  # that have to be made for it, innermost first


def text_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fold(name: str) -> str:
    """macOS and Windows treat .ENV as .env, and macOS also some look-alike letters."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def is_sensitive(parts) -> bool:
    """Whether any part of a path names a file or folder that commonly holds secrets."""
    names = [_fold(part).rstrip(" .") for part in parts]
    return any(name in _SENSITIVE_DIRS or any(fnmatch.fnmatchcase(name, p) for p in _SENSITIVE_FILES) for name in names)


def _true_path(path: Path) -> Path:
    """The path as the disk spells it. macOS opens /users/me as /Users/me, and resolve() keeps what was typed."""
    path = path.resolve(strict=True)
    if not hasattr(fcntl, "F_GETPATH"):
        return path
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # not to hang on a named pipe
    try:
        return Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]))
    finally:
        os.close(fd)


def _refuse_root(root: Path) -> str | None:
    home = _true_path(Path.home())
    # Compared by identity too, in case the same folder has yet another name.
    if root.parent == home.parent or any(root == p or os.path.samefile(root, p) for p in (home, *home.parents)):
        return "That folder is too broad. Choose the folder of one project."
    if root.is_relative_to(home):
        inside = [_fold(part) for part in root.relative_to(home).parts]
        synced = inside[0] == "library" and len(inside) > 3 and inside[1] in ("cloudstorage", "mobile documents")
        if inside[0].startswith(".") or (inside[0] == "library" and not synced):
            return "That folder holds settings and private data of your account. Choose a project folder."
    else:
        parts = [_fold(part) for part in root.parts[1:]]
        if parts[:1] == ["private"]:
            parts = parts[1:]
        system = {"etc", "system", "library", "applications", "usr", "bin", "sbin", "dev", "proc", "sys", "boot", "root", "windows"}
        if len(parts) < 2 or parts[0] in system:
            return "That is a system folder. Choose a project folder."
    if is_sensitive(root.parts[1:]):
        return "That folder may hold secrets. Choose a project folder."
    return None


def resolve_root(text: str) -> Path:
    """The real folder behind what the user typed, or a WorkspaceError that says what is wrong with it."""
    text = (text or "").strip()
    if not text or _CONTROL.search(text):
        raise WorkspaceError("Enter the path of a folder, for example ~/code/my-project.")
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise WorkspaceError("Enter the full path of the folder, starting with / or ~.")
        root = _true_path(path)
        if not root.is_dir():
            raise WorkspaceError("That is a file. Enter the path of a folder.")
        with os.scandir(root):
            pass
        problem = _refuse_root(root)
    except PermissionError as exc:
        raise WorkspaceError("Cortex Engine is not allowed to open that folder.") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceError("That folder doesn't exist.") from exc
    if problem:
        raise WorkspaceError(problem)
    return root


def _lines(text: str) -> list[str]:
    """Lines with their endings. Not str.splitlines, which also splits at form feeds and other characters that git doesn't."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def make_diff(path: str, before: str | None, after: str) -> str:
    """A unified diff that git and patch accept. before=None means a new file."""
    name = path + ("\t" if " " in path else "")
    old_name = "/dev/null" if before is None else f"a/{name}"
    rows = difflib.unified_diff(_lines(before or ""), _lines(after), old_name, f"b/{name}", lineterm="\n")
    return "".join(row if row.endswith("\n") else row + "\n\\ No newline at end of file\n" for row in rows)


def _find_once(text: str, part: str) -> int:
    """Where part is, -1 if it is missing, -2 if it is there more than once."""
    at = text.find(part)
    return -2 if at >= 0 and text.find(part, at + 1) >= 0 else at


class Workspace:
    def __init__(self, root: str):
        self.root = resolve_root(root)
        if str(self.root) != str(root):
            raise WorkspaceError("The folder has moved or was replaced by a link. Attach it again.")
        self.read_chars = MAX_READ_CHARS

    # -- paths ---------------------------------------------------------------------------------
    def _locate(self, path: str) -> tuple[Path, str]:
        """The real path, and the same relative to the folder. It may not exist."""
        if not isinstance(path, str) or not path.strip() or _CONTROL.search(path):
            raise WorkspaceError("path must be a file or folder path relative to the project folder, such as src/app.py.")
        path = path.strip()
        if os.name != "nt" and "\\" in path:
            raise WorkspaceError("Use forward slashes in paths.")
        if os.name == "nt" and ":" in path:
            raise WorkspaceError("Use a path relative to the project folder.")
        requested = self.root / path
        try:
            resolved = requested.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkspaceError(f"'{path}' is not a usable path.") from exc
        try:
            resolved.lstat()
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:  # resolve() lets it through, and every later use of the path would fail
                raise WorkspaceError("That path is too long.") from exc
        if not resolved.is_relative_to(self.root):
            raise WorkspaceError(f"'{path}' is outside the project folder. Only paths inside it can be used.")
        # As written, too: a link called .env is refused wherever it points.
        written = requested.parts[len(self.root.parts) :] if requested.is_relative_to(self.root) else PurePosixPath(path).parts
        if is_sensitive(written) or is_sensitive(resolved.relative_to(self.root).parts):
            raise WorkspaceError(f"'{path}' is blocked because it may hold secrets. Don't try to open it another way.")
        return resolved, resolved.relative_to(self.root).as_posix()

    def _read(self, path: Path, shown: str) -> str:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            with open(os.open(path, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if stat.S_ISDIR(info.st_mode):
                    raise WorkspaceError(f"'{shown}' is a folder. Use list_files.")
                if not stat.S_ISREG(info.st_mode):
                    raise WorkspaceError(f"'{shown}' is not a regular file.")
                if info.st_size > MAX_FILE_BYTES:
                    raise WorkspaceError(f"'{shown}' is too large ({info.st_size:,} bytes; the limit is {MAX_FILE_BYTES:,}).")
                data = file.read(MAX_FILE_BYTES + 1)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise WorkspaceError(f"'{shown}' doesn't exist. Use list_files or search_files to find the right path.") from exc
        except IsADirectoryError as exc:
            raise WorkspaceError(f"'{shown}' is a folder. Use list_files.") from exc
        except OSError as exc:
            raise WorkspaceError(f"'{shown}' can't be read.") from exc
        try:
            if b"\x00" in data:
                raise ValueError
            return data.decode("utf-8")
        except ValueError as exc:
            raise WorkspaceError(f"'{shown}' is not a UTF-8 text file.") from exc

    def _walk(self, start: Path, limit: int | None = MAX_SCANNED, depth: int | None = None, cut: list | None = None):
        """(entry, is_dir) of everything below start that may be shown, folders nearest to it first. Links are not followed.

        depth: how many levels of folders to open, start included. cut: gets an entry if the limit ended the walk early.
        """
        waiting, scanned = deque([(start, 1)]), 0
        while waiting:
            folder, level = waiting.popleft()
            try:
                with os.scandir(folder) as found:
                    entries = sorted(found, key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                scanned += 1
                if limit is not None and scanned > limit:
                    if cut is not None:
                        cut.append(True)
                    return
                if entry.is_symlink() or is_sensitive([entry.name]):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIPPED_DIRS:
                        continue
                    if depth is None or level < depth:
                        waiting.append((Path(entry.path), level + 1))
                    yield entry, True
                elif entry.is_file(follow_symlinks=False):
                    yield entry, False

    def export(self, target: Path) -> int:
        """Copy everything that may be shown into the empty folder target, for the sandbox. Returns how many files had to be left out."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        too_large = WorkspaceError(
            f"This folder is too large to copy into the sandbox (the limits are {MAX_COPY_FILES:,} files and {MAX_COPY_BYTES // 1_000_000} MB)."
        )
        files = folders = size = left_out = 0
        for entry, is_dir in self._walk(self.root, limit=None):
            folders, files = folders + is_dir, files + (not is_dir)
            if max(folders, files) > MAX_COPY_FILES:
                raise too_large
            to = target / Path(entry.path).relative_to(self.root)
            if is_dir:
                to.mkdir()
                continue
            try:
                with open(os.open(entry.path, flags), "rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_flags", 0) & _ONLINE_ONLY:
                        left_out += 1
                        continue
                    size += info.st_size
                    if size > MAX_COPY_BYTES:
                        raise too_large
                    with open(to, "xb") as copy:
                        shutil.copyfileobj(source, copy)
                    to.chmod(0o755 if info.st_mode & 0o100 else 0o644)
            except OSError:
                left_out += 1
        return left_out

    # -- reading -------------------------------------------------------------------------------
    def has_file(self, path: str) -> bool:
        try:
            return self._locate(path)[0].is_file()
        except (WorkspaceError, OSError):
            return False

    def endings(self) -> set[str]:
        """The kinds of files in the folder, such as .py, in lower case."""
        return {os.path.splitext(entry.name)[1].lower() for entry, is_dir in self._walk(self.root) if not is_dir}

    def files(self) -> list[str]:
        """Every file that may be shown, relative to the folder."""
        return [Path(entry.path).relative_to(self.root).as_posix() for entry, is_dir in self._walk(self.root) if not is_dir]

    def locate(self, path: str) -> str:
        """The path as it really is, relative to the folder. A WorkspaceError if it may not be used. The file may not exist."""
        return self._locate(path)[1]

    def read_text(self, path: str) -> str:
        return self._read(*self._locate(path))

    def list_files(self, path: str = ".", recursive: bool = True, max_depth: int = 3) -> tuple[str, str]:
        """(text for the model, short summary for the user), as for every tool."""
        if max_depth < 1:
            raise WorkspaceError("max_depth must be 1 or more.")
        depth = min(max_depth, MAX_DEPTH) if recursive else 1
        start, shown = self._locate("." if path == "" else path)  # models often send "" for the whole folder
        if not start.exists():
            raise WorkspaceError(f"'{shown}' doesn't exist. Use list_files with path '.' to see what is there.")
        if not start.is_dir():
            raise WorkspaceError(f"'{shown}' is a file. Use read_file.")
        inside: dict[str, list[tuple[str, bool]]] = {}  # what to show, by folder
        files: dict[str, int] = {}
        listed, more = 0, False
        cut: list[bool] = []
        for entry, is_dir in self._walk(start, MAX_SCANNED, depth, cut):
            parent = os.path.dirname(entry.path)
            if not is_dir:
                files[parent] = files.get(parent, 0) + 1
                if depth > 1 and files[parent] > MAX_LISTED_PER_FOLDER:
                    continue
            if listed == MAX_LISTED:
                more = True
                break
            listed += 1
            inside.setdefault(parent, []).append((entry.name, is_dir))

        rows: list[str] = []
        closed = False

        def show(folder: str, level: int) -> None:
            nonlocal closed
            for name, is_dir in inside.get(folder, []):
                # When the listing was cut, a folder without contents here may not have been reached.
                unopened = is_dir and (level == depth or (bool(more or cut) and os.path.join(folder, name) not in inside))
                closed = closed or unopened
                rows.append("  " * (level - 1) + name + ("/" if is_dir else "") + (" ..." if unopened else ""))
                if is_dir:
                    show(os.path.join(folder, name), level + 1)
            hidden = files.get(folder, 0) - MAX_LISTED_PER_FOLDER if depth > 1 else 0
            if hidden > 0:
                rows.append("  " * (level - 1) + f"[and {hidden} more files. Use recursive=false on this folder to see them.]")

        show(str(start), 1)
        partial = more or cut or any(count > MAX_LISTED_PER_FOLDER for count in files.values() if depth > 1)
        text = "\n".join(rows) or "(no files to show)"
        if shown != "." and rows:
            text = f"Inside {shown}/:\n{text}"
        if closed:
            text += "\n[Folders marked ... were not opened. List one of them to look inside.]"
        if more:
            text += f"\n[Only the first {MAX_LISTED} are shown. List a subfolder to see more of it.]"
        elif cut:
            text += "\n[This folder is very large, so some of it is missing here. List a subfolder to see more of it.]"
        return text, f"{listed}{'+' if partial else ''} items"

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> tuple[str, str]:
        resolved, shown = self._locate(path)
        end_line = start_line + MAX_READ_LINES - 1 if end_line is None else end_line
        if start_line < 1 or end_line < start_line:
            raise WorkspaceError("start_line must be 1 or more, and end_line must not be before it.")
        lines = [line.rstrip("\r\n") for line in _lines(self._read(resolved, shown))]
        if not lines:
            return f"{shown} is empty.", "empty file"
        if start_line > len(lines):
            raise WorkspaceError(f"'{shown}' has only {len(lines)} lines.")
        rows, used, last = [], 0, start_line - 1
        for number in range(start_line, min(end_line, len(lines), start_line + MAX_READ_LINES - 1) + 1):
            line = lines[number - 1]
            row = f"{number}\t{line[:MAX_LINE_CHARS]}" + (" [line cut]" if len(line) > MAX_LINE_CHARS else "")
            used += len(row) + 1
            if used > self.read_chars:
                break
            rows.append(row)
            last = number
        text = f"{shown}, lines {start_line}-{last} of {len(lines)}:\n" + "\n".join(rows)
        if last < len(lines):
            text += f"\n[There is more. Continue with start_line={last + 1}.]"
        return text, f"lines {start_line}–{last} of {len(lines)}"

    def search_files(self, query: str, path: str = ".") -> tuple[str, str]:
        if not query.strip() or "\n" in query:
            raise WorkspaceError("query must be one line of text to look for.")
        start, shown = self._locate("." if path == "" else path)
        if not start.exists():
            raise WorkspaceError(f"'{shown}' doesn't exist. Use list_files to find the right path.")
        files = [start] if start.is_file() else (Path(entry.path) for entry, is_dir in self._walk(start) if not is_dir)
        wanted, rows, skipped, stopped = query.lower(), [], 0, ""
        deadline = time.monotonic() + SEARCH_SECONDS
        for file in files:
            if time.monotonic() > deadline:
                stopped = "[The search took too long and stopped early. Search a subfolder.]"
                break
            name = file.relative_to(self.root).as_posix()
            if wanted in file.name.lower():
                rows.append(f"{name} (the file's name)")
            try:
                info = file.lstat()
                if info.st_size > MAX_FILE_BYTES or getattr(info, "st_flags", 0) & _ONLINE_ONLY:
                    skipped += 1
                    continue
                text = self._read(file, file.name)
            except (OSError, WorkspaceError):
                continue  # binary or unreadable
            if wanted not in text.lower():
                continue
            for number, line in enumerate(_lines(text), 1):
                at = line.lower().find(wanted)
                if at < 0:
                    continue
                begin = max(0, at - MAX_SNIPPET_CHARS // 3)
                rows.append(f"{name}:{number}: {line[begin : begin + MAX_SNIPPET_CHARS].strip()}")
                if len(rows) >= MAX_MATCHES:
                    break
            if len(rows) >= MAX_MATCHES:
                stopped = f"[Only the first {MAX_MATCHES} matches are shown. Use a longer query or a subfolder.]"
                break
        text = "\n".join(rows) or f"No line or file name contains '{query}'. The search looks for exactly this text, ignoring case."
        if skipped:
            text += f"\n[{skipped} file(s) were not searched: too large, or not downloaded to this computer.]"
        return text + (f"\n{stopped}" if stopped else ""), f"{len(rows)}{'+' if stopped else ''} matches"

    # -- changes: proposing never writes -------------------------------------------------------
    def propose_edit(self, path: str, old_text: str, new_text: str, reason: str) -> Change:
        resolved, shown = self._locate(path)
        content = self._read(resolved, shown)
        if not old_text:
            raise WorkspaceError("old_text is empty. Copy the exact text to replace from read_file.")
        if max(len(old_text), len(new_text)) > MAX_CHANGE_CHARS:
            raise WorkspaceError("The change is too large. Propose smaller edits.")
        if content.count("\r\n") == content.count("\n") > 0:  # a Windows file: the model only sees plain line ends
            old_text, new_text = (re.sub(r"\r?\n", "\r\n", text) for text in (old_text, new_text))
        if old_text == new_text:
            raise WorkspaceError("old_text and new_text are the same, so nothing would change.")
        at = _find_once(content, old_text)
        if at == -2:
            raise WorkspaceError(f"old_text appears more than once in '{shown}'. Include more of the lines around it.")
        if at < 0:
            raise WorkspaceError(
                f"old_text was not found in '{shown}'. Copy it exactly from read_file, with its indentation and without the line "
                "numbers. Changes proposed earlier are not in the file until the user approves them."
            )
        after = content[:at] + new_text + content[at + len(old_text) :]
        return Change("edit", shown, old_text, new_text, reason, make_diff(shown, content, after))

    def propose_new_file(self, path: str, content: str, reason: str) -> Change:
        resolved, shown = self._locate(path)
        self._check_new(resolved, shown)
        if len(content) > MAX_CHANGE_CHARS:
            raise WorkspaceError("The file is too large. Propose a smaller one.")
        return Change("new", shown, "", content, reason, make_diff(shown, None, content))

    def _check_new(self, path: Path, shown: str) -> None:
        if os.path.lexists(path):
            raise WorkspaceError(f"'{shown}' already exists. Use propose_file_edit to change it.")
        parent = next(p for p in path.parents if os.path.lexists(p))
        if not parent.is_dir():
            raise WorkspaceError(f"'{shown}' can't be created: '{parent.name}' is a file.")

    def position(self, change: Change) -> tuple[int, int]:
        """The part of the file an edit replaces."""
        resolved, shown = self._locate(change.path)
        at = _find_once(self._read(resolved, shown), change.old_text)
        return at, at + len(change.old_text)

    def prepare(self, change: Change) -> Snapshot:
        """What applying the change would do to the file as it is now. Checks everything again and writes nothing."""
        resolved, shown = self._locate(change.path)
        if shown != change.path:
            raise WorkspaceError(f"'{change.path}' now leads to another file, so nothing was written.")
        if change.kind == "new":
            try:
                self._check_new(resolved, shown)
            except OSError as exc:
                raise WorkspaceError(f"'{shown}' could not be checked, so nothing was written.") from exc
            folders = [p.relative_to(self.root).as_posix() for p in resolved.parents if not os.path.lexists(p)]
            return Snapshot(shown, None, change.new_text, folders)
        content = self._read(resolved, shown)
        at = _find_once(content, change.old_text)
        if at < 0:
            raise WorkspaceError(f"'{shown}' has changed since this was proposed, so nothing was written. Ask for a new proposal.")
        after = content[:at] + change.new_text + content[at + len(change.old_text) :]
        if len(after.encode("utf-8")) > MAX_FILE_BYTES:  # it could not be read again, so not undone either
            raise WorkspaceError(f"'{shown}' would become too large (the limit is {MAX_FILE_BYTES:,} bytes), so nothing was written.")
        return Snapshot(shown, content, after, [])

    def write(self, snapshot: Snapshot) -> None:
        """Apply a prepared change, if the file is still as it was then."""
        with self._writing(snapshot.path) as path:
            if snapshot.before is None:
                self._create(path, snapshot.path, snapshot.after)
            else:
                if self._read(path, snapshot.path) != snapshot.before:
                    raise WorkspaceError(f"'{snapshot.path}' was changed at this moment, so nothing was written. Try again.")
                self._replace(path, snapshot.after)

    def apply(self, change: Change) -> None:
        self.write(self.prepare(change))

    def fingerprint(self, path: str) -> str | None:
        """Identifies the file's exact content. None if there is no such file."""
        resolved, shown = self._locate(path)
        return text_fingerprint(self._read(resolved, shown)) if os.path.lexists(resolved) else None

    def restore(self, path: str, before: str | None, after: str, folders: list[str]) -> None:
        """Put a file back as it was before a change. after: the fingerprint of what that change wrote."""
        with self._writing(path) as resolved:
            now = self.fingerprint(path)
            if now == (None if before is None else text_fingerprint(before)):
                return  # it is back already, for example after a crash halfway
            if now != after:
                raise WorkspaceError(f"'{path}' has changed since this was applied, so it was not undone. Nothing was written.")
            if before is not None:
                self._replace(resolved, before)
                return
            resolved.unlink()
            for folder in folders:  # made for this file, innermost first
                try:
                    self._locate(folder)[0].rmdir()
                except (OSError, WorkspaceError):
                    break  # something else is in it by now

    @contextmanager
    def _writing(self, shown: str):
        resolved, now = self._locate(shown)
        if now != shown:
            raise WorkspaceError(f"'{shown}' now leads to another file, so nothing was written.")
        try:
            yield resolved
        except OSError as exc:
            raise WorkspaceError(f"'{shown}' could not be written, so nothing was changed.") from exc

    def _create(self, path: Path, shown: str, content: str) -> None:
        self._check_new(path, shown)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.resolve() != path.parent:
            raise WorkspaceError(f"'{shown}' now leads to another folder, so nothing was written.")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        try:
            with open(fd, "wb") as file:
                file.write(content.encode("utf-8"))
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _replace(path: Path, content: str) -> None:
        # Written next to the file and then swapped in, so a crash can't leave half a file.
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".cortex-")
        try:
            with open(fd, "wb") as file:
                file.write(content.encode("utf-8"))
            shutil.copymode(path, temporary)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
