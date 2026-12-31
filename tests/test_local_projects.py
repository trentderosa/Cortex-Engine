"""Renaming and deleting a project in Local Cortex. No network."""
import json
from dataclasses import replace

import httpx
import pytest

from cortex_engine import api
from cortex_engine.core.local_store import LocalStore
from tests.test_local_agent import EDIT, User, call, chat, decide, folder, local, owner, project, script  # noqa: F401
from tests.test_sandbox import set_up, tool  # noqa: F401


def rename(local, user, project, name, **headers):  # noqa: F811
    return local.patch(f"/workspaces/{project}", json={"name": name}, headers={**user.headers, **headers})


def delete(local, user, project, **headers):  # noqa: F811
    return local.delete(f"/workspaces/{project}", headers={**user.headers, **headers})


def rows(project_id, chats):
    """Every row of the database that belongs to the project or its chats, by table."""
    left = {}
    with api.storage.db.connect() as conn:
        names = "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public'" if api.storage.db.is_postgres else "SELECT name FROM sqlite_master WHERE type = 'table'"
        tables = [row["name"] for row in conn.execute(names).fetchall()]
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                if {project_id, *chats} & {str(value) for value in dict(row).values()}:
                    left[table] = left.get(table, 0) + 1
    return left


def parts(ids):
    """How many rows there are that only name one of these: (undo of changes, chunks of uploads, chunks of project files)."""
    changes, uploads, files = ids
    with api.storage.db.connect() as conn:
        return (
            sum(row["change_id"] in changes for row in conn.execute("SELECT change_id FROM local_undo").fetchall()),
            *(sum((row["source"], row["file_id"]) in {(source, i) for i in wanted} for row in conn.execute("SELECT source, file_id FROM document_chunks").fetchall()) for source, wanted in (("upload", uploads), ("knowledge", files))),
        )


def ids(project, talk):  # noqa: F811
    with api.storage.db.connect() as conn:
        return [
            {row["id"] for row in conn.execute(f"SELECT id FROM {table} WHERE {column} = ?", (value,)).fetchall()}
            for table, column, value in (("local_changes", "workspace_id", project), ("uploaded_files", "conversation_id", talk), ("user_knowledge_files", "workspace_id", project))
        ]


