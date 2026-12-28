"""Commands the local agent asks for. They run in the sandbox on a copy of the folder, once the user has approved that exact command."""
from __future__ import annotations

import json
import re
import shlex
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .dependencies import read_dependencies
from .local_workspace import Change, Workspace, WorkspaceError
from .sandbox import MAX_SECONDS, Sandbox

DEFAULT_SECONDS = 60
MAX_ARGUMENTS = 50
MAX_COMMAND_CHARS = 4000
_SHELL_SIGNS = {"&&", "||", "|", ";", "&", ">", ">>", "<", "2>&1"}


@dataclass
class Command:
    argv: list[str]
    reason: str
    seconds: int
    with_changes: bool
    result: dict | None = None  # None: it waits for the user


def read_argv(value: object) -> list[str]:
    """A command as separate arguments. Models sometimes send one line of text instead."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.lstrip().startswith("[") else shlex.split(value)
        except ValueError as exc:
            raise WorkspaceError('argv must be a list of texts, for example ["pytest", "-q"].') from exc
    if not isinstance(value, list) or not value or not all(isinstance(part, str) for part in value) or not value[0].strip():
        raise WorkspaceError('argv must be a list of texts, for example ["pytest", "-q"].')
    if len(value) > MAX_ARGUMENTS or sum(map(len, value)) > MAX_COMMAND_CHARS:
        raise WorkspaceError("The command is too long.")
    if any(re.search(r"[\x00-\x08\x0b-\x1f\x7f]", part) for part in value):
        raise WorkspaceError("The command contains control characters.")
    if _SHELL_SIGNS & set(value) or value[0] == "cd":
        raise WorkspaceError("Shell syntax and cd don't work here. Run one program with its arguments, from the project folder.")
    return value


def show(argv: list[str]) -> str:
    return shlex.join(argv)


@dataclass
class CommandRunner:
    """Runs commands for one project. allowed: the exact commands the user always allows there."""

    folder: Workspace
    volume: str
    fingerprint: str  # of the packages in the volume
    allowed: list[list[str]] = field(default_factory=list)
    pending: list[Change] = field(default_factory=list)  # proposed earlier in this chat and still waiting

    def run(self, command: Command, proposed: list[Change] | None = None) -> dict:
        """Raises WorkspaceError or SandboxError if the command did not run. A command that fails is a result."""
        notes = []
        with tempfile.TemporaryDirectory(prefix="cortex-run-") as folder:
            copy = Path(folder).resolve()
            left_out = self.folder.export(copy)
            if left_out:
                notes.append(f"{left_out} files could not be read and are missing in the sandbox.")
            if command.with_changes:
                notes += _apply(copy, [*self.pending, *(proposed or [])])
            if read_dependencies(self.folder).fingerprint != self.fingerprint:
                notes.append("The project's package files have changed since the sandbox was set up. Update it if a package is missing.")
            done = Sandbox().run(copy, command.argv, command.seconds, self.volume)
        if done.timed_out:
            notes.append(f"It was stopped after {command.seconds} seconds.")
        elif done.exit_code == 137:
            notes.append("It was killed, probably because it used too much memory.")
        if done.cut:
            notes.append("Only the end of the output is shown.")
        return {"exit_code": done.exit_code, "timed_out": done.timed_out, "seconds": done.seconds, "output": done.output, "notes": notes}


def _apply(copy: Path, changes: list[Change]) -> list[str]:
    """Put the waiting changes into the copy. The newest first: where two of them clash, that one counts."""
    workspace, applied, failed = Workspace(str(copy)), 0, []
    for change in reversed(changes):
        try:
            workspace.apply(change)
            applied += 1
        except WorkspaceError:
            failed.append(change.path)
    notes = [f"It ran with {applied} waiting change{'s' if applied != 1 else ''} applied to the copy."] if applied else []
    if failed:
        notes.append(f"These waiting changes no longer fit and were not included: {', '.join(sorted(set(failed)))}.")
    return notes


def summarize(result: dict) -> str:
    outcome = "timed out" if result["timed_out"] else f"exit code {result['exit_code']}"
    return f"{outcome}, {result['seconds']} s"


def report(argv: list[str], result: dict, limit: int) -> str:
    """What the model is told about a command that ran. The end of the output matters most."""
    output = result["output"].strip() or "(no output)"
    if len(output) > limit:
        output = "[Only the end is shown.]\n" + output[-limit:]
    return "\n".join([f"{show(argv)}: {summarize(result)}", *result["notes"], "Output:", output])


def limit_seconds(seconds: int | None) -> int:
    return max(1, min(seconds or DEFAULT_SECONDS, MAX_SECONDS))
