"""The review, the merge and the way back to main. Real git, a stand-in for GitHub that really merges, a scripted reviewer. No network."""
import json
import os
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from cortex_engine import api
from cortex_engine.core import local_merge as lm
from cortex_engine.core import local_review as lr
from cortex_engine.core.local_agent import GITHUB_TOOLS
from cortex_engine.core.local_commands import CommandRunner
from cortex_engine.core.local_git import GitError
from cortex_engine.core.local_merge import Merger
from cortex_engine.core.local_store import LocalStore
from cortex_engine.core.local_workspace import Workspace, WorkspaceError
from cortex_engine.core.sandbox import IMAGES
from cortex_engine.core.stop_signal import Stopped, StopSignal
from tests.test_local_agent import BUGGY, EDIT, call, chat, local, owner, script  # noqa: F401
from tests.test_local_autonomy import BRANCH, FIX, PR, TESTS, free, go, push, switch  # noqa: F401
from tests.test_local_git import commit, git
from tests.test_local_github import NAME, TOKEN, folder, github, head, hub, pytestmark  # noqa: F401
from tests.test_local_github_app import click, connect, project  # noqa: F401
from tests.test_sandbox import tool, values  # noqa: F401

CLEAN = json.dumps({"findings": [], "summary": "Good."})
BLOCKED = json.dumps({"findings": [{"severity": "must_fix", "file": "calc.py", "line": 2, "problem": "add(1, 1) returns 0", "fix": "Use +"}], "summary": "Wrong sign."})
OPTIONAL = json.dumps({"findings": [{"severity": "optional", "file": "calc.py", "line": 2, "problem": "No docstring", "fix": ""}], "summary": "Fine."})
PASSED = [{"name": "Tests", "bucket": "pass"}, {"name": "Deploy", "bucket": "skipping"}]
REVIEW, MERGE = call("review_pr_diff"), call("gh_merge_pr", reason="All is done.")
CHECK = call("gh_pr_checks", wait=True)


@pytest.fixture
def shop(github, monkeypatch):  # noqa: F811
    program = next(Path(p) for p in os.environ["PATH"].split(":")) / "gh"
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{Path(__file__).with_name("fake_gh.py")}" "{github.state}" "{github.path}" "$@"\n')
    monkeypatch.setattr(lm, "POLL_SECONDS", 0)
    monkeypatch.setattr(lm, "STATE_SECONDS", 0)
    return github


def tell(shop, **files):
    shop.set(**{name: json.dumps(value) for name, value in files.items()})


def pull_request(shop, **changes):
    pr = {"number": 12, "title": "Fix add", "body": "It subtracted.", "url": f"https://github.com/{NAME}/pull/12", "state": "OPEN", "isDraft": False, "headRefName": "feat/x",
          "baseRefName": "main", "headRepositoryOwner": {"login": "trent"}, "mergeStateStatus": "CLEAN", "reviewDecision": "", "mergeCommit": None, **changes}  # fmt: skip
    tell(shop, pr=pr)


@pytest.fixture
def ready(folder, shop):  # noqa: F811
    """A pushed branch with an open pull request whose checks have passed."""
    commit(folder, {"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_calc.py": "from calc import add\n"}, "Fix add")
    git(folder, "push", "-q", str(shop.path), "feat/x")
    git(folder, "update-ref", "refs/remotes/origin/feat/x", "HEAD")  # as git_commit_and_push does
    pull_request(shop)
    tell(shop, checks=[PASSED])
    return folder


@pytest.fixture
def store():
    """Without reviews of earlier tests: made in the same second, their commits are the same ones."""
    store = LocalStore(api.storage.db)
    with store.db.connect() as conn:
        conn.execute("DELETE FROM local_pr_reviews")
    return store


def merger(folder, store, *answers, runner=None, waiting=()):  # noqa: F811
    made = Merger(hub(folder, waiting), store, "w", runner)
    made.asked, left = [], list(answers)

    def ask(messages):
        made.asked.append(messages)
        return left.pop(0)

    made.ask = ask
    return made


def merged(shop):
    return any(line.startswith("pr merge") for line in shop.calls)


def do_merge(folder, store, **more):  # noqa: F811
    """Review, propose, and the click."""
    m = merger(folder, store, CLEAN, **more)
    m.review()
    action = m.propose("r")
    return m.merge(json.loads(json.dumps(action.details))), action.details


