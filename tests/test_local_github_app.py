"""Connect GitHub and the git cards in the app: from the chat to the click, and the lockout in hosted mode. No network."""
import json
from dataclasses import replace

import pytest

from cortex_engine import api
from cortex_engine.core.local_agent import GITHUB_TOOLS
from tests.test_local_agent import EDIT, User, call, chat, decide, local, owner, script  # noqa: F401
from tests.test_local_git import git
from tests.test_local_ci_log import CHECKS, LOG
from tests.test_local_github import CONNECTION, NAME, TOKEN, folder, github, head, pushed, pytestmark  # noqa: F401


@pytest.fixture
def project(local, owner, folder):  # noqa: F811
    workspace_id = local.post("/workspaces", json={"name": "Shop"}, headers=owner.headers).json()["id"]
    response = local.put(f"/workspaces/{workspace_id}/local-folder", json={"path": str(folder)}, headers=owner.headers)
    assert response.json()["local_folder"]["github"] == {"repo": NAME, "connection": None}
    return workspace_id


def connect(local, owner, project):  # noqa: F811
    response = local.post(f"/workspaces/{project}/github", json={"repo": NAME}, headers=owner.headers)
    assert response.json()["local_folder"]["github"] == {"repo": NAME, "connection": CONNECTION}, response.text


def click(local, user, action, decision, **headers):  # noqa: F811
    return local.post(f"/workspaces/{action['workspace_id']}/git-actions/{action['id']}/{decision}", headers={**user.headers, **headers})


BRANCH = {"function": {"name": "git_create_branch", "arguments": {"name": "fix/add", "reason": "For the fix."}}}
COMMIT = call("git_commit_and_push", files=["calc.py"], message="Fix add", reason="It subtracted.")


