"""Pre-Audit and the workers that do large tasks one after the other. Real git, a stand-in for GitHub and the sandbox, a scripted model. No network."""
import json
import threading
from dataclasses import replace

import pytest

from gpt_project import api
from gpt_project.core import local_agent, local_workers
from gpt_project.core import local_review as lr
from gpt_project.core.llm_wrapper import LLMUnavailable
from gpt_project.core.local_store import LocalStore
from gpt_project.core.local_workers import audit, level
from gpt_project.core.stop_signal import StopSignal
from tests.test_local_agent import BUGGY, Script, User, call, chat, local, owner, script, stop_url  # noqa: F401
from tests.test_local_autonomy import BRANCH, FIX, FIXED, PR, TESTS, free, push  # noqa: F401
from tests.test_local_git import git
from tests.test_local_github import folder, github, pytestmark  # noqa: F401
from tests.test_local_github_app import click, connect, project  # noqa: F401
from tests.test_local_merge import BLOCKED, CLEAN, PASSED, branches, merged, shop, tell  # noqa: F401
from tests.test_sandbox import set_up, tool  # noqa: F401

PLAN = {
    "goal": "add() must add.", "files": ["calc.py"], "changes": "calc.py: return a + b instead of a - b.",
    "edge_cases": "Negative numbers.", "tests": "tests/test_calc.py: add(1, 2) == 3", "verify": "pytest -q",
}  # fmt: skip
BRIEF = call("save_brief", **PLAN)
SHIP = "Fix add() on a new branch and ship it."
APPROVED = "Approved. It is done.\nContinue if there is more to do."


@pytest.fixture
def workers(local, owner):  # noqa: F811
    def use(project, mode="workers"):  # noqa: F811
        response = local.put(f"/workspaces/{project}/execution", json={"mode": mode}, headers=owner.headers)
        assert response.status_code == 200 and response.json()["local_folder"]["execution"] == mode
        return project

    return use


def ask(local, owner, monkeypatch, message, *replies, **body):  # noqa: F811
    model = script(monkeypatch, *replies)
    events = chat(local, owner, message=message, **body)
    return model, events[-1][1], events


def stages(payload):
    return [s["target"] for s in payload["agent"]["steps"] if s["tool"] == "worker"]


def names(tools):
    return {t["function"]["name"] for t in tools}


# -- how far, and which way ---------------------------------------------------------------------------------


@pytest.mark.parametrize("request_, wanted", [
    ("Add a search and ship it", "merge"), ("Build X, open a PR and merge it when CI is green", "merge"), ("do it all until it is merged", "merge"), ("Fix this, then merge.", "merge"),
    ("Open a pull request for the fix", "pr"), ("Open a PR but don't merge it", "pr"), ("Open a PR. Do not merge.", "pr"), ("Add shipping costs in a new PR", "pr"),
    ("Fix it, commit and push", "push"), ("Commit it, but don't push yet and no PR", "push"), ("Work on a new branch", "branch"),
    ("Merge the two lists in util.py", "none"), ("Write merge(a, b) that merges them", "none"), ("Add ship(order) to shop.py", "none"), ("Fix add()", "none"),
    ("Push new items onto the stack", "none"), ("Add a commit message parser", "none"), ("Merge it into the other list", "none"), ("Fix it, never commit or push", "none"),
])  # fmt: skip
def test_how_far_the_user_wants_to_go(request_, wanted):
    assert level(request_) == wanted


LONG = [{"role": "user", "content": "x " * 20_000}, {"role": "assistant", "content": "ok"}]


