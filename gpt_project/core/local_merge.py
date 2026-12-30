"""The last part of a pull request: the independent review, the merge, and going back to a clean main branch.

A merge needs, for exactly the commit that is merged: a clean review that this app made and saved itself, and passed checks on GitHub, or
passed tests in the sandbox if the repository has no checks. All of it is looked up here, twice: when the merge is proposed and again just
before it is done. The model can't claim it, choose the commit or the test command, or add options. Protection rules on GitHub are never
bypassed, and no commit that is not merged is ever deleted.
"""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import fake_tests, local_git, local_review
from .dependencies import C_FILES, JUNIT_JAR
from .local_commands import CUT, Command, CommandRunner, show, summarize
from .local_git import GitError, one_line, split_paths
from .local_github import MAX_CHECKS, GitAction, GitHub, gh, gh_json
from .local_workspace import Workspace, WorkspaceError
from .sandbox import MAX_SECONDS
from .stop_signal import StopSignal

if TYPE_CHECKING:
    from .local_store import LocalStore

MAX_REVIEWS = 6  # per message
MAX_REVIEWED_FILES = 300
MAX_FILE_DIFF_CHARS = 2_000_000
MAX_BELOW = 200  # changed files below a name that was a folder before, or is one now
CONTEXT_LINES = 12  # around each change
WAIT_SECONDS = 900  # for checks to finish
START_SECONDS = 60  # for checks to show up at all
POLL_SECONDS = 8
STATE_TRIES, STATE_SECONDS = 6, 2  # GitHub works out in the background whether a pull request can be merged

_CI_FILES = re.compile(r"\.github/workflows/[^/]+\.ya?ml|\.circleci/.+|\.travis\.yml|\.gitlab-ci\.yml|azure-pipelines\.ya?ml|Jenkinsfile|\.buildkite/.+", re.IGNORECASE)
_METHODS = (("squashMergeAllowed", "squash"), ("mergeCommitAllowed", "merge"), ("rebaseMergeAllowed", "rebase"))
_MAKEFILES = ("GNUmakefile", "makefile", "Makefile")  # in the order in which make looks for them
_MAKE_TEST = re.compile(r"^(?:[^\s#:=][^#:=\n]*[ \t])?test(?:[ \t][^#:=\n]*)?::?(?!=)", re.MULTILINE)  # a rule for `test`, maybe with others
# Everything with a rule is built again, so that no old program and no folder named test passes for the result. What make says is needed below.
_C_TESTS = ["make", "--always-make", "--no-silent", "test"]
_JAVA_TESTS = [
    "sh", "-c", f"find . -name '*.java' -exec javac -cp {JUNIT_JAR} -encoding UTF-8 -d /tmp/out {{}} + && "
    f"java -jar {JUNIT_JAR} execute --scan-class-path=/tmp/out --class-path=/tmp/out --include-classname='.*' --fail-if-no-tests --disable-banner",
]  # fmt: skip


def test_commands(names: list[str], read: Callable[[str], str], junit: Callable[[], bool]) -> list[list[str]]:
    """How a project with these files is tested. Found here, so that the model can't choose something that always passes."""
    commands = [["python", "-m", "pytest", "-q"]] if any(fake_tests.PYTHON_TEST.fullmatch(name) for name in names) else []
    if "package.json" in names:
        try:
            script = json.loads(read("package.json"))["scripts"]["test"]
        except (ValueError, KeyError, TypeError):
            script = ""
        if isinstance(script, str) and script.strip() and "no test specified" not in script:
            commands.append(["npm", "test"])
    makefile = next((name for name in _MAKEFILES if name in names), None)
    if makefile and any(name.lower().endswith(C_FILES) for name in names) and _MAKE_TEST.search(read(makefile)):
        commands.append(_C_TESTS)
    if any(name.lower().endswith(".java") for name in names) and junit():
        commands.append(_JAVA_TESTS)
    return commands


def folder_tests(folder: Workspace) -> list[list[str]]:
    """How the project in this folder is tested, as its files are now."""
    names = folder.files()

    def read(name: str) -> str:
        try:
            return folder.read_text(name)
        except WorkspaceError:
            return ""

    return test_commands(names, read, lambda: any("org.junit" in read(name) for name in names if name.lower().endswith(".java")))


