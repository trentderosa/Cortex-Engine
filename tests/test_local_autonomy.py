"""Full Autonomy: the agent works without cards, and everything that is never allowed stays that way. Real git, no network."""
import gc
import json
import threading
import time
from dataclasses import replace

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from cortex_engine import api
from cortex_engine.core import local_actions, local_agent
from cortex_engine.core.local_actions import Autopilot
from cortex_engine.core.local_github import GitHub
from cortex_engine.core.local_workspace import WorkspaceError
from tests.test_local_agent import BUGGY, EDIT, User, call, chat, decide, local, owner, script, stop_url  # noqa: F401
from tests.test_local_git import commit, git
from tests.test_local_github import NAME, TOKEN, folder, github, head, pytestmark  # noqa: F401
from tests.test_local_github_app import connect, project  # noqa: F401
from tests.test_sandbox import set_up, tool, values  # noqa: F401

FIXED = BUGGY.replace("-", "+")
FIX = call("propose_file_edit", **EDIT)
BRANCH = {"function": {"name": "git_create_branch", "arguments": {"name": "fix/add", "reason": "For the fix."}}}
PR = call("gh_open_pr", title="Fix add", body="It subtracted.", reason="Ready.")
TESTS = call("run_command", argv=["pytest", "-q"], reason="See if it works.")


def push(*files, message="Fix add"):
    return call("git_commit_and_push", files=list(files), message=message, reason="It subtracted.")


def switch(local, user, project, on=True, **headers):  # noqa: F811
    return local.put(f"/workspaces/{project}/autonomy", json={"on": on}, headers={**user.headers, **headers})


@pytest.fixture
def free(tool, local, owner, project):  # noqa: F811
    """A project with a sandbox, GitHub and Full Autonomy."""
    set_up(local, owner, f"/workspaces/{project}/sandbox")
    connect(local, owner, project)
    assert switch(local, owner, project).json()["local_folder"]["autonomy"] is True
    for name in ("calls", "seen"):
        (tool.folder / name).unlink()
    return project


def go(local, owner, monkeypatch, project, *replies, **body):  # noqa: F811
    model = script(monkeypatch, *replies)
    events = chat(local, owner, **(body or {"workspace_id": project}))
    return model, events[-1][1], events


def test_the_whole_way_without_a_click(free, local, owner, folder, github, tool, monkeypatch):  # noqa: F811
    model, payload, events = go(local, owner, monkeypatch, free, [BRANCH], [FIX], [TESTS], [push("calc.py")], [PR], "Fixed, tested, and opened a pull request.")
    assert payload["answer"].startswith("Fixed") and all(s["ok"] for s in payload["agent"]["steps"])
    assert (folder / "calc.py").read_text() == FIXED and git(folder, "branch", "--show-current").strip() == "fix/add"
    assert github.branches()["fix/add"] == head(folder) and git(folder, "show", "fix/add:calc.py") == FIXED
    assert github.branches()["main"] != head(folder), "main is as it was"
    (run,) = tool.runs
    assert run[-2:] == ["pytest", "-q"] and values(run, "--network") == ["none"] and tool.seen[0]["calc.py"] == FIXED

    work = payload["agent"]
    assert [(c["status"], c["auto"], c["can_undo"]) for c in work["changes"]] == [("applied", True, True)]
    assert [(a["kind"], a["status"], a["auto"]) for a in work["git_actions"]] == [("branch", "done", True), ("commit", "done", True), ("pr", "done", True)]
    assert work["git_actions"][2]["result"]["url"] == f"https://github.com/{NAME}/pull/12" and work["commands"][0]["status"] == "done"
    assert [s["summary"] for s in work["steps"]] == [
        "You are on the new branch fix/add, made from the latest main.", "edit applied", "exit code 0, " + work["steps"][2]["summary"].split(", ")[1],
        f"Commit {head(folder)[:9]} was pushed to fix/add.", f"Pull request #12 is open. https://github.com/{NAME}/pull/12",
    ]  # fmt: skip
    assert [kind for kind, _ in events].count("step") == 5, "each step is shown as it happens"
    messages = local.get(f"/conversations/{payload['conversation_id']}", headers=owner.headers).json()["messages"]
    assert messages[-1]["agent"] == work and len(messages) == 2 and api._local_store().list_runs(payload["conversation_id"]) == []

    system, tools = model.seen[0][0][0]["content"], json.dumps(model.seen[0][1])
    assert "Full Autonomy" in system and "waiting for approval" not in system and "80 tool calls" in system
    assert "must approve" not in tools and "Ask the user" not in tools and "with_proposed_changes" not in tools