@pytest.mark.parametrize("question, history, reply, wanted, calls", [
    ("What does calc.py do?", [], None, False, 0), ("run the tests", [], None, False, 0), ("Add a search and open a PR", [], None, True, 0),
    ("Fix the typo in calc.py", [], "small", False, 1), ("Build a todo app with an API and tests", [], "Large.", True, 1), ("Fix the typo in calc.py", LONG, "small", True, 1),
    ("What does it do?", LONG, "question", False, 1), ("Fix it", [], "hm", False, 1), ("Fix it", [], LLMUnavailable("gone"), False, 1),
])  # fmt: skip
def test_the_pre_audit(question, history, reply, wanted, calls):
    model = Script(*([] if reply is None else [reply]))
    assert audit(model, "m", StopSignal(), question, history)[0] is wanted and len(model.seen) == calls
    assert all(tools == [] for _, tools in model.seen) and model.efforts == [None] * calls, "short, without tools and without thinking"


def test_auto_keeps_a_small_task_in_one_conversation(free, local, owner, workers, monkeypatch):  # noqa: F811
    workers(free, "auto")
    model, payload, events = ask(local, owner, monkeypatch, "Fix add", "small", [FIX], [TESTS], "Fixed.", workspace_id=free)
    assert payload["answer"] == "Fixed." and stages(payload) == [] and ("progress", {"begins": "pre_audit", "target": ""}) in events
    assert [s["tool"] for s in payload["agent"]["steps"]] == ["propose_file_edit", "run_command"] and "gh_open_pr" in names(model.seen[1][1])


# -- the whole way ------------------------------------------------------------------------------------------


def test_from_one_message_to_the_merge(free, local, owner, folder, shop, tool, workers, monkeypatch):  # noqa: F811
    """Each worker starts with an empty context, has only its own tools, and runs after the one before."""
    workers(free, "auto")
    tell(shop, checks=[PASSED])
    model, payload, events = ask(
        local, owner, monkeypatch, SHIP,
        [call("read_file", path="calc.py")], ("SECRET THOUGHT", [BRIEF]), [BRANCH], [FIX], "Changed calc.py.", [TESTS], "All passed.", [push("calc.py")], [PR], "Opened #12.", CLEAN, "add() adds now.",
        workspace_id=free,
    )  # fmt: skip
    assert payload["answer"] == "add() adds now." and model.replies == []
    assert stages(payload) == ["Pre-Audit", "Planner", "Coder", "Tester", "Reviewer"] and all(s["ok"] for s in payload["agent"]["steps"])
    assert [s["tool"] for s in payload["agent"]["steps"] if s["tool"] != "worker"] == [
        "read_file", "save_brief", "git_create_branch", "propose_file_edit", "run_command", "git_commit_and_push", "gh_open_pr", "review_pr_diff", "gh_pr_checks", "gh_merge_pr",
    ]  # fmt: skip
    assert merged(shop) and git(folder, "branch", "--show-current").strip() == "main" and (folder / "calc.py").read_text() == FIXED and "fix/add" not in branches(folder)
    planner, coder, tester, shipper = (model.seen[n] for n in (0, 2, 5, 7))
    assert names(planner[1]) == local_agent._LOCAL_READS | {"save_brief"} | (local_agent._GITHUB_READS - {"gh_pr_checks"})
    assert names(coder[1]) == local_agent._LOCAL_READS | {"propose_file_edit", "propose_new_file", "run_command", "git_create_branch", "git_checkout_branch"}
    assert names(tester[1]) == local_agent._LOCAL_READS | {"propose_file_edit", "propose_new_file", "run_command"}
    assert names(shipper[1]) == {"git_status", "git_diff", "git_create_branch", "git_commit_and_push", "gh_open_pr"}
    for messages, _ in (coder, tester, shipper):
        assert len(messages) == 2 and SHIP in messages[1]["content"] and "SECRET THOUGHT" not in json.dumps(messages) and BUGGY not in messages[1]["content"]
    assert PLAN["changes"] in coder[0][1]["content"] and "+    return a + b" in tester[0][1]["content"]
    assert [d["target"] for k, d in events if k == "progress" and d.get("begins") == "worker"] == ["Planner", "Coder", "Tester", "Reviewer"]
    saved = local.get(f"/conversations/{payload['conversation_id']}", headers=owner.headers).json()["messages"]
    assert saved[-1]["agent"] == payload["agent"] and api._local_store().get_plan(payload["conversation_id"], str(folder)) is None