def tested_nothing(argv: list[str], output: str, cut: bool) -> str | None:
    """Why a command that succeeded still proves nothing."""
    if argv == _C_TESTS:
        if re.search(r"^make: (?:Nothing to be done for 'test'|'test' is up to date)", output, re.MULTILINE):
            return "its test rule runs nothing"
        if re.search(r"^make(?:\[\d+\])?: .*\(ignored\)\s*$", output, re.MULTILINE):
            return "a step failed, and the Makefile ignores that"
        if cut:
            return "it printed so much that a failed step could have been missed. The tests have to print less"
    # Also if every test is switched off, or one of them ended the whole run.
    if argv == _JAVA_TESTS and not re.search(r"^\[\s*[1-9]\d* tests successful\s*\]", output, re.MULTILINE):
        return "no JUnit test was run to its end"
    return None


def _called(argv: list[str]) -> str:
    return "javac and JUnit" if argv == _JAVA_TESTS else show(argv)


_NOT_READY = {
    "DIRTY": "It has conflicts with the main branch. The user has to solve them.",
    "BEHIND": "GitHub wants the branch to be up to date with the main branch first. The user can update it on GitHub.",
    "BLOCKED": "GitHub's rules for this repository don't allow the merge yet, for example because a person has to approve it. The user can see why on GitHub.",
    "UNSTABLE": "Not all of its checks have passed.",
    "DRAFT": "It is still a draft.",
    "UNKNOWN": "GitHub is still working out whether it can be merged. Try again in a moment.",
}