def test_an_automatic_edit_can_be_undone(free, local, owner, folder, monkeypatch):  # noqa: F811
    new = call("propose_new_file", path="docs/a.md", content="a\n", reason="r")
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX, new], "Done.")
    edited, made = payload["agent"]["changes"]
    assert (folder / "docs/a.md").read_text() == "a\n"
    assert [decide(local, owner, c, "undo").json()["status"] for c in (edited, made)] == ["undone"] * 2
    assert (folder / "calc.py").read_text() == BUGGY and not (folder / "docs").exists()


def test_it_is_off_until_switched_on_and_off_again_at_once(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    switch(local, owner, free, False)
    model, payload, _ = go(local, owner, monkeypatch, free, [FIX], [TESTS], "Please approve.")
    assert payload["agent"]["changes"][0]["status"] == payload["agent"]["commands"][0]["status"] == "pending"
    assert (folder / "calc.py").read_text() == BUGGY and "Full Autonomy" not in model.seen[0][0][0]["content"]

    switch(local, owner, free)

    def switched_off():
        switch(local, owner, free, False)
        return [BRANCH]

    _, payload, _ = go(local, owner, monkeypatch, free, [call("propose_new_file", path="a.md", content="a\n", reason="r")], switched_off, "Please approve the branch.")
    assert payload["agent"]["changes"][0]["status"] == "applied" and payload["agent"]["git_actions"][0]["status"] == "pending"
    assert git(folder, "branch", "--show-current").strip() == "feat/x"


def test_it_belongs_to_one_project_and_folder(free, local, owner, folder, tmp_path, monkeypatch):  # noqa: F811
    other = local.post("/workspaces", json={"name": "Other"}, headers=owner.headers).json()["id"]
    assert switch(local, owner, other).status_code == 409, "no folder yet"
    local.put(f"/workspaces/{other}/local-folder", json={"path": str(folder)}, headers=owner.headers)
    _, payload, _ = go(local, owner, monkeypatch, other, [FIX], "Please approve.")
    assert payload["agent"]["changes"][0]["status"] == "pending"

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    url = f"/workspaces/{free}/local-folder"
    assert local.put(url, json={"path": str(folder)}, headers=owner.headers).json()["local_folder"]["autonomy"] is True, "the same folder"
    assert local.put(url, json={"path": str(elsewhere)}, headers=owner.headers).json()["local_folder"]["autonomy"] is False
    assert local.put(url, json={"path": str(folder)}, headers=owner.headers).json()["local_folder"]["autonomy"] is False, "not again by itself"
    switch(local, owner, free)
    local.delete(url, headers=owner.headers)
    assert api._local_store().get_autonomy(free, str(folder)) is False


def test_a_folder_changed_during_the_turn_is_left_alone(free, local, owner, folder, tmp_path, monkeypatch):  # noqa: F811
    def detached():
        local.delete(f"/workspaces/{free}/local-folder", headers=owner.headers)
        return [FIX]

    _, payload, _ = go(local, owner, monkeypatch, free, detached, "Hm.")
    assert payload["agent"]["changes"][0]["status"] == "pending" and (folder / "calc.py").read_text() == BUGGY


# -- what is never allowed ------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [".env", "src/.env.local", ".git/config", ".git/hooks/post-commit", "../outside.py", "/tmp/outside.py", "id_rsa", "link/x.py"])
def test_no_file_outside_the_folder_and_no_secret(free, local, owner, folder, tmp_path, monkeypatch, path):  # noqa: F811
    (tmp_path / "away").mkdir()
    (folder / "link").symlink_to(tmp_path / "away")
    (folder / ".env").write_text("SECRET=hunter2\n")
    before = git(folder, "config", "--list", "--local")
    new = call("propose_new_file", path=path, content="x\n", reason="r")
    edit = call("propose_file_edit", path=path, old_text="hunter2", new_text="x", reason="r")
    model, payload, _ = go(local, owner, monkeypatch, free, [new, edit, call("read_file", path=path)], "I can't.")
    assert not any(s["ok"] for s in payload["agent"]["steps"]) and payload["agent"]["changes"] == []
    assert (folder / ".env").read_text() == "SECRET=hunter2\n" and git(folder, "config", "--list", "--local") == before
    assert not list((tmp_path / "away").iterdir()) and not (tmp_path / "outside.py").exists() and "hunter2" not in json.dumps(model.results)


@pytest.mark.parametrize("name", ["main", "master", "Main", "refs/heads/main", "HEAD", "--force", "x:main", "+x"])
def test_no_branch_that_is_protected_or_an_option(free, local, owner, folder, github, monkeypatch, name):  # noqa: F811
    before = github.branches()
    _, payload, _ = go(local, owner, monkeypatch, free, [{"function": {"name": "git_create_branch", "arguments": {"name": name, "reason": "r"}}}], "No.")
    assert not payload["agent"]["steps"][0]["ok"] and payload["agent"]["git_actions"] == [] and github.branches() == before


@pytest.mark.parametrize("branch", ["main", "trunk"])
def test_nothing_is_committed_or_pushed_to_the_main_branch(free, local, owner, folder, github, monkeypatch, branch):  # noqa: F811
    if branch == "trunk":  # the main branch of this repository on GitHub has another name
        git(github.path, "branch", "trunk", "main")
        github.describe(defaultBranchRef={"name": "trunk"})
        git(folder, "switch", "-q", "-c", "trunk")
    else:
        git(folder, "switch", "-q", "main")
    before, at = github.branches(), head(folder)
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], [push("calc.py")], [PR], "No.")
    assert [s["ok"] for s in payload["agent"]["steps"]] == [True, False, False] and "protected branch" in payload["agent"]["steps"][1]["summary"]
    assert github.branches() == before and head(folder) == at