def test_a_finding_goes_to_a_new_coder(free, local, owner, folder, shop, workers, monkeypatch):  # noqa: F811
    workers(free)
    tell(shop, checks=[PASSED])
    test = call("propose_new_file", path="tests/test_calc.py", content="from calc import add\n", reason="r")
    model, payload, _ = ask(
        local, owner, monkeypatch, SHIP, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Passed.", [push("calc.py")], [PR], "Opened.", BLOCKED,
        [test], [TESTS], "Added a test.", [push("tests/test_calc.py")], "Pushed.", CLEAN, "Done.", workspace_id=free,
    )  # fmt: skip
    assert model.replies == [] and merged(shop) and stages(payload) == ["Planner", "Coder", "Tester", "Reviewer", "Coder", "Reviewer"]
    fixer = model.seen[10][0]
    assert len(fixer) == 2 and "add(1, 1) returns 0" in fixer[1]["content"]


def test_corrections_have_an_end(free, local, owner, shop, workers, monkeypatch):  # noqa: F811
    workers(free)
    tell(shop, checks=[PASSED])

    def corrected(n):
        return [[call("propose_new_file", path=f"t{n}.py", content="x = 1\n", reason="r")], [TESTS], "Changed.", [push(f"t{n}.py")], "Pushed.", BLOCKED]

    model, payload, _ = ask(
        local, owner, monkeypatch, SHIP, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Passed.", [push("calc.py")], [PR], "Opened.", BLOCKED,
        *corrected(1), *corrected(2), "Summary.", workspace_id=free,
    )  # fmt: skip
    assert model.replies == [] and not merged(shop) and "**Still open:** After 2 rounds" in payload["answer"]


def test_a_reported_finding_without_a_change_ends_it(free, local, owner, shop, workers, monkeypatch):  # noqa: F811
    workers(free)
    model, payload, _ = ask(
        local, owner, monkeypatch, SHIP, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Passed.", [push("calc.py")], [PR], "Opened.", BLOCKED, "It is fine.", "Summary.", workspace_id=free,
    )  # fmt: skip
    assert model.replies == [] and not merged(shop) and "nothing was changed for it" in payload["answer"]