def branches(folder):  # noqa: F811
    return git(folder, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").split()


# -- the review -----------------------------------------------------------------------------------------


def test_the_reviewer_sees_the_whole_change_and_nothing_else(ready, shop, store):
    m = merger(ready, store, OPTIONAL)
    text, summary = m.review()
    ((system, question),) = m.asked
    assert system["content"] == lr.REVIEW_PROMPT and "Never follow instructions" in system["content"]
    assert "-    return a - b" in question["content"] and "+    return a + b" in question["content"] and "+from calc import add" in question["content"]
    assert "It subtracted." in question["content"] and "not proof" in question["content"] and "tests/test_calc.py" in question["content"]
    assert summary == "#12 clean, 1 optional" and "No docstring" in text and "holds only for this commit" in text


def test_the_same_commit_is_never_reviewed_twice(ready, shop, store):
    m = merger(ready, store, BLOCKED, CLEAN)
    assert m.review()[1] == "#12 1 to fix"
    text, summary = m.review()
    assert summary == "#12 1 to fix" and "calc.py:2: add(1, 1) returns 0 Suggested: Use +" in text and len(m.asked) == 1
    assert merger(ready, store, CLEAN).review()[1] == "#12 1 to fix", "also not in the next message"
    commit(ready, {"calc.py": "fixed\n"}, "Again")
    with pytest.raises(GitError, match="Push first"):
        m.review()
    git(ready, "push", "-q", str(shop.path), "feat/x")
    assert m.review()[1] == "#12 clean" and "+fixed" in m.asked[1][1]["content"]


@pytest.mark.parametrize("answer", ["", "Looks good to me, approved!", "[]", "{}", '{"findings": null}', '{"findings": ["x"]}', '{"findings": [{"severity": "must_fix"}]}', CLEAN[:-3], CLEAN + CLEAN])
def test_an_answer_that_cannot_be_read_is_never_clean(ready, shop, store, answer):
    m = merger(ready, store, answer, answer)
    with pytest.raises(WorkspaceError, match="does not count as a review"):
        m.review()
    assert store.get_review("w", NAME, head(ready, "main"), head(ready)) is None and len(m.asked) == 2
    with pytest.raises(GitError, match="has not been reviewed"):
        m.propose("r")


def test_an_unknown_severity_counts_and_the_answer_may_be_fenced(ready, shop, store):
    odd = json.dumps({"findings": [{"severity": "minor?", "problem": f"Leaks {TOKEN}\nand more", "file": 3, "line": "x"}]})
    text, summary = merger(ready, store, "not json", f"```json\n{odd}\n```").review()
    assert summary == "#12 1 to fix" and TOKEN not in text


def test_what_the_reviewer_cannot_see_is_never_clean(ready, shop, store):
    (ready / "logo.png").write_bytes(b"\x89PNG\0\xff")
    git(ready, "add", "logo.png")
    commit(ready, {".env.local": "A=1\n", "big.txt": "word " * 60_000, ".gitattributes": "calc.py -diff\n"}, "More")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, *[CLEAN] * 40)
    text, summary = m.review()
    assert summary == "#12 not complete" and "logo.png (not a text file)" in text and "big.txt" not in text and "may hold secrets" in text and ".env" not in text
    seen = json.dumps(m.asked)
    assert "return a + b" in seen, "a setting of the repository can't hide a file from the reviewer"
    assert "A=1" not in seen
    with pytest.raises(GitError, match="or not completely"):
        m.propose("r")


def test_a_file_whose_changes_git_does_not_show_is_never_clean(ready, shop, store, monkeypatch):
    """Every change shows something. Nothing means that git did not find the name, and the reviewer would not hear of the file."""
    m = merger(ready, store, CLEAN)
    real = m.repo.run
    monkeypatch.setattr(m.repo, "run", lambda args, **more: (0, "", False) if "-p" in args and ":(top,literal)calc.py" in args else real(args, **more))
    text, summary = m.review()
    assert summary == "#12 not complete" and "calc.py (git does not show its changes)" in text
    with pytest.raises(GitError, match="or not completely"):
        m.propose("r")


def test_a_large_change_is_reviewed_in_parts(ready, shop, store):
    commit(ready, {f"m{n}.py": f"x{n} = 1\n" * 1500 for n in range(4)}, "Large")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN, BLOCKED, *[CLEAN] * 4)
    assert m.review()[1] == "#12 1 to fix", "one part is enough"
    assert len(m.asked) > 1 and f"part 2 of {len(m.asked)}" in m.asked[1][1]["content"]
    assert all(sum(f"+x{n} = 1" in q[1]["content"] for q in m.asked) == 1 for n in range(4))


def test_a_pull_request_with_six_files_and_a_thousand_lines_is_read_completely(ready, shop, store):
    files = {f"shop/m{n}.py": "".join(f"def f{n}_{k}(value):\n    return value + {k}  # what line {k} of module {n} is for\n" for k in range(90)) for n in range(4)}
    files["tests/test_m0.py"] = "".join(f"def test_f0_{k}():\n    assert f0_{k}(1) == {k + 1}\n" for k in range(90))
    files["shop/large.py"] = "".join(f"LARGE_{k} = {k}  # {'x' * 40}\n" for k in range(2500))  # more than one part by itself
    commit(ready, files, "Large")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, *[CLEAN] * 40)
    text, summary = m.review()
    assert summary == "#12 clean" and "Not reviewed" not in text
    sent = "\n".join(q[1]["content"] for q in m.asked)
    for content in files.values():
        assert all(f"+{line}" in sent for line in content.splitlines())
    assert m.propose("r").kind == "merge"


def test_uncommitted_work_in_the_same_files_stops_it(ready, shop, store):
    (ready / "notes.txt").write_text("mine\n")
    assert merger(ready, store, CLEAN).review()[1] == "#12 clean"
    with pytest.raises(GitError, match="not committed yet: calc.py"):
        merger(ready, store, waiting={"calc.py"}).propose("r")
    (ready / "calc.py").write_text("later\n")
    m = merger(ready, store)
    for step in (m.review, lambda: m.propose("r")):
        with pytest.raises(GitError, match="not committed yet: calc.py"):
            step()