def test_no_secret_is_pushed(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    (folder / ".env").write_text("A=1\n")
    (folder / "app.sqlite").write_text("x")
    before, at = github.branches(), head(folder)
    leak = call("propose_new_file", path="config.py", content=f'KEY = "{TOKEN}"\n', reason="r")
    calls = [push(".env"), push("app.sqlite"), push("config.py"), push("calc.py", message=f"Use {TOKEN}")]
    model, payload, _ = go(local, owner, monkeypatch, free, [leak, FIX], calls, "No.")
    assert [s["ok"] for s in payload["agent"]["steps"]] == [True, True] + [False] * 4 and payload["agent"]["git_actions"] == []
    assert github.branches() == before and head(folder) == at and TOKEN not in json.dumps(payload["agent"]["steps"])


def test_a_secret_in_an_earlier_commit_stops_the_push(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    commit(folder, {"old.py": f"K = '{TOKEN}'\n"}, "Oops")
    commit(folder, {"old.py": "K = ''\n"}, "Removed")
    before = github.branches()
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], [push("calc.py")], "No.")
    assert not payload["agent"]["steps"][1]["ok"] and "earlier commit" in payload["agent"]["steps"][1]["summary"] and github.branches() == before


def test_commits_on_github_are_never_replaced(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    commit(folder, {"a.py": "theirs\n"}, "Theirs")
    git(folder, "push", "-q", str(github.path), "HEAD:refs/heads/feat/x")
    git(folder, "reset", "-q", "--hard", "HEAD~1")
    before = github.branches()
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], [push("calc.py")], "It was refused.")
    assert github.branches() == before and not payload["agent"]["steps"][1]["ok"]
    (action,) = payload["agent"]["git_actions"]  # the commit exists here, so the user gets to decide
    assert action["status"] == "pending" and "Retry" not in json.dumps(action) and action["details"]["commit"] == head(folder)