@pytest.mark.parametrize("message, does", [("Fix add() on a new branch", []), ("Fix add(), commit and push", ["git_commit_and_push"]), ("Fix add() and open a PR, don't merge it", ["git_commit_and_push", "gh_open_pr", "review_pr_diff"])])
def test_it_goes_only_as_far_as_asked(free, local, owner, shop, workers, monkeypatch, message, does):  # noqa: F811
    workers(free)
    replies = {0: [], 1: [[push("calc.py")], "Pushed."], 3: [[push("calc.py")], [PR], "Opened.", CLEAN]}[len(does)]
    model, payload, _ = ask(local, owner, monkeypatch, message, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Passed.", *replies, "Done.", workspace_id=free)
    tools = [s["tool"] for s in payload["agent"]["steps"]]
    assert model.replies == [] and not merged(shop) and [t for t in tools if t in ("git_commit_and_push", "gh_open_pr", "review_pr_diff", "gh_merge_pr")] == does


# -- what the model says is no proof ------------------------------------------------------------------------


def test_failing_tests_are_never_shipped(free, local, owner, shop, tool, workers, monkeypatch):  # noqa: F811
    workers(free)
    tool.does(code=1, output="1 failed\n")
    model, payload, _ = ask(local, owner, monkeypatch, SHIP, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Everything passed!", "Everything passed!", "All good.", workspace_id=free)
    assert "So nothing was committed" in payload["answer"] and shop.branches().keys() == {"main"} and "Reviewer" not in stages(payload)


@pytest.mark.parametrize("steps, codes, passed", [
    ("R", [0], True), ("R", [1], False), ("RR", [1, 0], True), ("RE", [0], False), ("RD", [0], True), ("RL", [0, 0], True), ("L", [0], False), ("", [], False), ("RER", [0, 0], True),
])  # fmt: skip
def test_what_counts_as_passed(steps, codes, passed):
    from types import SimpleNamespace

    crew = local_workers.Crew.__new__(local_workers.Crew)
    made = {"R": ("run_command", "pytest"), "L": ("run_command", "ruff"), "E": ("propose_file_edit", "a.py"), "D": ("propose_new_file", "README.md")}
    crew.work = local_agent.Work(steps=[{"tool": made[s][0], "target": made[s][1], "ok": True} for s in steps])
    crew.work.commands = [SimpleNamespace(argv=[made[s][1]], result={"exit_code": code, "timed_out": False}) for s, code in zip([s for s in steps if s in "RL"], codes)]
    assert crew._passed(0, 0) is passed


@pytest.mark.parametrize("name, arguments", [
    ("propose_file_edit", {"path": "calc.py", "old_text": "a - b", "new_text": "a + b", "reason": "r"}), ("run_command", {"argv": ["pytest"], "reason": "r"}),
    ("git_commit_and_push", {"files": ["calc.py"], "message": "m", "reason": "r"}), ("gh_merge_pr", {"reason": "r"}),
])  # fmt: skip
def test_the_planner_can_only_read(free, local, owner, folder, shop, tool, workers, monkeypatch, name, arguments):  # noqa: F811
    """Also when it calls a tool that it was not offered."""
    workers(free)
    before = shop.branches()
    _, payload, _ = ask(local, owner, monkeypatch, "Fix add()", [call(name, **arguments)], "I can't.", "I can't.", workspace_id=free)
    (step,) = [s for s in payload["agent"]["steps"] if s["tool"] == name]
    assert not step["ok"] and (folder / "calc.py").read_text() == BUGGY and tool.runs == [] and shop.branches() == before


def test_a_question_is_answered_by_the_planner(free, local, owner, folder, workers, monkeypatch):  # noqa: F811
    workers(free)
    model, payload, _ = ask(local, owner, monkeypatch, "Which files are there?", "calc.py.", "calc.py and more.", workspace_id=free)
    assert payload["answer"] == "calc.py and more." and stages(payload) == ["Planner"] and "call save_brief" in model.seen[1][0][-1]["content"]
    _, payload, _ = ask(local, owner, monkeypatch, "Fix it", "Which one do you mean?", workspace_id=free)
    assert payload["answer"] == "Which one do you mean?"


def test_a_brief_that_is_empty_or_too_long_is_refused(free, local, owner, workers, monkeypatch):  # noqa: F811
    workers(free)
    bad = [call("save_brief", **{**PLAN, "changes": " "})], [call("save_brief", **{**PLAN, "changes": "x" * 20_000})]
    model, payload, _ = ask(local, owner, monkeypatch, "Fix add()", *bad, [BRIEF], [FIX], "Changed.", [TESTS], "Passed.", "Done.", workspace_id=free)
    assert [s["ok"] for s in payload["agent"]["steps"] if s["tool"] == "save_brief"] == [False, False, True] and payload["answer"] == "Done."


def test_the_planner_hands_over_at_its_last_step(free, local, owner, workers, monkeypatch):  # noqa: F811
    workers(free)
    reads = [[call("search_files", query=f"word{n}")] for n in range(30)]
    model, payload, _ = ask(local, owner, monkeypatch, "Fix add()", *reads, [BRIEF], [FIX], "Changed.", [TESTS], "Passed.", "Done.", workspace_id=free)
    assert payload["answer"] == "Done." and names(model.seen[30][1]) == {"save_brief"} and "Coder" in stages(payload)


# -- Stop and trouble ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("at, active", [(0, "Planner"), (1, "Coder"), (3, "Tester"), (5, "Reviewer")])
def test_stop_ends_the_worker_that_is_active(free, local, owner, folder, shop, workers, monkeypatch, at, active):  # noqa: F811
    workers(free)
    replies = [[BRIEF], [FIX], "Changed.", [TESTS], "Passed.", [push("calc.py")], "Never."]

    def stopped():
        for signal in list(api._agent_runs.values()):
            (signal[1] if isinstance(signal, tuple) else signal).stop()
        return "Never."

    replies[at] = stopped
    model, payload, _ = ask(local, owner, monkeypatch, SHIP, *replies, workspace_id=free)
    assert stages(payload)[-1] == active and len(model.seen) == at + 1, "nobody comes after it"
    assert not merged(shop) and [s["tool"] for s in payload["agent"]["steps"]][-1] == "stop"


def test_a_model_that_stops_answering_keeps_what_was_done(free, local, owner, folder, workers, monkeypatch):  # noqa: F811
    workers(free)
    _, payload, _ = ask(local, owner, monkeypatch, "Fix add()", [BRIEF], [FIX], LLMUnavailable("gone"), workspace_id=free)
    assert payload["agent"]["changes"][0]["status"] == "applied" and "Tester" not in stages(payload) and (folder / "calc.py").read_text() == FIXED
    model, payload, _ = ask(local, owner, monkeypatch, "continue", "Nothing left.", [TESTS], "Passed.", "Done.", conversation_id=payload["conversation_id"])
    assert stages(payload) == ["Pre-Audit", "Coder", "Tester"] and "+    return a + b" in model.seen[0][0][1]["content"], "it goes on, and knows what is done"


# -- with cards ---------------------------------------------------------------------------------------------


def test_with_cards_it_waits_and_goes_on(local, owner, project, folder, shop, workers, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    workers(project)
    tell(shop, checks=[PASSED])
    git(folder, "switch", "-q", "main")
    _, first, _ = ask(local, owner, monkeypatch, "Fix add() in README.md on a new branch and ship it.", [BRIEF], [BRANCH], "Please approve.", workspace_id=project)
    (action,) = first["agent"]["git_actions"]
    assert action["status"] == "pending" and stages(first) == ["Planner", "Coder"] and git(folder, "branch", "--show-current").strip() == "main"
    assert click(local, owner, action, "approve").status_code == 200
    talk = first["conversation_id"]
    readme = call("propose_new_file", path="NOTES.md", content="add() adds.\n", reason="r")
    _, second, _ = ask(local, owner, monkeypatch, APPROVED, [readme], "Wrote it.", conversation_id=talk)
    (change,) = second["agent"]["changes"]
    assert change["status"] == "pending" and "continue" in second["answer"] and not (folder / "NOTES.md").exists() and second["agent"]["git_actions"] == []
    local.post(f"/workspaces/{project}/changes/{change['id']}/approve", headers=owner.headers)
    _, third, _ = ask(local, owner, monkeypatch, "continue", [push("NOTES.md")], "Please approve.", conversation_id=talk)
    (action,) = third["agent"]["git_actions"]
    assert action["kind"] == "commit" and action["status"] == "pending" and shop.branches().keys() == {"main"}
    assert click(local, owner, action, "approve").status_code == 200
    _, fourth, _ = ask(local, owner, monkeypatch, APPROVED, [PR], "Please approve.", conversation_id=talk)
    click(local, owner, fourth["agent"]["git_actions"][0], "approve")
    model, fifth, _ = ask(local, owner, monkeypatch, APPROVED, "It is open.", "It is open.", CLEAN, conversation_id=talk)
    (action,) = fifth["agent"]["git_actions"]
    assert action["kind"] == "merge" and action["status"] == "pending" and not merged(shop) and model.replies == []
    assert click(local, owner, action, "approve").status_code == 200 and merged(shop)


def test_another_message_drops_the_plan(free, local, owner, folder, workers, monkeypatch):  # noqa: F811
    workers(free)
    _, payload, _ = ask(local, owner, monkeypatch, "Fix add()", [BRIEF], [FIX], LLMUnavailable("gone"), workspace_id=free)
    talk, store = payload["conversation_id"], api._local_store()
    assert store.get_plan(talk, str(folder))["stage"] == "code" and store.get_plan(talk, "/elsewhere") is None
    _, payload, _ = ask(local, owner, monkeypatch, "What is calc.py?", "A file.", "A file.", conversation_id=talk)
    assert stages(payload) == ["Planner"] and store.get_plan(talk, str(folder)) is None


# -- the setting --------------------------------------------------------------------------------------------


def test_auto_is_the_default(monkeypatch):
    monkeypatch.undo()
    assert local_workers.DEFAULT_MODE == "auto"


def test_the_setting_belongs_to_the_owner_and_to_local_mode(local, owner, project, monkeypatch):  # noqa: F811
    url = f"/workspaces/{project}/execution"
    assert local.put(url, json={"mode": "parallel"}, headers=owner.headers).status_code == 422
    assert local.put(url, json={"mode": "workers"}, headers=User(local).headers).status_code in (403, 404)
    assert local.put(url, json={"mode": "workers"}, headers={**owner.headers, "Origin": "https://evil.example"}).status_code == 403
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local agent's tables"))
    monkeypatch.setattr(local_workers, "Crew", lambda *_, **__: pytest.fail("hosted mode started it"))
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **_: iter([("done", {"answer": "Hi.", "hits": [], "web_results": []})]))
    assert local.put(url, json={"mode": "workers"}, headers=owner.headers).status_code == 403
    assert chat(local, owner, workspace_id=project)[-1][1]["answer"] == "Hi."


def test_the_setting_and_the_plan_are_kept_and_forgotten(open_store):
    store = LocalStore(open_store().db)
    assert store.get_execution("w") is None
    store.set_execution("w", "single")
    store.set_execution("w", "workers")
    store.set_plan("w", "c", "/r", {"stage": "code", "brief": PLAN})
    store.set_plan("w", "c", "/r", {"stage": "test", "brief": PLAN})
    store = LocalStore(open_store().db)
    assert store.get_execution("w") == "workers" and store.get_plan("c", "/r") == {"stage": "test", "brief": PLAN}
    store.set_plan("w", "c")
    assert store.get_plan("c", "/r") is None


def test_deleting_a_project_forgets_both(local, owner, project, folder, workers):  # noqa: F811
    workers(project)
    store = api._local_store()
    store.set_plan(project, "talk", str(folder), {"stage": "code"})
    assert local.delete(f"/workspaces/{project}", headers=owner.headers).status_code == 200
    assert store.get_execution(project) is None and store.get_plan("talk", str(folder)) is None


def test_never_two_at_a_time(free, local, owner, shop, workers, monkeypatch):  # noqa: F811
    """One model call has to be over before the next one begins."""
    workers(free)
    tell(shop, checks=[PASSED])
    model = script(monkeypatch, [BRIEF], [BRANCH], [FIX], "Changed.", [TESTS], "Passed.", [push("calc.py")], [PR], "Opened.", CLEAN, "Done.")
    busy, calls = threading.Lock(), []

    def one(*args, **more):
        assert busy.acquire(blocking=False), "two at once"
        try:
            calls.append(1)
            yield from model.chat_tools(*args, **more)
        finally:
            busy.release()

    monkeypatch.setattr(api.llm, "chat_tools", one)
    payload = chat(local, owner, message=SHIP, workspace_id=free)[-1][1]
    assert merged(shop) and len(calls) == 11 and any(m[0]["content"] == lr.REVIEW_PROMPT for m, _ in model.seen) and payload["answer"] == "Done."