@pytest.fixture
def used(local, owner, project, tool, monkeypatch):  # noqa: F811
    """A project with a bit of everything: a chat, files, memory, a sandbox, an applied change, settings."""
    set_up(local, owner, f"/workspaces/{project}/sandbox")
    script(monkeypatch, [call("propose_file_edit", **EDIT), call("run_command", argv=["pytest"], reason="r")], "Please approve.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert decide(local, owner, payload["agent"]["changes"][0], "approve").json()["status"] == "applied"
    talk, store = payload["conversation_id"], api._local_store()
    api.storage.add_uploaded_file(talk, "a.txt", "text/plain", "The launch is in May.", 21)
    api.storage.add_user_knowledge_file(owner.id, "b.txt", "The budget is 5.", workspace_id=project, total_chars=16)
    api.storage.add_workspace_memory_item(project, owner.id, talk, None, "fact", "Budget", "The budget is 5.", None, 0.9)
    store.set_reviewer(project, "some:model")
    store.set_autonomy(project, store.get_folder(project))
    return project, talk


def test_a_new_name_is_shown_everywhere(local, owner, project):  # noqa: F811
    response = rename(local, owner, project, "  My  new\u0000\nname ")
    assert response.status_code == 200 and response.json()["name"] == "My new name"
    assert [w["name"] for w in local.get("/workspaces", headers=owner.headers).json()["workspaces"]] == ["My new name"]
    assert local.get(f"/workspaces/{project}", headers=owner.headers).json()["local_folder"], "nothing else changed"


@pytest.mark.parametrize("name", ["", "   ", "\u0000", "x" * 81])
def test_a_name_that_does_not_work(local, owner, project, name):  # noqa: F811
    assert rename(local, owner, project, name).status_code in (400, 422)
    assert api.storage.get_workspace(project)["name"] == "Calc"


def test_deleting_leaves_nothing_behind(local, owner, used, folder, tool):  # noqa: F811
    project, talk = used  # noqa: F811
    other = local.post("/workspaces", json={"name": "Other"}, headers=owner.headers).json()["id"]
    before, own = rows(project, [talk]), ids(project, talk)
    assert all(parts(own)), "there is something of each kind to delete"
    assert {"workspaces", "conversations", "messages", "uploaded_files", "user_knowledge_files", "workspace_memory_items", "local_changes", "local_commands", "local_folders",
            "local_sandboxes", "local_reviewers", "local_autonomy", "local_agent_steps"} <= set(before)  # fmt: skip
    text = (folder / "calc.py").read_text()
    response = delete(local, owner, project)
    assert response.status_code == 200 and response.json() == {"deleted": True, "workspace_id": project}
    assert rows(project, [talk]) == {}
    assert parts(own) == (0, 0, 0)
    assert any(args[:2] == ["volume", "delete"] or args[:2] == ["volume", "rm"] for args in tool.calls), "its sandbox is gone too"
    assert (folder / "calc.py").read_text() == text and "+" in text, "the folder on disk stays as it is"
    assert [w["id"] for w in local.get("/workspaces", headers=owner.headers).json()["workspaces"]] == [other]
    assert delete(local, owner, project).status_code in (403, 404)


def test_all_or_nothing(local, owner, used, monkeypatch):  # noqa: F811
    project, talk = used  # noqa: F811
    before, real = rows(project, [talk]), LocalStore.forget_workspace

    def breaks(conn, workspace_id):
        real(conn, workspace_id)
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(LocalStore, "forget_workspace", staticmethod(breaks))
    with pytest.raises(RuntimeError):
        delete(local, owner, project)
    assert rows(project, [talk]) == before


def test_not_while_the_agent_works(local, owner, project, monkeypatch):  # noqa: F811
    tried = []

    def reply():
        tried.append(delete(local, owner, project))
        return "Done."

    script(monkeypatch, reply)
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert tried[0].status_code == 409 and "Cortex is working in this project" in tried[0].json()["detail"] and payload["answer"] == "Done."
    assert delete(local, owner, project).status_code == 200


def test_not_while_a_command_runs(local, owner, used, tool, monkeypatch):  # noqa: F811
    project, talk = used  # noqa: F811
    (command,) = api._local_store().list_commands(talk)
    tried = []
    monkeypatch.setattr(api, "_command_runner", lambda *_: tried.append(delete(local, owner, project)))  # it is asked for when the command begins
    local.post(f"/workspaces/{project}/commands/{command['id']}/run", headers=owner.headers)
    assert tried[0].status_code == 409 and "A command is running" in tried[0].json()["detail"]
    assert delete(local, owner, project).status_code == 200


@pytest.mark.parametrize("route", ["/chat/stream", "/chat"])
def test_no_work_begins_in_a_project_that_was_just_deleted(local, owner, project, monkeypatch, route):  # noqa: F811
    """Between opening the folder and the first step."""
    real, asked = api._load_prompt_context, []

    def load(*arguments):
        context = real(*arguments)
        assert delete(local, owner, project).status_code == 200
        return context

    monkeypatch.setattr(api, "_load_prompt_context", load)
    monkeypatch.setattr(api, "_ask_local_agent", lambda *_, **__: asked.append(1))
    answer = local.post(route, json={"message": "Fix add", "workspace_id": project}, headers=owner.headers)
    assert "This project was deleted" in answer.text and not asked and api._agent_runs == {}


def test_not_while_an_answer_without_live_steps_is_made(local, owner, project, monkeypatch):  # noqa: F811
    tried = []

    def reply():
        tried.append(delete(local, owner, project))
        return "Done."

    script(monkeypatch, reply)
    assert local.post("/chat", json={"message": "Hi", "workspace_id": project}, headers=owner.headers).json()["answer"] == "Done."
    assert tried[0].status_code == 409 and api._agent_runs == {}


@pytest.mark.parametrize("lock, said", [("_installing", "sandbox is being set up"), ("using_git", "")])
def test_not_while_something_else_changes_it(local, owner, project, lock, said):  # noqa: F811
    with getattr(api, lock):
        response = delete(local, owner, project)
        assert response.status_code == 409 and said in response.json()["detail"]
    assert delete(local, owner, project).status_code == 200


def test_only_the_owner_on_this_computer(local, owner, project):  # noqa: F811
    friend = User(local)
    api.storage.add_workspace_member(project, friend.id)
    for user, headers in ((friend, {}), (User(local), {}), (owner, {"Origin": "https://evil.example"})):
        assert delete(local, user, project, **headers).status_code in (403, 404)
        assert rename(local, user, project, "Mine", **headers).status_code in (403, 404)
    assert api.storage.get_workspace(project)["name"] == "Calc"


def test_on_the_hosted_service_only_the_owner_can(local, monkeypatch):  # noqa: F811
    """It has none of the tables of Local Cortex, so it must not ask for them."""
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("the hosted service used Local Cortex's store"))
    owner, member, stranger = (User(local) for _ in range(3))  # noqa: F811
    project = local.post("/workspaces", json={"name": "Launch"}, headers=owner.headers).json()["id"]  # noqa: F811
    api.storage.add_workspace_member(project, member.id)
    chat_id = api.storage.create_conversation(user_id=member.id, workspace_id=project)
    api.storage.add_message(chat_id, "user", "Hello")
    for user in (member, stranger):
        assert rename(local, user, project, "Mine").status_code == 403 and delete(local, user, project).status_code == 403
    path = f"/workspaces/{project}"
    assert local.patch(path, json={"name": "Mine"}).status_code == 401 and local.delete(path).status_code == 401
    assert rename(local, owner, project, " Launch\x07  2 ").json()["name"] == "Launch 2"
    assert rename(local, owner, project, "\x07").status_code == 400
    assert delete(local, owner, project).json() == {"deleted": True, "workspace_id": project}
    assert api.storage.get_workspace(project) is None and not api.storage.conversation_exists(chat_id) and delete(local, owner, project).status_code == 404


def test_a_late_answer_does_not_bring_a_deleted_chat_back(local, owner, project, monkeypatch):  # noqa: F811
    """An ordinary chat doesn't hold up the deletion, so its answer may come after it."""
    local.delete(f"/workspaces/{project}/local-folder", headers=owner.headers)

    def stream(messages, model=None, **_):
        yield "Half"
        assert delete(local, owner, project).status_code == 200
        yield " done"

    monkeypatch.setattr(api.llm, "chat_stream", stream)
    events = chat(local, owner, workspace_id=project)
    assert events[-1][0] == "error" and rows(project, [events[0][1]["conversation_id"]]) == {}


def test_nothing_goes_over_the_network(local, owner, project, monkeypatch):  # noqa: F811
    def refuse(*_, **__):
        raise AssertionError("a request to the network")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)  # not what the test itself uses to talk to the app
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    assert rename(local, owner, project, "New").status_code == 200 and delete(local, owner, project).status_code == 200