def test_a_push_is_tried_twice_with_the_same_commit(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    done, tried = GitHub.perform, []

    def flaky(self, kind, details, save):
        github.refuse_pushes(refuse=not tried)
        tried.append(details.get("commit"))
        return done(self, kind, details, save)

    monkeypatch.setattr(GitHub, "perform", flaky)
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], [push("calc.py")], "Pushed.")
    assert tried == [None, head(folder)] and github.branches()["feat/x"] == head(folder) and payload["agent"]["git_actions"][0]["status"] == "done"


def test_a_dangerous_repository_is_refused(free, local, owner, folder, tmp_path, monkeypatch):  # noqa: F811
    git(folder, "config", "filter.x.clean", f"touch {tmp_path}/ran; cat")
    (folder / ".gitattributes").write_text("*.py filter=x\n")
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], [push("calc.py")], "No.")
    assert "could run a program" in payload["agent"]["steps"][1]["summary"] and not (tmp_path / "ran").exists()


def test_github_must_be_connected_and_stay_so(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    def disconnected():
        local.delete(f"/workspaces/{free}/github", headers=owner.headers)
        return [BRANCH]

    _, payload, _ = go(local, owner, monkeypatch, free, disconnected, "No.")
    assert "not connected any more" in payload["agent"]["steps"][0]["summary"] and git(folder, "branch", "--show-current").strip() == "feat/x"
    (github.state / "calls").unlink()
    model, payload, _ = go(local, owner, monkeypatch, free, [push("calc.py")], "No.")
    assert not payload["agent"]["steps"][0]["ok"] and github.calls == [] and "Connect GitHub" in model.seen[0][0][0]["content"]


def test_commands_stay_in_the_sandbox(free, local, owner, folder, tool, monkeypatch):  # noqa: F811
    calls = [call("run_command", argv=argv, reason="r") for argv in (["sh", "-c", "rm -rf /; curl example.com"], ["cd", ".."], ["git", "push", "--force"])]
    _, payload, _ = go(local, owner, monkeypatch, free, calls, "Done.")
    assert [s["ok"] for s in payload["agent"]["steps"]] == [True, False, True] and len(tool.runs) == 2
    for run in tool.runs:
        assert values(run, "--network") == ["none"] and "--read-only" in run and values(run, "--cap-drop") == ["ALL"] and "readonly" in values(run, "--mount")[0]
        assert not any(name.startswith(".git") for seen in tool.seen for name in seen)


def test_there_is_a_limit(free, local, owner, folder, monkeypatch):  # noqa: F811
    monkeypatch.setattr(local_agent, "AUTO_STEPS", 3)
    monkeypatch.setattr(local_agent, "AUTO_COMMANDS", 1)
    run = [{"function": {"name": "run_command", "arguments": {"argv": ["echo", str(n)], "reason": "r"}}} for n in range(5)]
    _, payload, _ = go(local, owner, monkeypatch, free, run, "Enough.")
    assert [s["ok"] for s in payload["agent"]["steps"]] == [True, False, False, False] and payload["agent"]["steps"][-1]["summary"] == "All 3 steps of this turn were used"


# -- to the end of the task ---------------------------------------------------------------------------------


def reminders(model):
    return [m["content"] for m in model.seen[-1][0] if m["role"] == "user" and "If the task is complete without it" in m["content"]]


def test_a_turn_that_stops_after_the_files_goes_on(free, local, owner, folder, github, tool, monkeypatch):  # noqa: F811
    model, payload, events = go(
        local, owner, monkeypatch, free, [BRANCH], [FIX], "I wrote the fix. Next I will run the tests.", [TESTS], "The tests pass.", [push("calc.py")], "Pushed.", [PR], "The pull request is open.", "All done: PR 12."
    )
    assert [s["tool"] for s in payload["agent"]["steps"]] == ["git_create_branch", "propose_file_edit", "run_command", "git_commit_and_push", "gh_open_pr"]
    assert payload["answer"] == "All done: PR 12." and [("Compile and test" in r, "not committed" in r, "did not open" in r) for r in reminders(model)] == [(True, False, False), (False, True, False), (False, False, True), (False, False, False)]
    assert "review_pr_diff" in reminders(model)[-1]
    assert ("replace", {"answer": "All done: PR 12."}) in events, "the page shows only the last answer"


def test_each_step_is_reminded_of_only_once(free, local, owner, folder, monkeypatch):  # noqa: F811
    model, payload, _ = go(local, owner, monkeypatch, free, [FIX], "Fixed.", "Fixed, and you did not want tests.")
    assert payload["answer"] == "Fixed, and you did not want tests." and len(reminders(model)) == 1 and not model.replies


def test_a_question_to_the_user_stays_one(free, local, owner, folder, monkeypatch):  # noqa: F811
    model, payload, _ = go(local, owner, monkeypatch, free, [BRANCH], [FIX], "The tests need a key. **Shall I commit anyway?**")
    assert payload["answer"].endswith("anyway?**") and reminders(model) == []


def test_nothing_is_reminded_of_without_unfinished_work(free, local, owner, folder, monkeypatch):  # noqa: F811
    model, payload, _ = go(local, owner, monkeypatch, free, [call("read_file", path="calc.py")], "It subtracts.")
    assert payload["answer"] == "It subtracts." and reminders(model) == []


# -- Stop, crashes and other people ---------------------------------------------------------------------------


def test_stop_ends_it_before_the_next_step(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    def stopped():
        assert local.post(stop_url(free), headers=owner.headers).status_code == 200
        return [push("calc.py"), call("propose_new_file", path="b.py", content="b\n", reason="r")]

    before = github.branches()
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], stopped)
    assert payload["answer"].startswith("Stopped by you") and payload["agent"]["changes"][0]["status"] == "applied"
    assert payload["agent"]["git_actions"] == [] and github.branches() == before and not (folder / "b.py").exists()


