"""What changes the user's files, repository or GitHub. A click on a card comes through here, and so does an automatic step with Full
Autonomy, so neither can do anything that the other can't.

Full Autonomy only leaves out the question. The folder, the blocked files, the protected branches, the search for secrets and the checks
of the repository and account are in the functions that do the work (local_workspace.py, local_git.py, local_github.py).
"""
from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from .local_git import find_repo
from .local_github import GitAction, GitHub
from .local_merge import Merger
from .local_workspace import Change, Workspace, WorkspaceError, text_fingerprint
from .stop_signal import StopSignal

if TYPE_CHECKING:
    from .local_store import LocalStore

changing_files = threading.Lock()  # one at a time, so that what is kept for Undo is always the original
using_git = threading.Lock()
GIT_BUSY = "Another git action is still running. Wait until it is done."


def as_change(row: dict) -> Change:
    return Change(**{key: row[key] for key in Change.__dataclass_fields__})


# -- files --------------------------------------------------------------------------------------------------
def decide_change(store: LocalStore, change: dict, decision: str) -> None:
    """approve, reject or undo. Hold changing_files."""
    interrupted = store.get_undo(change["id"]) if decision != "undo" else None
    if interrupted and _settle_interrupted(store, change, interrupted, decision):
        return
    if decision == "reject":
        store.decide(change["id"], "rejected")
    elif store.get_folder(change["workspace_id"]) != change["root"]:
        raise WorkspaceError("This change was proposed for another folder than the one attached now, so nothing was written.")
    elif decision == "undo":
        _undo(store, change)
    else:
        _apply(store, change)


def _settle_interrupted(store: LocalStore, change: dict, undo: dict, decision: str) -> bool:
    """The app stopped while applying this change: an undo record is there, but the change is still pending. False: nothing was written."""
    now = Workspace(change["root"]).fingerprint(change["path"])  # if it can't be read now, the change stays open for a later try
    if now == undo["after"]:
        if decision == "reject":
            raise WorkspaceError("Cortex stopped right after writing this change, so it is already in the file. Approve it, then use Undo.")
        return store.decide(change["id"], "applied")
    if now == (None if undo["before"] is None else text_fingerprint(undo["before"])):
        store.drop_undo(change["id"])
        return False
    # Edited since, so nobody can tell whether the change got in. Writing now could apply it twice.
    return store.decide(change["id"], "unclear")


def _apply(store: LocalStore, change: dict) -> None:
    folder = Workspace(change["root"])
    snapshot = folder.prepare(as_change(change))
    store.save_undo(change["id"], snapshot)
    try:
        store.decide(change["id"], "applied", lambda: folder.write(snapshot))
    except WorkspaceError:  # nothing was written
        store.drop_undo(change["id"])
        raise


def _undo(store: LocalStore, change: dict) -> None:
    undo = store.get_undo(change["id"])
    if not undo:
        raise WorkspaceError("This change was applied before Undo existed, so its original was not kept.")
    if store.later_change(change):
        raise WorkspaceError("A later change to this file is still applied. Undo that one first.")
    store.decide(change["id"], "undone", lambda: Workspace(change["root"]).restore(change["path"], **undo), was="applied")


# -- git and GitHub -----------------------------------------------------------------------------------------
def perform_git_action(store: LocalStore, action: dict, stop: StopSignal | None = None) -> None:
    """Does exactly what the action says, after checking everything again. Hold using_git."""
    workspace_id, root = action["workspace_id"], action["root"]
    connection = store.get_github(workspace_id, root)
    if store.get_folder(workspace_id) != root or not connection:
        raise WorkspaceError("GitHub is not connected any more for the folder this was meant for, so nothing was done.")
    repo = find_repo(Workspace(root))
    if not repo:
        raise WorkspaceError("The folder is not a git repository any more.")
    repo.stop = stop
    github = GitHub(repo, connection)
    if action["kind"] == "merge":
        result = Merger(github, store, workspace_id).merge(action["details"])
    else:
        result = github.perform(action["kind"], action["details"], lambda changed: store.save_git_details(action["id"], changed))
    store.settle_git_action(action["id"], "done", result)