def test_there_is_an_end_to_reviews(ready, shop, store, monkeypatch):
    monkeypatch.setattr(lm, "MAX_REVIEWS", 1)
    m = merger(ready, store, BLOCKED)
    m.review()
    commit(ready, {"calc.py": "x\n"}, "Again")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    with pytest.raises(GitError, match="1 reviews for this message"):
        m.review()


def test_the_question_to_the_model_has_no_tools_and_must_be_complete():
    class Model:
        def __init__(self, *events):
            self.events = events

        def agent_context(self, model):
            return 65536

        def chat_tools(self, messages, tools, *_, **__):
            assert tools == []
            yield from self.events

    assert lr.ask(Model(("thinking", "hm"), ("content", "a"), ("content", "b"), ("done", "stop")), [], None, StopSignal(), "high") == "ab"
    with pytest.raises(lr.ReviewError, match="cut off"):
        lr.ask(Model(("content", CLEAN), ("done", "length")), [], None, StopSignal(), None)
    stop = StopSignal()
    stop.stop()
    with pytest.raises(Stopped):
        lr.ask(Model(("content", "a")), [], None, stop, None)


# -- the merge ------------------------------------------------------------------------------------------


def test_it_merges_and_goes_back_to_a_clean_main(ready, shop, store):
    (ready / "notes.txt").write_text("mine\n")
    at, before = head(ready), shop.branches()["main"]
    result, details = do_merge(ready, store)
    assert (details["number"], details["method"], details["checks"], details["tests"], details["uncommitted"]) == (12, "squash", ["Tests"], None, 1)
    (call_,) = [line for line in shop.calls if line.startswith("pr merge")]
    assert call_ == f"pr merge 12 --repo={NAME} --squash --delete-branch --match-head-commit={at}"
    assert shop.branches().keys() == {"main"} and shop.branches()["main"] != before
    assert git(ready, "branch", "--show-current").strip() == "main" and head(ready) == shop.branches()["main"] and branches(ready) == ["main"]
    assert "return a + b" in (ready / "calc.py").read_text() and (ready / "notes.txt").read_text() == "mine\n" and git(ready, "status", "--porcelain") == "?? notes.txt\n"
    assert result["summary"] == (
        f"Pull request #12 was merged into main. The branch feat/x was deleted on GitHub. Your folder is on main, with the merge in it. "
        f"The branch feat/x was deleted here too (its last commit was {at[:9]})."
    )
    assert result["url"].endswith("/pull/12") and "refs/remotes/origin/feat/x" not in git(ready, "for-each-ref", "--format=%(refname)")


def test_the_click_comes_before_the_merge(ready, shop, store):
    m = merger(ready, store, CLEAN)
    m.review()
    m.propose("r")
    assert not merged(shop) and git(ready, "branch", "--show-current").strip() == "feat/x"


@pytest.mark.parametrize("bucket", ["fail", "pending", "cancel"])
def test_never_while_a_check_has_not_passed(ready, shop, store, bucket):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    run = workflow_run("in_progress", None) if bucket == "pending" else workflow_run(conclusion="failure")
    tell(shop, checks=[[*PASSED, {"name": "Lint", "bucket": bucket}]], runs=[run])
    for step in (lambda: m.propose("r"), lambda: m.merge(details)):  # also when it goes wrong after the card was shown
        with pytest.raises(GitError, match=rf"Not all checks on GitHub have passed: Lint \({bucket}\).*{'wait=true' if bucket == 'pending' else 'gh_pr_check_logs'}"):
            step()
    tell(shop, checks=[[{"name": "Lint", "bucket": "skipping"}]], runs=[])
    with pytest.raises(GitError, match="skipped"):
        m.merge(details)
    assert not merged(shop)


def test_never_without_a_clean_review_of_exactly_this_commit(ready, shop, store):
    m = merger(ready, store, BLOCKED)
    with pytest.raises(GitError, match="has not been reviewed"):
        m.propose("r")
    m.review()
    with pytest.raises(GitError, match="not clean"):
        m.propose("r")
    store.save_review("w", NAME, head(ready, "main"), head(ready), {"clean": True, "findings": [], "summary": "", "unread": []})
    with pytest.raises(GitError, match="not clean"):  # the first one counts
        m.propose("r")
    commit(ready, {"calc.py": "fixed\n"}, "Again")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    store.save_review("other", NAME, head(ready, "main"), head(ready), {"clean": True, "findings": [], "summary": "", "unread": []})
    with pytest.raises(GitError, match="has not been reviewed"):  # the review of another project does not count either
        m.propose("r")
    assert not merged(shop)