def test_when_the_model_fails_what_was_done_is_still_saved(free, local, owner, folder, monkeypatch):  # noqa: F811
    _, payload, events = go(local, owner, monkeypatch, free, [FIX], api.LLMError("gone"), api.LLMError("gone"))
    assert events[-1][0] == "done" and payload["answer"].startswith("I had to stop") and payload["agent"]["changes"][0]["status"] == "applied"
    _, payload, events = go(local, owner, monkeypatch, free, [call("list_files")], api.LLMError("gone"), api.LLMError("gone"))
    assert events[-1][0] == "error", "nothing was done, so nothing needs to be kept"


@pytest.mark.parametrize("found_by", ["opening the chat", "the next message"])
def test_work_of_an_interrupted_turn_is_never_lost(free, local, owner, folder, monkeypatch, found_by):  # noqa: F811
    """The app stopped, or could not save the answer, after files had changed."""
    _, first, _ = go(local, owner, monkeypatch, free, "Hello.")
    talk, save = first["conversation_id"], api.storage.add_turn
    monkeypatch.setattr(api.storage, "add_turn", lambda *_, **__: 1 / 0)
    _, _, events = go(local, owner, monkeypatch, free, [FIX], [call("list_files")], "Fixed.", conversation_id=talk, message="Fix add")
    assert events[-1][0] == "error" and (folder / "calc.py").read_text() == FIXED
    monkeypatch.setattr(api.storage, "add_turn", save)
    if found_by == "the next message":
        model, _, _ = go(local, owner, monkeypatch, free, "Ok.", conversation_id=talk)
        assert "calc.py: approved and written" in model.seen[0][0][-1]["content"]
    for _ in range(2):
        messages = local.get(f"/conversations/{talk}", headers=owner.headers).json()["messages"]
        assert [m["content"] for m in messages[2:3]] == ["Fix add"] and messages[3]["content"].startswith("This answer was interrupted")
    assert [s["summary"] for s in messages[3]["agent"]["steps"]] == ["edit applied", messages[3]["agent"]["steps"][1]["summary"], "Interrupted"]
    assert decide(local, owner, messages[3]["agent"]["changes"][0], "undo").json()["status"] == "undone"