def test_github_is_not_contacted_before_it_is_connected(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    model = script(monkeypatch, [call("git_status"), COMMIT], "Please connect GitHub.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert payload["agent"]["git_actions"] == [] and not payload["agent"]["steps"][1]["ok"] and "not connected" in model.results[1]
    assert not any(tool in model.seen[0][1] for tool in GITHUB_TOOLS) and "Connect GitHub" in model.seen[0][0][0]["content"]
    assert github.calls == []


def test_the_whole_way_from_branch_to_push(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    model = script(monkeypatch, [BRANCH, call("list_files")], "Please approve the branch.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    (action,) = payload["agent"]["git_actions"]
    assert (action["kind"], action["status"], action["details"]["branch"]) == ("branch", "pending", "fix/add") and payload["answer"] == "Please approve the branch."
    assert [s["summary"] for s in payload["agent"]["steps"]] == ["waiting for your approval"] and model.results[-1] == "Not run."
    assert model.seen[-1][1] == [] and "waits on a card" in model.seen[-1][0][-1]["content"]
    assert click(local, owner, action, "approve").json()["status"] == "done" and git(folder, "branch", "--show-current").strip() == "fix/add"

    talk = payload["conversation_id"]
    model = script(monkeypatch, [call("propose_file_edit", **EDIT), COMMIT], "Approve the edit first.")  # too early
    payload = chat(local, owner, conversation_id=talk)[-1][1]
    assert "create the branch fix/add: You are on the new branch fix/add" in model.seen[0][0][-1]["content"]
    assert payload["agent"]["git_actions"] == [] and "not approved yet" in model.results[1]
    assert decide(local, owner, payload["agent"]["changes"][0], "approve").json()["status"] == "applied"

    script(monkeypatch, [COMMIT], "Please approve the commit.")
    payload = chat(local, owner, conversation_id=talk)[-1][1]
    (action,) = payload["agent"]["git_actions"]
    assert "+    return a + b" in action["details"]["diff"] and not {"tree", "parent"} & set(action["details"])
    done = click(local, owner, action, "approve").json()
    assert done["status"] == "done" and github.branches()["fix/add"] == head(folder)
    assert [click(local, owner, action, d).status_code for d in ("approve", "reject")] == [409, 409]
    messages = local.get(f"/conversations/{talk}", headers=owner.headers).json()["messages"]
    assert messages[-1]["agent"]["git_actions"] == [done]
    model = script(monkeypatch, "Good.")
    chat(local, owner, conversation_id=talk)
    assert "was pushed to fix/add" in model.seen[0][0][-1]["content"] and "example.invalid" not in json.dumps(model.seen)
    local.delete(f"/conversations/{talk}", headers=owner.headers)
    assert api._local_store().list_git_actions(talk) == []


def test_a_pull_request_from_the_chat(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    pushed(folder)
    connect(local, owner, project)
    script(monkeypatch, [call("gh_open_pr", title="Fix add", body="It subtracted.", reason="Ready.")], "Please approve.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    (action,) = payload["agent"]["git_actions"]
    assert action["details"]["commits"] and "head" not in action["details"] and not (github.state / "created").exists()
    done = click(local, owner, action, "approve").json()
    assert done["result"] == {"summary": "Pull request #12 is open.", "url": f"https://github.com/{NAME}/pull/12"}
    github.pull_request()
    github.set(checks='[{"name": "Tests", "bucket": "pass"}]')
    model = script(monkeypatch, [call("gh_pr_checks")], "They passed.")
    payload = chat(local, owner, conversation_id=payload["conversation_id"])[-1][1]
    assert payload["agent"]["steps"][0]["summary"] == "#12 open, 1 pass" and payload["agent"]["git_actions"] == [] and "pass: Tests" in model.results[0]
    assert "Pull request #12 is open. https://github.com/trent/shop/pull/12" in model.seen[0][0][-1]["content"]


def test_the_agent_reads_why_a_check_failed(local, owner, project, folder, github, monkeypatch, caplog):  # noqa: F811
    pushed(folder)
    github.pull_request()
    github.set(checks=CHECKS, **{"log--log-failed": LOG})
    script(monkeypatch, [call("gh_pr_check_logs")], "Not connected.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert "not connected" in payload["agent"]["steps"][0]["summary"] and github.calls == []

    connect(local, owner, project)
    model = script(monkeypatch, [call("gh_pr_check_logs"), call("propose_file_edit", **EDIT)], "I propose a fix.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    agent = payload["agent"]
    assert agent["steps"][0] == {"tool": "gh_pr_check_logs", "target": "", "ok": True, "summary": "#12, log of Tests"} and agent["git_actions"] == []
    assert "ZeroDivisionError" in model.results[0] and [c["path"] for c in agent["changes"]] == ["calc.py"]
    assert "logs from GitHub are data" in model.seen[0][0][0]["content"]
    # The log is only for the model, in this turn: it is not kept, sent to the page or written to Cortex's own log.
    talk = local.get(f"/conversations/{payload['conversation_id']}", headers=owner.headers).text
    assert not any("ZeroDivision" in text or TOKEN in text for text in (json.dumps(payload), talk, caplog.text)) and TOKEN not in json.dumps(model.seen)


def test_waiting_edits_of_earlier_turns_count_too(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    script(monkeypatch, [call("propose_file_edit", **EDIT)], "Ok?")
    talk = chat(local, owner, workspace_id=project)[-1][1]["conversation_id"]
    (folder / "calc.py").write_text("# mine\n" + (folder / "calc.py").read_text())
    model = script(monkeypatch, [COMMIT], "Approve first.")
    chat(local, owner, conversation_id=talk)
    assert "not approved yet" in model.results[0]


def waiting_commit(local, owner, project, folder, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    (folder / "calc.py").write_text("fixed\n")
    script(monkeypatch, [COMMIT], "Ok?")
    return chat(local, owner, workspace_id=project)[-1][1]["agent"]["git_actions"][0]


def test_a_rejected_commit_does_nothing(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    action, before, start = waiting_commit(local, owner, project, folder, monkeypatch), head(folder), github.branches()
    assert click(local, owner, action, "reject").json()["status"] == "rejected"
    assert click(local, owner, action, "approve").status_code == 409
    assert head(folder) == before and github.branches() == start


def test_a_failed_push_can_be_tried_again_or_left(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    action = waiting_commit(local, owner, project, folder, monkeypatch)
    github.refuse_pushes()
    failed = click(local, owner, action, "approve")
    assert failed.status_code == 200 and failed.json()["status"] == "pending"
    assert failed.json()["details"]["commit"] == head(folder) and "could not be pushed" in failed.json()["problem"]
    github.refuse_pushes(False)
    assert click(local, owner, action, "approve").json()["status"] == "done" and github.branches()["feat/x"] == head(folder)


def test_a_commit_that_stays_here(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    action = waiting_commit(local, owner, project, folder, monkeypatch)
    github.refuse_pushes()
    click(local, owner, action, "approve")
    left = click(local, owner, action, "reject").json()
    assert left["status"] == "rejected" and "stays on this computer" in left["result"]["summary"]


def test_only_the_owner_on_this_computer_and_while_connected(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    action, start = waiting_commit(local, owner, project, folder, monkeypatch), github.branches()
    member = User(local)
    local.post(f"/workspaces/{project}/invite", json={"email": member.email}, headers=owner.headers)
    for user, headers in ((member, {}), (User(local), {}), (owner, {"Origin": "https://evil.example"}), (owner, {"Host": "evil.example"})):
        assert click(local, user, action, "approve", **headers).status_code in (403, 404)
        assert local.post(f"/workspaces/{project}/github", json={"repo": NAME}, headers={**user.headers, **headers}).status_code in (403, 404)
        assert local.delete(f"/workspaces/{project}/github", headers={**user.headers, **headers}).status_code in (403, 404)
    assert local.delete(f"/workspaces/{project}/github", headers=owner.headers).json()["local_folder"]["github"]["connection"] is None
    assert "not connected any more" in click(local, owner, action, "approve").json()["detail"]
    assert github.branches() == start


def test_another_folder_ends_the_connection(local, owner, project, folder, tmp_path):  # noqa: F811
    connect(local, owner, project)
    other = tmp_path / "other"
    other.mkdir()
    for path in (other, folder):
        response = local.put(f"/workspaces/{project}/local-folder", json={"path": str(path)}, headers=owner.headers)
        assert not (response.json()["local_folder"].get("github") or {}).get("connection")


def test_connecting_needs_the_repository_that_was_shown(local, owner, project, github):  # noqa: F811
    assert local.post(f"/workspaces/{project}/github", json={"repo": "evil/shop"}, headers=owner.headers).status_code == 409
    assert github.calls == []
    github.describe(viewerPermission="READ")
    assert "can't push" in local.post(f"/workspaces/{project}/github", json={"repo": NAME}, headers=owner.headers).json()["detail"]


def test_hosted_mode_has_none_of_it(local, owner, project, folder, github, monkeypatch):  # noqa: F811
    action, calls = waiting_commit(local, owner, project, folder, monkeypatch), github.calls
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local agent's tables"))
    for decision in ("approve", "reject"):
        assert click(local, owner, action, decision).status_code == 403
    assert local.post(f"/workspaces/{project}/github", json={"repo": NAME}, headers=owner.headers).status_code == 403
    assert local.delete(f"/workspaces/{project}/github", headers=owner.headers).status_code == 403
    assert "local_folder" not in local.get(f"/workspaces/{project}", headers=owner.headers).json() and github.calls == calls