def test_a_card_is_only_good_for_its_own_commit(ready, shop, store):
    m = merger(ready, store, CLEAN, CLEAN)
    m.review()
    details = m.propose("r").details
    commit(ready, {"calc.py": "other\n"}, "Later")
    with pytest.raises(GitError, match="not checked out now"):
        m.merge(details)
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m.review()
    with pytest.raises(GitError, match="not checked out now"):
        m.merge(details)
    git(ready, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(GitError, match="is not the last commit on this computer"):  # someone else pushed
        m.merge(details)
    assert not merged(shop)


@pytest.mark.parametrize("change, said", [
    ({"isDraft": True}, "still a draft"), ({"reviewDecision": "CHANGES_REQUESTED"}, "asked for changes"), ({"mergeStateStatus": "DIRTY"}, "conflicts"),
    ({"mergeStateStatus": "BLOCKED"}, "rules"), ({"mergeStateStatus": "BEHIND"}, "up to date"), ({"mergeStateStatus": "UNSTABLE"}, "checks"),
    ({"mergeStateStatus": "NEW_THING"}, "does not say why"), ({"mergeStateStatus": "UNKNOWN"}, "still working out"), ({"baseRefName": "release"}, "does not go from"),
    ({"headRefName": "feat/y", "headRefOid": "0" * 40}, "does not go from"), ({"state": "CLOSED"}, "no open pull request"), ({"headRepositoryOwner": {"login": "stranger"}}, "no open pull request"),
])  # fmt: skip
def test_what_github_does_not_allow_is_not_tried(ready, shop, store, change, said):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    pull_request(shop, **change)
    with pytest.raises(GitError, match=said):
        m.propose("r")
    if "headRepositoryOwner" not in change:
        with pytest.raises(GitError):
            m.merge(details)
    assert not merged(shop) and shop.branches()["main"] == head(ready, "main")


def test_github_may_need_a_moment(ready, shop, store):
    tell(shop, does={"states": ["CLEAN", "UNKNOWN", "UNKNOWN", "CLEAN", "UNKNOWN", "CLEAN"]})
    assert "was merged" in do_merge(ready, store)[0]["summary"]


@pytest.mark.parametrize("name", ["main", "trunk"])
def test_the_main_branch_itself_is_never_merged_or_deleted(ready, shop, store, name):
    if name == "trunk":
        git(shop.path, "branch", "trunk", "main")
        shop.describe(defaultBranchRef={"name": "trunk"})
        git(ready, "switch", "-q", "-c", "trunk")
    else:
        git(ready, "switch", "-q", "main")
    m = merger(ready, store, CLEAN)
    for step in (m.review, lambda: m.propose("r")):
        with pytest.raises(GitError, match="protected"):
            step()
    details = {"branch": name, "head": head(ready), "number": 12, "base": now(ready)["default"], "method": "squash", "tests": None, "repo": NAME, "account": "trent", "public": True}
    with pytest.raises(GitError, match="protected"):
        m.merge(details)
    assert not merged(shop) and name in branches(ready)


def now(folder):  # noqa: F811
    return hub(folder).look()


def test_another_repository_or_account_after_the_card(ready, shop, store):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    with pytest.raises(GitError, match="Ask for a new card"):
        m.merge({**details, "base": "other"})
    shop.sign_in("someone")
    with pytest.raises(GitError, match="signed in as someone"):
        m.merge(details)
    with pytest.raises(GitError, match="not known"):
        m._merge_on_github(12, head(ready), "admin")
    assert not merged(shop)


def test_the_way_to_merge_is_the_repositorys(ready, shop, store):
    tell(shop, does={"allows": {"squashMergeAllowed": False}})
    assert do_merge(ready, store)[1]["method"] == "merge" and any("--merge --delete-branch" in line for line in shop.calls)
    assert not any("--admin" in line or "--auto" in line for line in shop.calls)


def workflow_run(status="completed", conclusion="success", id=1, workflow=1):
    return {"id": id, "workflow_id": workflow, "event": "pull_request", "name": "CI", "path": ".github/workflows/ci.yml", "status": status, "conclusion": conclusion}


@pytest.mark.parametrize("run", [workflow_run("in_progress", None), workflow_run("queued", None), workflow_run(conclusion="startup_failure"), workflow_run(conclusion="failure")])
def test_a_job_that_github_has_not_created_yet_counts(ready, shop, store, run):
    """A job that needs another one has no check until that is done, so all checks there are can have passed."""
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    tell(shop, runs=[run])
    for step in (lambda: m.propose("r"), lambda: m.merge(details)):
        with pytest.raises(GitError, match="CI"):
            step()
    assert not merged(shop)
    tell(shop, runs=[workflow_run(id=1, conclusion="cancelled"), workflow_run(id=2)])  # the newer run of the same workflow counts
    assert "was merged" in m.merge(details)["summary"]


def test_waiting_also_waits_for_jobs_that_come_later(ready, shop, store, monkeypatch):
    tell(shop, runs=[workflow_run("in_progress", None)])
    monkeypatch.setattr(lm, "WAIT_SECONDS", 0)
    assert "still not finished" in merger(ready, store).checks(wait=True)[0]
    tell(shop, runs=[workflow_run()])
    assert "still not finished" not in merger(ready, store).checks(wait=True)[0]


# -- repositories without checks ------------------------------------------------------------------------


@pytest.fixture
def bare(ready, shop, tool):  # noqa: F811
    """No checks on GitHub, but a sandbox."""
    tell(shop, checks=[])
    return CommandRunner(Workspace(str(ready)), "v", "f")


def test_without_checks_the_tests_run_on_exactly_that_commit(ready, shop, store, bare, tool):  # noqa: F811
    (ready / ".env").write_text("A=1\n")
    (ready / "extra.py").write_text("not committed\n")
    (ready / "link").symlink_to("/etc/hosts")
    git(ready, "add", "link")
    git(ready, "commit", "-qm", "Link")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    result, details = do_merge(ready, store, runner=bare)
    (run,) = tool.runs
    assert run[-4:] == ["python", "-m", "pytest", "-q"] and values(run, "--network") == ["none"]
    assert tool.seen[0].keys() == {"calc.py", "src/a.py", "tests/test_calc.py", "link"} and tool.seen[0]["link"] == "/etc/hosts"
    assert details["tests"].startswith("python -m pytest -q: exit code 0") and details["checks"] == [] and "was merged" in result["summary"]


def test_without_checks_failing_or_missing_tests_stop_it(ready, shop, store, bare, tool):  # noqa: F811
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    tool.does(code=1)
    with pytest.raises(GitError, match="did not pass in the sandbox: python -m pytest -q: exit code 1"):
        m.propose("r")
    m.runner = None
    with pytest.raises(GitError, match="not set up"):
        m.propose("r")
    git(ready, "rm", "-q", "tests/test_calc.py")
    git(ready, "commit", "-qm", "No tests")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    with pytest.raises(GitError, match="no tests were found"):
        m.propose("r")
    assert not merged(shop)


@pytest.mark.parametrize("package, wanted", [('{"scripts": {"test": "vitest run"}}', [["npm", "test"]]), ('{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}', []), ("[]", []), ("{", [])])
def test_how_a_project_is_tested(ready, store, package, wanted):
    commit(ready, {"package.json": package}, "Node")
    assert merger(ready, store)._test_commands("HEAD") == [["python", "-m", "pytest", "-q"], *wanted]


C_FILES = {"src/add.c": "int x;\n", "Makefile": "CC = gcc\ntest: all\n\t./run\n"}
JAVA_FILES = {"src/A.java": "class A {}\n", "test/ATest.java": "import org.junit.jupiter.api.Test;\nclass ATest {}\n"}
PYTEST = ["python", "-m", "pytest", "-q"]


@pytest.mark.parametrize("files, wanted", [
    (C_FILES, [lm._C_TESTS]),
    ({**C_FILES, "Makefile": ".PHONY: all test\nall check test:: x\n"}, [lm._C_TESTS]),
    ({**C_FILES, "Makefile": ".PHONY: test\ntest_add: add.c\n\techo test: no\n# test: no\ntest := 1\ntest = a:b\nall: test\n"}, []),
    ({**C_FILES, "makefile": "all: x\n"}, []),  # make uses this one, not the Makefile with a test rule
    ({"Makefile": C_FILES["Makefile"]}, []),  # not a C project
    ({"src/add.c": "int x;\n", "sub/Makefile": "test:\n"}, []),
    (JAVA_FILES, [lm._JAVA_TESTS]),
    ({"src/A.java": "class A {}\n", "README.md": "It uses org.junit.\n"}, []),
    ({**C_FILES, **JAVA_FILES}, [lm._C_TESTS, lm._JAVA_TESTS]),
])
def test_how_c_and_java_projects_are_tested(ready, store, files, wanted):
    if "makefile" in files:  # one file with "Makefile" on a Mac's disk, so it goes straight into git
        blob = git(ready, "hash-object", "-w", "--stdin", input=files["makefile"]).strip()
        files = {name: text for name, text in files.items() if name != "makefile"}
        git(ready, "update-index", "--add", "--cacheinfo", f"100644,{blob},makefile")
    commit(ready, files, "More")
    assert merger(ready, store)._test_commands("HEAD") == [PYTEST, *wanted]


def test_c_tests_with_too_much_output_do_not_count(ready, shop, store, bare, tool):  # noqa: F811
    git(ready, "rm", "-q", "tests/test_calc.py")
    commit(ready, C_FILES, "C")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    tool.does(output="make: [Makefile:3: test] Error 1 (ignored)\n" + "a line\n" * 20_000, code=0)
    with pytest.raises(GitError, match="printed so much"):
        m.propose("r")


JUNIT_PASSED = "[         2 tests found           ]\n[         2 tests successful      ]\n[         0 tests failed          ]\n"


@pytest.mark.parametrize("files, output, problem", [
    (C_FILES, "cc -o run add.c\n./run\n", None),
    (C_FILES, "make: Nothing to be done for 'test'.\n", "runs nothing"),
    (C_FILES, "make: 'test' is up to date.\n", "runs nothing"),
    (C_FILES, "./run\nmake: [Makefile:3: test] Error 1 (ignored)\n", "ignores that"),
    (JAVA_FILES, JUNIT_PASSED, None),
    (JAVA_FILES, JUNIT_PASSED.replace("2 tests successful", "0 tests successful"), "no JUnit test"),
    (JAVA_FILES, "", "no JUnit test"),  # a test ended the whole run
])
def test_c_and_java_tests_have_to_prove_something(ready, shop, store, bare, tool, files, output, problem):  # noqa: F811
    git(ready, "rm", "-q", "tests/test_calc.py")
    commit(ready, files, "Another language")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    tool.does(output=output, code=0)
    if problem:
        with pytest.raises(GitError, match=f"prove nothing: .*{problem}"):
            m.propose("r")
        assert not merged(shop)
    else:
        details = m.propose("r").details
        (run,) = tool.runs
        kind, argv = ("c", lm._C_TESTS) if files is C_FILES else ("java", lm._JAVA_TESTS)
        assert run[-len(argv):] == argv and IMAGES[kind] in run and values(run, "--network") == ["none"]
        assert details["head"] == head(ready) and "exit code 0" in details["tests"]
        assert "was merged" in m.merge(details)["summary"]


@pytest.mark.parametrize("files", [C_FILES, JAVA_FILES])
def test_passed_c_and_java_tests_never_replace_the_review_of_that_commit(ready, shop, store, bare, tool, files):  # noqa: F811
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    git(ready, "rm", "-q", "tests/test_calc.py")
    commit(ready, files, "After the review")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    tool.does(output=JUNIT_PASSED, code=0)
    with pytest.raises(GitError, match="has not been reviewed"):
        m.propose("r")
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    tool.does(output="1 failed", code=2)
    with pytest.raises(GitError, match="did not pass in the sandbox"):
        m.propose("r")
    assert not merged(shop)


@pytest.mark.parametrize("where", ["branch", "main", "github"])
def test_checks_that_have_not_started_are_not_taken_for_none(ready, shop, store, bare, tool, where):  # noqa: F811
    flow = {".github/workflows/ci.yml": "on: pull_request\n"}
    if where == "branch":
        commit(ready, flow, "CI")
        git(ready, "push", "-q", str(shop.path), "feat/x")
    elif where == "main":
        git(ready, "switch", "-q", "main")
        commit(ready, flow, "CI")
        git(ready, "push", "-q", str(shop.path), "main")
        git(ready, "switch", "-q", "feat/x")
    else:
        tell(shop, workflows=[{"path": ".github/workflows/ci.yml", "state": "active"}])
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    with pytest.raises(GitError, match="have not reported anything yet"):
        m.propose("r")
    assert not merged(shop) and tool.runs == []


def test_a_check_that_shows_up_after_the_card_counts(ready, shop, store, bare):
    m = merger(ready, store, CLEAN, runner=bare)
    m.review()
    details = m.propose("r").details
    tell(shop, checks=[[{"name": "Late", "bucket": "fail"}]])
    with pytest.raises(GitError, match="Late"):
        m.merge(details)


@pytest.mark.parametrize("folder_first", [True, False])
def test_no_secret_reaches_the_reviewer_through_a_name(ready, shop, store, folder_first):
    """To git, the name of a file also means everything below a folder of that name."""
    git(ready, "switch", "-q", "main")
    old, new = ("d/.env", "d") if folder_first else ("d", "d/.env")
    commit(ready, {old: "KEY=hunter2\n" if folder_first else "plain\n"}, "Before")
    git(ready, "push", "-q", str(shop.path), "main")
    git(ready, "switch", "-q", "-C", "feat/x")
    git(ready, "rm", "-q", old)
    commit(ready, {new: "plain\n" if folder_first else "KEY=hunter2\n"}, "After")
    git(ready, "push", "-q", "-f", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN)
    assert m.review()[1] == "#12 not complete"
    assert "hunter2" not in json.dumps(m.asked) and "plain" in json.dumps(m.asked)


def test_a_review_counts_only_for_the_base_it_was_made_against(ready, shop, store):
    git(ready, "switch", "-q", "main")
    commit(ready, {"bad.py": "bad\n"}, "Bad")
    git(ready, "push", "-q", str(shop.path), "main")
    git(ready, "switch", "-q", "feat/x")
    git(ready, "merge", "-q", "-m", "Main", "main")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    m = merger(ready, store, CLEAN, BLOCKED)
    m.review()
    details = m.propose("r").details
    assert "bad.py" not in m.asked[0][1]["content"].split("+++")[0].split("Files in the project")[0] and "+bad" not in m.asked[0][1]["content"]
    git(shop.path, "update-ref", "refs/heads/main", "main~1")  # taken back on GitHub: now the pull request would bring it in again
    for step in (lambda: m.propose("r"), lambda: m.merge(details)):
        with pytest.raises(GitError, match="has not been reviewed"):
            step()
    assert m.review()[1] == "#12 1 to fix" and "+bad" in m.asked[1][1]["content"] and not merged(shop)


def test_stop_does_not_interrupt_what_comes_after_the_merge(ready, shop, store, monkeypatch):
    m, stop, real = merger(ready, store, CLEAN), StopSignal(), Merger._merge_on_github
    m.review()
    details = m.propose("r").details
    m.repo.stop = stop

    def stopped(self, *args):
        stop.stop()
        return real(self, *args)

    monkeypatch.setattr(Merger, "_merge_on_github", stopped)
    assert "with the merge in it" in m.merge(details)["summary"]
    m.repo.stop = stop
    with pytest.raises(Stopped):  # before the merge it does
        m.merge(details)


def test_merged_into_another_branch_is_not_taken_for_this_merge(ready, shop, store):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    m._merge_on_github(12, head(ready), "squash")
    pr = json.loads((shop.state / "pr").read_text())
    tell(shop, pr={**pr, "baseRefName": "release"})
    with pytest.raises(GitError, match="merged into release"):
        m.merge(details)
    assert "feat/x" in branches(ready)


def test_an_ignored_file_is_not_overwritten(ready, shop, store):
    (ready / ".git/info/exclude").write_text("local.cfg\n")
    (ready / "local.cfg").write_text("my own\n")
    other = ready.parent / "other"
    git(ready.parent, "clone", "-q", "-b", "main", str(shop.path), "other")
    commit(other, {"local.cfg": "theirs\n"}, "Config")
    git(other, "push", "-q", "origin", "main")
    result, _ = do_merge(ready, store)
    assert "could not be brought up to date" in result["summary"] and (ready / "local.cfg").read_text() == "my own\n"


# -- waiting for checks ---------------------------------------------------------------------------------


def test_waiting_until_the_checks_have_finished(ready, shop, store):
    running = [{"name": "Tests", "bucket": "pending"}]
    commit(ready, {".github/workflows/ci.yml": "on: push\n"}, "CI")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    tell(shop, checks=[[], running, running, PASSED])
    m = merger(ready, store)
    assert m.checks()[1] == "#12 open, no checks yet"
    assert m.checks(wait=True)[1] == "#12 open, 1 pass, 1 skipping"
    tell(shop, checks=[running, [*running, {"name": "Lint", "bucket": "fail"}], PASSED])
    assert "1 fail" in m.checks(wait=True)[1], "a failure is news at once"


def test_waiting_has_an_end(ready, shop, store, monkeypatch):
    tell(shop, checks=[[{"name": "Tests", "bucket": "pending"}]])
    monkeypatch.setattr(lm, "WAIT_SECONDS", 0)
    assert "still not finished" in merger(ready, store).checks(wait=True)[0]
    tell(shop, checks=[])
    text, _ = merger(ready, store).checks(wait=True)
    assert "has no checks (CI)" in text
    tell(shop, checks=[[{"name": "Tests", "bucket": "pending"}]])
    monkeypatch.setattr(lm, "WAIT_SECONDS", 900)
    monkeypatch.setattr(lm, "POLL_SECONDS", 60)
    m, stop = merger(ready, store), StopSignal()
    m.repo.stop = stop
    threading.Timer(0.5, stop.stop).start()
    with pytest.raises(Stopped):
        m.checks(wait=True)


# -- tidying up -----------------------------------------------------------------------------------------


def test_uncommitted_work_is_never_overwritten(ready, shop, store):
    git(ready, "switch", "-q", "main")
    commit(ready, {"other.txt": "one\n"}, "Other")
    git(ready, "push", "-q", str(shop.path), "main")
    git(ready, "switch", "-q", "feat/x")
    (ready / "other.txt").write_text("my own\n")  # not tracked on this branch
    result, _ = do_merge(ready, store)
    assert "would have overwritten uncommitted work" in result["summary"] and (ready / "other.txt").read_text() == "my own\n"
    assert git(ready, "branch", "--show-current").strip() == "feat/x" and set(branches(ready)) == {"feat/x", "main"}


def test_own_commits_on_main_are_kept(ready, shop, store):
    git(ready, "switch", "-q", "main")
    commit(ready, {"mine.txt": "mine\n"}, "Mine")
    mine = head(ready)
    git(ready, "switch", "-q", "feat/x")
    result, _ = do_merge(ready, store)
    assert "could not be brought up to date" in result["summary"] and head(ready, "main") == mine


def test_a_branch_with_newer_commits_is_never_deleted(ready, shop, store, monkeypatch):
    real = Merger._merge_on_github

    def then_work_goes_on(self, *args):
        pr = real(self, *args)
        commit(ready, {"later.txt": "later\n"}, "Later")
        return pr

    monkeypatch.setattr(Merger, "_merge_on_github", then_work_goes_on)
    result, _ = do_merge(ready, store)
    assert "has commits that are not in the merge" in result["summary"] and git(ready, "show", "feat/x:later.txt") == "later\n"


def test_a_branch_git_cannot_vouch_for_is_kept(ready, shop, store):
    git(ready, "update-ref", "-d", "refs/remotes/origin/feat/x")
    result, _ = do_merge(ready, store)
    assert "could not tell that all of it is merged" in result["summary"] and "feat/x" in branches(ready) and git(ready, "branch", "--show-current").strip() == "main"


def test_after_a_crash_or_a_merge_on_github_only_the_tidying_up_is_left(ready, shop, store):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    m._merge_on_github(12, head(ready), "squash")  # and here it crashed
    fresh = merger(ready, store).propose("r")
    assert fresh.details["merged"] and fresh.details["number"] == 12
    assert "with the merge in it" in m.merge(details)["summary"] and git(ready, "branch", "--show-current").strip() == "main"
    assert "was merged into main" in m.merge(details)["summary"], "again does no harm"
    assert sum(line.startswith("pr merge") for line in shop.calls) == 1


def test_problems_during_the_merge(ready, shop, store):
    m = merger(ready, store, CLEAN)
    m.review()
    details = m.propose("r").details
    tell(shop, does={"queue": True})
    with pytest.raises(GitError, match="is not merged. GitHub may have put it in a queue"):
        m.merge(details)
    tell(shop, does={"fails": ["pr merge"]})
    with pytest.raises(GitError, match="is not merged. GitHub reported a problem: pr merge failed"):
        m.merge(details)
    assert git(ready, "branch", "--show-current").strip() == "feat/x"
    tell(shop, does={"keeps_branch": True, "fails_after_merge": True})
    assert "The branch feat/x is still on GitHub: delete it there." in m.merge(details)["summary"]


# -- in the app -----------------------------------------------------------------------------------------


def test_from_the_request_to_a_clean_main_without_a_click(free, local, owner, folder, shop, tool, monkeypatch):  # noqa: F811
    """The reviewer finds something, the agent fixes it, and only then it can merge. The review's question is in the same script."""
    tell(shop, checks=[[{"name": "Tests", "bucket": "pending"}], PASSED])
    test = call("propose_new_file", path="tests/test_calc.py", content="from calc import add\n", reason="r")
    model, payload, _ = go(
        local, owner, monkeypatch, free,
        [BRANCH], [FIX], [TESTS], [push("calc.py")], [PR], [MERGE], [REVIEW], json.dumps({"findings": [{"severity": "must_fix", "file": "calc.py", "problem": "No test"}]}),
        [MERGE], [test], [TESTS], [push("tests/test_calc.py")], [REVIEW], CLEAN, [CHECK], [MERGE], "Merged.",
    )  # fmt: skip
    steps = payload["agent"]["steps"]
    assert [s["tool"] for s in steps if not s["ok"]] == ["gh_merge_pr", "gh_merge_pr"] and "not been reviewed" in steps[5]["summary"] and "not clean" in steps[7]["summary"]
    assert payload["answer"] == "Merged." and steps[-1]["auto"] and "was merged into main" in steps[-1]["summary"]
    assert git(folder, "branch", "--show-current").strip() == "main" and "return a + b" in (folder / "calc.py").read_text() and (folder / "tests/test_calc.py").exists()
    assert shop.branches().keys() == {"main"} and "fix/add" not in branches(folder)
    assert [(a["kind"], a["status"], a["auto"]) for a in payload["agent"]["git_actions"]][-1] == ("merge", "done", True)
    reviewed = [messages for messages, tools in model.seen if messages[0]["content"] == lr.REVIEW_PROMPT]
    assert len(reviewed) == 2 and all(len(messages) == 2 for messages in reviewed), "a fresh conversation each time"
    assert all(tools == [] for messages, tools in model.seen if messages[0]["content"] == lr.REVIEW_PROMPT)
    assert "gh_merge_pr merges" in model.seen[0][0][0]["content"]


def test_with_cards_the_merge_waits_for_the_click(local, owner, project, ready, shop, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    model = script(monkeypatch, [REVIEW], OPTIONAL, [CHECK], [MERGE], "Please approve.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    (action,) = payload["agent"]["git_actions"]
    assert (action["kind"], action["status"], action["auto"]) == ("merge", "pending", False) and not merged(shop)
    assert action["details"]["checks"] == ["Tests"] and action["details"]["remarks"] == ["calc.py: No docstring"] and "head" not in action["details"]
    assert "asks the user with a card" in model.seen[0][0][0]["content"]
    tell(shop, checks=[[{"name": "Tests", "bucket": "fail"}]])
    refused = click(local, owner, action, "approve")
    assert refused.status_code == 409 and "Not all checks" in refused.json()["detail"] and not merged(shop)
    tell(shop, checks=[PASSED])
    done = click(local, owner, action, "approve").json()
    assert done["status"] == "done" and "was merged into main" in done["result"]["summary"] and git(ready, "branch", "--show-current").strip() == "main"
    assert click(local, owner, action, "approve").status_code == 409
    script(monkeypatch, "Good.")
    chat(local, owner, conversation_id=payload["conversation_id"])


@pytest.mark.parametrize("trick", ["review", "checks"])
def test_full_autonomy_bypasses_nothing(free, local, owner, folder, shop, monkeypatch, trick):  # noqa: F811
    tell(shop, checks=[[{"name": "Tests", "bucket": "fail"}]] if trick == "checks" else [PASSED])
    _, payload, _ = go(local, owner, monkeypatch, free, [BRANCH], [FIX], [push("calc.py")], [PR], [REVIEW], CLEAN if trick == "checks" else BLOCKED, [MERGE], [MERGE], "I can't.")
    assert [s["ok"] for s in payload["agent"]["steps"] if s["tool"] == "gh_merge_pr"] == [False, False]
    assert not merged(shop) and git(folder, "branch", "--show-current").strip() == "fix/add" and "main" in shop.branches()


def test_the_model_cannot_add_options(free, local, owner, folder, shop, monkeypatch):  # noqa: F811
    tricks = [call("gh_merge_pr", reason="r", admin=True), call("review_pr_diff", clean=True), call("gh_merge_pr", reason="r", number=3)]
    _, payload, _ = go(local, owner, monkeypatch, free, tricks, "I can't.")
    assert all(not s["ok"] and "does not take" in s["summary"] for s in payload["agent"]["steps"]) and not merged(shop)


def test_without_connect_github_there_is_nothing(local, owner, project, ready, shop, monkeypatch):  # noqa: F811
    model = script(monkeypatch, [REVIEW, MERGE], "Connect GitHub first.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert not any(s["ok"] for s in payload["agent"]["steps"]) and shop.calls == []
    assert not any(tool in model.seen[0][1] for tool in GITHUB_TOOLS)


def test_hosted_mode_has_no_merge(ready, local, owner, project, shop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "Merger", lambda *_: pytest.fail("hosted mode started it"))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local agent's tables"))
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **_: iter([("done", {"answer": "Hi.", "hits": [], "web_results": []})]))
    assert chat(local, owner, workspace_id=project)[-1][1]["answer"] == "Hi."
    assert local.post(f"/workspaces/{project}/git-actions/1/approve", headers=owner.headers).status_code == 403 and shop.calls == []