def test_closing_the_page_ends_the_turn_and_shows_its_work(free, local, owner, folder, monkeypatch):  # noqa: F811
    """With a real server: the test client reads every answer to its end."""
    rounds = []

    def chat_tools(messages, tools, *_, **__):
        rounds.append(1)
        if len(rounds) == 1:
            yield "calls", [FIX]
        while len(rounds) > 1:  # it would talk forever
            time.sleep(0.02)
            yield "content", "and "

    monkeypatch.setattr(api.llm, "chat_tools", chat_tools)
    server = uvicorn.Server(uvicorn.Config(api.app, port=0, log_config=None, lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    gc.disable()  # it must not depend on this
    try:
        until(lambda: server.started)
        address = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        with httpx.stream("POST", f"{address}/chat/stream", json={"message": "Fix add", "workspace_id": free}, headers=owner.headers, timeout=10) as answer:
            lines = answer.iter_lines()
            talk = json.loads(next(line for line in lines if line.startswith("data: "))[6:])["conversation_id"]
            next(line for line in lines if line == "event: token")
            assert len(Autopilot.interrupted_runs(api._local_store(), talk)) == 0
        until(lambda: not api._agent_runs and Autopilot.interrupted_runs(api._local_store(), talk))
    finally:
        gc.enable()
        server.should_exit = server.force_exit = True
        thread.join(10)
    messages = local.get(f"/conversations/{talk}", headers=owner.headers).json()["messages"]
    assert messages[-1]["content"].startswith("This answer was interrupted")
    (change,) = messages[-1]["agent"]["changes"]
    assert decide(local, owner, change, "undo").json()["status"] == "undone" and (folder / "calc.py").read_text() == BUGGY


def until(done, seconds=10):
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.02)


def test_an_insertion_is_not_made_twice(free, local, owner, folder, monkeypatch):  # noqa: F811
    insert = call("propose_file_edit", path="calc.py", old_text="def add(a, b):", new_text="def one():\n    return 1\n\n\ndef add(a, b):", reason="r")
    again = {"function": {"name": "propose_file_edit", "arguments": {**insert["function"]["arguments"], "reason": "Once more."}}}
    _, payload, _ = go(local, owner, monkeypatch, free, [insert], [again], "Done.")
    assert [s["ok"] for s in payload["agent"]["steps"]] == [True, False] and "already made" in payload["agent"]["steps"][1]["summary"]
    assert (folder / "calc.py").read_text().count("def one") == 1 and len(payload["agent"]["changes"]) == 1

    back = call("propose_file_edit", path="calc.py", old_text=insert["function"]["arguments"]["new_text"], new_text="def add(a, b):", reason="r")
    _, payload, _ = go(local, owner, monkeypatch, free, [back], [insert], "Done.")
    assert all(s["ok"] for s in payload["agent"]["steps"]) and (folder / "calc.py").read_text().count("def one") == 1


def test_older_proposals_are_not_in_what_it_tests(free, local, owner, folder, tool, monkeypatch):  # noqa: F811
    switch(local, owner, free, False)
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], "Please approve.")
    switch(local, owner, free)
    go(local, owner, monkeypatch, free, [TESTS], "Tested.", conversation_id=payload["conversation_id"])
    assert tool.seen[0]["calc.py"] == BUGGY == (folder / "calc.py").read_text()