class Merger:
    """ask: one question to the local model, for the review. runner: the project's sandbox. Neither is needed to do a merge that was proposed."""

    def __init__(self, github: GitHub, store: LocalStore, workspace_id: str, runner: CommandRunner | None = None):
        self.github = github
        self.repo = github.repo
        self.name = github.connection["repo"]
        self.store = store
        self.workspace_id = workspace_id
        self.runner = runner
        self.ask: Callable[[list[dict]], str] | None = None
        self.part_tokens = local_review.MAX_PART_TOKENS
        self.choose: Callable[[], local_review.Reviewer] | None = None  # sets the two above, just before a review
        self.chosen: str | None = None  # the user's Reviewer Model
        self.request: Callable[[str, list[str]], str] = lambda branch, files: ""  # what the user asked for, only for the pull request of this branch
        self.tell: Callable[[str], None] = lambda text: None  # gets what is happening now
        self.reviews = 0
        self.last: dict | None = None  # the result of the newest review of this turn

    def _stop(self) -> StopSignal:
        return self.repo.stop or StopSignal()

    # -- the pull request ----------------------------------------------------------------------
    def _look_at(self, number: int) -> dict:
        fields = "number,title,body,url,state,isDraft,headRefOid,headRefName,baseRefName,mergeStateStatus,reviewDecision,mergeCommit"
        return gh_json(["pr", "view", str(number), f"--repo={self.name}", f"--json={fields}"], self.repo.stop)

    def _own_pr(self, now: dict) -> tuple[str, str, dict]:
        """(branch, its last commit, its open pull request). Raises GitError unless all three belong together."""
        branch = self.github._work_branch(now)
        head = self.repo.git("rev-parse", "HEAD").strip()
        found = self.github._open_one(branch)
        if not found:
            raise GitError(f"The branch '{branch}' has no open pull request. Use gh_open_pr first.")
        pr = self._look_at(found["number"])
        self._must_match(pr, branch, head, now)
        return branch, head, pr

    def _must_match(self, pr: dict, branch: str, head: str, now: dict) -> None:
        if pr["state"] != "OPEN":
            raise GitError(f"Pull request #{pr['number']} is not open any more.")
        if pr["headRefName"] != branch or pr["baseRefName"] != now["default"]:
            raise GitError(f"Pull request #{pr['number']} does not go from '{branch}' into {now['default']}, so it can't be merged from here.")
        if pr["headRefOid"] != head:
            raise GitError(f"The last commit of pull request #{pr['number']} on GitHub is not the last commit on this computer. Push first, or let the user get the newer commits.")

    def _changed(self, now: dict, head: str) -> tuple[str, dict[str, str]]:
        """(where the branch left the main branch, the files it changes with what happened to them)"""
        base = self.repo.find("merge-base", self.github.fetch(now["default"]), head)
        if not base:
            raise GitError(f"This branch has nothing in common with {now['default']}.")
        rows = split_paths(self.repo.git("diff-tree", "-r", "--name-status", "--no-renames", "-z", base, head))
        return base, dict(zip(rows[1::2], rows[::2]))

    def _all_committed(self, files: dict[str, str]) -> None:
        if left := sorted(set(files) & set(self.repo.changed_files()) | self.github.waiting & set(files)):
            shown = ", ".join(one_line(path) for path in left if local_git.may_show(path))
            raise GitError(f"There are changes in files of this pull request that are not committed yet: {shown[:300] or 'a file that may hold secrets'}. Commit and push them first.")

    # -- the review ----------------------------------------------------------------------------
    def review(self) -> tuple[str, str]:
        now = self.github.look()
        branch, head, pr = self._own_pr(now)
        base, files = self._changed(now, head)
        self._all_committed(files)
        self.last = result = self.store.get_review(self.workspace_id, self.name, base, head)
        if result is None:  # the same commit is never reviewed again, or asking often enough would make every review clean
            reviewer = self.choose() if self.choose else None
            if reviewer:
                self.ask, self.part_tokens = reviewer.ask, reviewer.part_tokens
            if self.ask is None:
                raise GitError("There is no model to review this.")
            if self.reviews >= MAX_REVIEWS:
                raise GitError(f"There were {MAX_REVIEWS} reviews for this message already. Tell the user what is still open.")
            self.reviews += 1
            self.tell(f"Commit {head[:9]}, {len(files)} files" + (f", reviewer: {reviewer.model}" if reviewer else ""))
            material, tests = self._material(pr, base, head, files), self._test_files(base, head, files)
            material.request, material.facts = self.request(branch, list(files)), tests.facts
            result = local_review.review(material, self.part_tokens, self.ask, tests.problems, self.tell)
            if reviewer:
                result.update(model=reviewer.model, note=reviewer.note)
            self.last = result
            if result["clean"] or result["findings"]:  # else only something could not be read, and with other settings it might
                self.store.save_review(self.workspace_id, self.name, base, head, result)
        elif self.chosen and result.get("model") not in (None, self.chosen) and self.chosen not in (result.get("note") or ""):
            text, summary = local_review.report(result, pr["number"], head)
            return f"{text}\nThis commit was reviewed before. The Reviewer Model {self.chosen} that is chosen now reviews from the next commit on.", summary
        return local_review.report(result, pr["number"], head)

    def _test_files(self, base: str, head: str, files: dict[str, str]) -> fake_tests.Found:
        """What can be said for certain about the tests in this change."""

        def text(commit: str, path: str) -> str | None:
            return self.repo.git("cat-file", "blob", f"{commit}:{path}") if self.github._is_text(commit, path) else None

        return fake_tests.look({path: (text(base, path), text(head, path)) for path in files if fake_tests.is_test(path) and local_git.may_show(path)})

    def _material(self, pr: dict, base: str, head: str, files: dict[str, str]) -> local_review.Material:
        names = [name for name in split_paths(self.repo.git("ls-tree", "-r", "--name-only", "-z", head)) if local_git.may_show(name)]
        names.sort(key=lambda name: "test" not in name.casefold())  # these first, because the list may be cut
        material = local_review.Material(one_line(pr["title"])[:300], pr["body"] or "", names[:200], [])
        for number, (path, state) in enumerate(files.items()):
            shown = one_line(path)
            # To git, a name also means everything below it: where a file replaced a folder, that would show the folder's secrets.
            below = [other for other in files if other.startswith(f"{path}/")]
            if not local_git.may_show(path):
                material.unread.append("a file that may hold secrets")
            elif number >= MAX_REVIEWED_FILES or len(below) > MAX_BELOW:
                material.unread.append(f"{shown} (too many files)")
            elif self.github._is_text(base if state == "D" else head, path):
                # --text: the repository can tell git not to show some kinds of files, and the reviewer has to see them.
                args = ["diff-tree", "-r", "-p", "--text", f"-U{CONTEXT_LINES}", *local_git.DIFF, base, head, "--"]
                args += [f":(top,literal){path}", *(f":(top,exclude,literal){other}" for other in below)]
                _, diff, cut = self.repo.run(args, limit=MAX_FILE_DIFF_CHARS, extra={"GIT_LITERAL_PATHSPECS": "0"})
                if cut or not diff.strip():  # every change shows something, so without that git did not find the name
                    material.unread.append(f"{shown} ({'too large' if cut else 'git does not show its changes'})")
                else:
                    material.diffs.append((path, diff))
            elif state == "D":
                material.diffs.append((path, f"Deleted, and not a text file: {shown}\n"))
            else:
                material.unread.append(f"{shown} (not a text file)")
        return material

    # -- checks --------------------------------------------------------------------------------
    def _has_ci(self, head: str, now: dict) -> bool:
        """Whether the repository has checks, also if none has been reported for this pull request."""
        base = self.repo.remote_ref(now["default"])
        for commit in (head, base):
            if commit and any(_CI_FILES.fullmatch(name) for name in split_paths(self.repo.git("ls-tree", "-r", "--name-only", "-z", commit))):
                return True
        listed = gh_json(["api", f"repos/{self.name}/actions/workflows?per_page=100"], self.repo.stop)
        return any(flow["state"] == "active" and flow["path"].startswith(".github/workflows/") for flow in listed["workflows"])

    def _open_runs(self, head: str) -> list[str]:
        """Workflows of this commit that have not succeeded, or not yet. A job that needs another one, or a workflow that could not even
        start, has no check, so looking only at the checks would miss it."""
        listed = gh_json(["api", f"repos/{self.name}/actions/runs?head_sha={head}&per_page=100"], self.repo.stop)
        newest: dict[tuple, dict] = {}
        for run in sorted(listed["workflow_runs"], key=lambda run: run["id"]):
            if run["path"].startswith(".github/workflows/"):
                newest[run["workflow_id"], run["event"]] = run
        fine = ("success", "skipped", "neutral")
        return [
            f"{one_line(run['name'] or run['path'])[:80]} ({(run['conclusion'] if run['status'] == 'completed' else 'not finished') or 'unknown'})"
            for run in newest.values() if run["status"] != "completed" or run["conclusion"] not in fine
        ]  # fmt: skip

    def checks(self, wait: bool = False) -> tuple[str, str]:
        """gh_pr_checks. wait: until all have finished, or for WAIT_SECONDS."""
        waited, has_ci = 0, None
        while True:
            text, summary = self.github.pr_checks()
            self.tell(summary + (f", waiting for {waited} seconds" if waited else ""))
            none_yet = summary.endswith("no checks yet")
            if none_yet and wait and has_ci is None:
                has_ci = self._has_ci("HEAD", self.github.look())
            if none_yet and has_ci is False:
                return f"{text}\nThis repository has no checks (CI). gh_merge_pr runs the project's tests in the sandbox instead.", summary
            if not wait or " open" not in summary or " fail" in summary:
                return text, summary
            running = " pending" in summary or none_yet
            if not running and not any("(not finished)" in run for run in self._open_runs(self.repo.git("rev-parse", "HEAD").strip())):
                return text, summary
            if waited >= (START_SECONDS if none_yet else WAIT_SECONDS):
                return f"{text}\nThey are still not finished after {waited} seconds. Say so and end your answer.", summary
            self._stop().wait(POLL_SECONDS)
            waited += POLL_SECONDS

    def _passed_checks(self, pr: dict, head: str) -> list[str] | None:
        """The names of the checks that passed. None: there are none. Raises GitError if one has not passed."""
        checks = self.github._checks(pr, "name,bucket")
        if bad := [c for c in checks if c["bucket"] not in ("pass", "skipping")]:
            shown = ", ".join(f"{one_line(c['name'])[:80]} ({c['bucket']})" for c in bad[:5])
            more = " Wait for them with gh_pr_checks and wait=true." if all(c["bucket"] == "pending" for c in bad) else " gh_pr_check_logs shows why."
            raise GitError(f"Not all checks on GitHub have passed: {shown}. So it can't be merged.{more}")
        if runs := self._open_runs(head):
            raise GitError(f"Not every workflow on GitHub has succeeded for this commit: {', '.join(runs[:5])}. So it can't be merged. gh_pr_checks with wait=true waits for those that are not finished; if one failed, the user can look at it on GitHub.")
        if not checks:
            return None
        passed = [one_line(c["name"])[:100] for c in checks if c["bucket"] == "pass"]
        if not passed:
            raise GitError("All checks on GitHub were skipped, so none of them says that this works. The user can look at it on GitHub.")
        return passed[:MAX_CHECKS]

    def _test_commands(self, head: str) -> list[list[str]]:
        def junit() -> bool:
            found = self.repo.run(["grep", "-l", "-z", "-F", "-e", "org.junit", head], ok=(0, 1))[1]
            return any(name.lower().endswith(".java") for name in split_paths(found))

        return test_commands(split_paths(self.repo.git("ls-tree", "-r", "--name-only", "-z", head)), lambda name: self.repo.git("cat-file", "blob", f"{head}:{name}"), junit)

    def _tests(self, head: str) -> str:
        """Runs the project's tests in the sandbox, on exactly this commit."""
        commands = self._test_commands(head)
        if not commands:
            raise GitError("This repository has no checks on GitHub, and no tests were found that could run here (pytest, npm test, a `test` rule in the Makefile of a C project, or JUnit). So it can't be merged from here. The user can merge it on GitHub.")
        if not self.runner:
            raise GitError("This repository has no checks on GitHub, so its tests have to pass in the sandbox first, which is not set up. The user can do that in the project panel.")
        done = []
        with tempfile.TemporaryDirectory(prefix="cortex-merge-") as place:
            files = Path(place).resolve() / "files"
            files.mkdir()
            index = {"GIT_INDEX_FILE": str(Path(place) / "index")}
            self.repo.run(["read-tree", head], extra=index)
            # Links become small text files, so that nothing leads out of this copy.
            self.repo.run(["-c", "core.symlinks=false", "checkout-index", "--all", "--quiet", f"--prefix={files}/"], extra=index, seconds=60)
            runner = CommandRunner(Workspace(str(files)), self.runner.volume, self.runner.fingerprint, stop=self.repo.stop, on_output=self.runner.on_output)
            for argv in commands:
                self.tell(f"Running the tests of this commit in the sandbox: {_called(argv)}")
                result = runner.run(Command(argv, "", MAX_SECONDS, False))
                if "pytest" in argv and result["exit_code"] and "No module named pytest" in result["output"]:
                    argv = ["python", "-m", "unittest"]
                    result = runner.run(Command(argv, "", MAX_SECONDS, False))
                if result["exit_code"] or result["timed_out"]:
                    raise GitError(f"This repository has no checks on GitHub, and its tests did not pass in the sandbox: {_called(argv)}: {summarize(result)}. So it can't be merged. Run them with run_command to see why.")
                if problem := tested_nothing(argv, result["output"], CUT in result["notes"]):
                    raise GitError(f"This repository has no checks on GitHub, and its tests prove nothing: {_called(argv)} succeeded, but {problem}. So it can't be merged.")
                done.append(f"{_called(argv)}: {summarize(result)}")
        return "; ".join(done)

    # -- the merge -----------------------------------------------------------------------------
    def _ready(self, now: dict, base: str, head: str, pr: dict, tests: str | None) -> dict:
        """What speaks for the merge. Raises GitError if something is missing. tests: passed before, for this same commit."""
        if pr["isDraft"]:
            raise GitError(f"Pull request #{pr['number']} is still a draft. The user can mark it as ready on GitHub.")
        found = self.store.get_review(self.workspace_id, self.name, base, head)
        if not found:
            raise GitError(f"The last commit {head[:9]} has not been reviewed yet, or not completely, or not against the main branch as it is now. Use review_pr_diff first.")
        if not found["clean"]:
            raise GitError(f"The review of the last commit {head[:9]} is not clean, so it can't be merged. review_pr_diff shows what is open.")
        if pr["reviewDecision"] == "CHANGES_REQUESTED":
            raise GitError("Someone asked for changes on GitHub, so it can't be merged. The user has to settle that there.")
        checks = self._passed_checks(pr, head)
        if checks is None:
            if self._has_ci(head, now):
                raise GitError("The checks on GitHub have not reported anything yet, so it can't be merged. Wait for them with gh_pr_checks and wait=true.")
            tests = tests or self._tests(head)
        for _ in range(STATE_TRIES):
            if pr["mergeStateStatus"] != "UNKNOWN":
                break
            self._stop().wait(STATE_SECONDS)
            pr = self._look_at(pr["number"])
        if pr["mergeStateStatus"] not in ("CLEAN", "HAS_HOOKS"):
            raise GitError(f"Pull request #{pr['number']} can't be merged now. {_NOT_READY.get(pr['mergeStateStatus'], 'GitHub does not say why.')}")
        optional = [f"{f['file']}: {f['problem']}" for f in found["findings"]]
        return {"checks": checks or [], "tests": None if checks else tests, "remarks": optional, "reviewer": found.get("model") or ""}

    def _method(self) -> str:
        allowed = gh_json(["repo", "view", self.name, f"--json={','.join(name for name, _ in _METHODS)}"], self.repo.stop)
        method = next((method for name, method in _METHODS if allowed.get(name)), None)
        if not method:
            raise GitError("This repository allows no way to merge.")
        return method

    def propose(self, reason: str) -> GitAction:
        now = self.github.look()
        about = {key: now[key] for key in ("repo", "account", "public")}
        about["base"] = now["default"]
        if done := self._merged_already(now):
            return GitAction("merge", reason, {**about, **done})
        branch, head, pr = self._own_pr(now)
        base, files = self._changed(now, head)
        self._all_committed(files)
        ready = self._ready(now, base, head, pr, None)
        return GitAction("merge", reason, {
            **about, "branch": branch, "head": head, "number": pr["number"], "title": one_line(pr["title"])[:300], "url": self.github._checked_url(pr["url"]),
            "method": self._method(), "uncommitted": len(self.repo.changed_files()), "merged": False, **ready,
        })  # fmt: skip

    def _merged_already(self, now: dict) -> dict | None:
        """The current branch was merged on GitHub, or before a crash, so only the tidying up is left."""
        branch = self.github._work_branch(now)
        head = self.repo.git("rev-parse", "HEAD").strip()
        found = self.github._pull_requests(branch)
        if not found or any(pr["state"] == "OPEN" for pr in found) or found[0]["state"] != "MERGED" or found[0]["headRefOid"] != head:
            return None
        pr = self._look_at(found[0]["number"])
        if pr["baseRefName"] != now["default"]:
            return None
        return {"branch": branch, "head": head, "number": pr["number"], "title": one_line(pr["title"])[:300], "url": self.github._checked_url(pr["url"]), "method": "",
                "uncommitted": len(self.repo.changed_files()), "merged": True, "checks": [], "tests": None, "remarks": []}  # fmt: skip

    def merge(self, details: dict) -> dict:
        """After the click, or at once with Full Autonomy."""
        now = self.github.look()
        if any(now[key] != details[key] for key in ("repo", "account", "public")) or now["default"] != details["base"]:
            raise GitError("The repository, account or main branch on GitHub has changed since this was shown. Ask for a new card.")
        branch, head, number = details["branch"], details["head"], details["number"]
        if self.github._is_protected(branch, now):
            raise GitError(f"'{branch}' is a protected branch.")
        pr = self._look_at(number)
        if self._is_merged(pr, head) and pr["baseRefName"] != details["base"]:
            raise GitError(f"Pull request #{number} was merged into {one_line(pr['baseRefName'])}, not into {details['base']}. Nothing was changed here.")
        if not self._is_merged(pr, head):
            if self.github._work_branch(now) != branch or self.repo.git("rev-parse", "HEAD").strip() != head:
                raise GitError(f"This was meant for the commit {head[:9]} of {branch}, which is not checked out now. Nothing was merged. Ask for a new card.")
            self._must_match(pr, branch, head, now)
            base, files = self._changed(now, head)
            self._all_committed(files)
            self._ready(now, base, head, pr, details["tests"])
            self.tell("Merging on GitHub")
            self._stop().check()
            self.repo.stop = None  # from here it takes seconds, and half a merge or half a checkout would be worse than waiting
            pr = self._merge_on_github(number, head, details["method"])
        self.repo.stop = None
        return {"summary": " ".join([f"Pull request #{number} was merged into {now['default']}.", *self._tidy_up(branch, head, now["default"], pr)]), "url": self.github._checked_url(pr["url"])}

    @staticmethod
    def _is_merged(pr: dict, head: str) -> bool:
        return pr["state"] == "MERGED" and pr["headRefOid"] == head

    def _merge_on_github(self, number: int, head: str, method: str) -> dict:
        if method not in ("squash", "merge", "rebase"):
            raise GitError("This repository's way to merge is not known. Ask for a new card.")
        problem = None
        try:
            # GitHub refuses this if the branch has another commit by now, or if a rule is not met.
            gh(["pr", "merge", str(number), f"--repo={self.name}", f"--{method}", "--delete-branch", f"--match-head-commit={head}"], self.repo.stop)
        except GitError as exc:
            problem = exc  # it may have been merged all the same, for example when only deleting the branch failed
        try:
            pr = self._look_at(number)
        except GitError as exc:
            raise GitError(f"It is not known whether pull request #{number} was merged, because GitHub did not answer. Look on GitHub, then try again. {problem or exc}") from exc
        if not self._is_merged(pr, head):
            raise GitError(f"Pull request #{number} is not merged. {problem or 'GitHub may have put it in a queue: look on GitHub.'}")
        return pr

    # -- back to a clean main branch -----------------------------------------------------------
    def _tidy_up(self, branch: str, head: str, base: str, pr: dict) -> list[str]:
        """The merge is done, so from here nothing fails any more: what can't be done safely is left as it is, and said."""
        said = []
        try:
            on_github = self.github._pushed(branch)
            said.append(f"The branch {branch} is still on GitHub: delete it there." if on_github else f"The branch {branch} was deleted on GitHub.")
            ref = self.github.fetch(base)
        except GitError:
            return [*said, f"GitHub could not be reached after that, so your folder is still on {self.repo.branch()}. Ask to merge again to tidy up."]
        if self.repo.find("rev-parse", "--verify", "-q", f"refs/heads/{branch}") not in (head, None):
            return [*said, f"Your branch {branch} has commits that are not in the merge, so it was kept and your folder was left as it is."]
        if self.repo.branch() == branch:
            try:
                has_base = self.repo.find("rev-parse", "--verify", "-q", f"refs/heads/{base}")
                self.repo.run(["switch", "--quiet", "--no-overwrite-ignore", "--no-guess", *([base] if has_base else ["--no-track", "-c", base, ref])], seconds=60)
            except GitError:
                return [*said, f"Your folder is still on {branch}, because switching to {base} would have overwritten uncommitted work."]
        if self.repo.branch() != base:
            return [*said, f"Your folder is on another branch than {branch} by now, so it was left as it is."]
        try:
            self.repo.run(["merge", "--quiet", "--ff-only", "--no-autostash", "--no-overwrite-ignore", ref], seconds=60)
            said.append(f"Your folder is on {base}, with the merge in it." if self._has_merge(pr) else f"Your folder is on {base}, but the merge has not arrived there yet.")
        except GitError:
            said.append(f"Your folder is on {base}, which could not be brought up to date, because it has commits or uncommitted work of its own.")
        if self.repo.find("rev-parse", "--verify", "-q", f"refs/heads/{branch}") == head:
            said.append(self.github.delete_here(branch, head, gone=not on_github))
        return said

    def _has_merge(self, pr: dict) -> bool:
        commit = (pr.get("mergeCommit") or {}).get("oid") or ""
        return bool(re.fullmatch(r"[0-9a-f]{40,64}", commit)) and self.repo.run(["merge-base", "--is-ancestor", commit, "HEAD"], ok=(0, 1, 128))[0] == 0