# -- Full Autonomy ------------------------------------------------------------------------------------------
class Autopilot:
    """Does the agent's steps of one turn at once, instead of putting them on cards.

    Whatever it does is saved before it is done, under a run of its own, because the answer it belongs to does not exist yet. When the
    answer is saved it takes over what the run did. If the app or the page is closed first, interrupted_runs() finds it again.
    """

    _live: set[int] = set()  # the runs of turns that are being answered now
    _runs = threading.Lock()

    def __init__(self, store: LocalStore, folder: Workspace, workspace_id: str, conversation_id: str, question: str, stop: StopSignal):
        self.store, self.root, self.workspace_id, self.conversation_id, self.question, self.stop = store, str(folder.root), workspace_id, conversation_id, question, stop
        self.run: int | None = None  # None until it has done something
        self.steps: list[dict] = []
        self.written: list[Change] = []

    def on(self) -> bool:
        """Asked before every step, so that switching it off counts at once."""
        return self.store.get_autonomy(self.workspace_id, self.root) and self.store.get_folder(self.workspace_id) == self.root

    def _begin(self) -> int:
        self.stop.check()
        if self.run is None:
            with self._runs:  # nobody may find the run before it counts as live
                self.run = self.store.begin_run(self.workspace_id, self.conversation_id, self.root, self.question)
                self._live.add(self.run)
            self.log(self.steps)
        return -self.run  # where its work is kept until the answer has an id

    def log(self, steps: list[dict]) -> None:
        self.steps = list(steps)
        if self.run is not None:
            self.store.save_run_steps(self.run, self.steps)

    def change(self, change: Change) -> None:
        """Write it. Raises WorkspaceError if nothing was written."""
        inserts = change.kind == "edit" and change.old_text in change.new_text  # only then it still fits after it was made
        if inserts and any((c.path, c.old_text, c.new_text) == (change.path, change.old_text, change.new_text) for c in self.written):
            # When the text is gone again, for example after Undo, this is meant.
            if change.new_text in Workspace(self.root).read_text(change.path):
                raise WorkspaceError("You already made exactly this change, and it is in the file. Don't make it again.")
        place = self._begin()
        with changing_files:
            change_id = self.store.add_change(self.workspace_id, self.conversation_id, place, self.root, change)
            try:
                decide_change(self.store, self.store.get_change(self.workspace_id, change_id), "approve")
            except WorkspaceError:
                self.store.drop_change(change_id)
                raise
        self.written.append(change)

    def git(self, action: GitAction) -> dict:
        """Do it and return the result. Raises WorkspaceError if it was not done, or not completely."""
        place = self._begin()
        if not using_git.acquire(blocking=False):
            raise WorkspaceError(GIT_BUSY)
        try:
            action_id = self.store.add_git_action(self.workspace_id, self.conversation_id, place, self.root, action)
            for last in (False, True):
                row = self.store.get_git_action(self.workspace_id, action_id)
                try:
                    perform_git_action(self.store, row, self.stop)
                    break
                except WorkspaceError as exc:
                    if not row["details"].get("commit"):
                        self.store.drop_git_action(action_id)
                        raise
                    if last:  # the commit exists, so its card stays, with "Retry push"
                        raise WorkspaceError(f"{exc} The user can try the push again on its card.") from exc
            return self.store.get_git_action(self.workspace_id, action_id)["result"]
        finally:
            using_git.release()

    def close(self) -> None:
        """The turn is over, and its answer is saved or never will be."""
        with self._runs:  # not while interrupted_runs() compares its list with this one
            self._live.discard(self.run)

    @classmethod
    def interrupted_runs(cls, store: LocalStore, conversation_id: str) -> list[dict]:
        with cls._runs:
            return [run for run in store.list_runs(conversation_id) if run["id"] not in cls._live]