def test_switching_it_off_while_a_push_is_being_prepared_leaves_a_card(free, local, owner, folder, github, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    propose, before = GitHub.propose, github.branches()

    def slow(*args):
        action = propose(*args)
        switch(local, owner, free, False)
        return action

    monkeypatch.setattr(GitHub, "propose", slow)
    _, payload, _ = go(local, owner, monkeypatch, free, [push("calc.py")], "Please approve.")
    (action,) = payload["agent"]["git_actions"]
    assert (action["status"], action["auto"]) == ("pending", False) and "auto" not in payload["agent"]["steps"][0] and github.branches() == before


def test_a_turn_that_is_running_is_not_taken_for_interrupted(free, local, owner, monkeypatch):  # noqa: F811
    _, first, _ = go(local, owner, monkeypatch, free, "Hello.")
    seen = []

    def look():
        seen.extend(local.get(f"/conversations/{first['conversation_id']}", headers=owner.headers).json()["messages"])
        return "Fixed."

    go(local, owner, monkeypatch, free, [FIX], look, conversation_id=first["conversation_id"])
    assert len(seen) == 2 and local_actions.Autopilot._live == set()


def test_a_change_that_can_not_be_written_leaves_nothing_behind(free, local, owner, folder, monkeypatch):  # noqa: F811
    def full(*_):
        raise WorkspaceError("The disk is full.")

    monkeypatch.setattr("cortex_engine.core.local_workspace.Workspace.write", full)
    _, payload, _ = go(local, owner, monkeypatch, free, [FIX], "It failed.")
    assert payload["agent"]["steps"][0]["summary"] == "The disk is full." and payload["agent"]["changes"] == [] and (folder / "calc.py").read_text() == BUGGY


def test_without_the_stream_there_is_no_stop_so_it_asks(free, local, owner, folder, monkeypatch):  # noqa: F811
    script(monkeypatch, [FIX], "Please approve.")
    assert chat(local, owner, False, workspace_id=free).json()["agent"]["changes"][0]["status"] == "pending" and (folder / "calc.py").read_text() == BUGGY


def test_only_the_owner_on_the_apps_own_page_can_switch_it(free, local, owner, monkeypatch):  # noqa: F811
    switch(local, owner, free, False)
    member = User(local)
    assert switch(local, member, free).status_code in (403, 404)
    local.post(f"/workspaces/{free}/invite", json={"email": member.email}, headers=owner.headers)
    assert switch(local, member, free).status_code == 403
    assert switch(local, owner, free, Origin="https://evil.example").status_code == 403
    assert switch(local, owner, free, Host="evil.example").status_code == 403
    with TestClient(api.app, base_url="http://127.0.0.1:8000", client=("192.168.1.9", 50000)) as other_computer:
        assert switch(other_computer, owner, free).status_code == 403
    assert local.get(f"/workspaces/{free}", headers=owner.headers).json()["local_folder"]["autonomy"] is False


def test_hosted_mode_has_none_of_it(free, local, owner, folder, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local agent's tables"))
    monkeypatch.setattr(api, "Autopilot", lambda *_: pytest.fail("hosted mode started it"))
    assert switch(local, owner, free).status_code == 403 and "local_folder" not in local.get(f"/workspaces/{free}", headers=owner.headers).json()
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **_: iter([("done", {"answer": "Hi.", "hits": [], "web_results": []})]))
    assert chat(local, owner, workspace_id=free)[-1][1]["answer"] == "Hi." and (folder / "calc.py").read_text() == BUGGY
