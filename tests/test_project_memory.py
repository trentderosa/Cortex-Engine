"""Project memory lasts, stays in its project, and can be corrected. On SQLite and on Postgres.

Each test talks to the app over HTTP and checks the whole prompt the model was sent, whatever part of the app put it there.
"""
import pytest
from fastapi.testclient import TestClient

from cortex_engine import api
from cortex_engine.core.workspace_memory import extract_workspace_memory_items, is_quoted
from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email

DECISION = "We decided to launch Zephyr on May 1."
SECRET = "Zephyr"
QUESTION = "What did we decide about the launch?"


@pytest.fixture
def prompts(open_store, monkeypatch):
    """The prompts sent to the model, newest last."""
    sent = []

    def chat_stream(messages, model=None, **_):
        sent.append("\n".join(str(m["content"]) for m in messages))
        return iter(["Understood, ", "noted."])

    def chat(messages, model=None, **_):
        if model is None or "title" not in str(messages[0]["content"]).lower():
            sent.append("\n".join(str(m["content"]) for m in messages))
        return "Understood, noted."

    monkeypatch.setattr(api, "storage", open_store())
    monkeypatch.setattr(api.llm, "chat_stream", chat_stream)
    monkeypatch.setattr(api.llm, "chat", chat)
    monkeypatch.setattr(api, "_generate_title", lambda *_, **__: "A chat")
    return sent


@pytest.fixture(params=["/chat/stream", "/chat"])
def ask(request, prompts):
    """Asks as a user and returns the prompt the model got, through both chat routes."""

    def _ask(user, message, **scope):
        count = len(prompts)
        response = user.post(request.param, json={"message": message, "use_web_search": False, **scope})
        assert response.status_code == 200 and "event: error" not in response.text, response.text
        assert len(prompts) > count, "the model was not asked"
        return "\n".join(prompts[count:])

    return _ask


@pytest.fixture
def new_user(prompts):
    def _new_user():
        user = TestClient(api.app)
        user.email = unique_email()
        assert user.post("/auth/register", json={"email": user.email, "password": DEFAULT_TEST_PASSWORD}).status_code == 200
        return user

    return _new_user


def new_project(user, name="Launch"):
    return user.post("/workspaces", json={"name": name}).json()["id"]


def detail(user, project):
    response = user.get(f"/workspaces/{project}")
    assert response.status_code == 200, response.text
    return response.json()


def memory(user, project, text):
    return [m for m in detail(user, project)["memory_items"] if text in m["content"]]


def item(user, project, memory_type="decision"):
    return next(m for m in detail(user, project)["memory_items"] if m["memory_type"] == memory_type)


def only_chat(user, project=None):
    return user.get("/conversations", params={"workspace_id": project} if project else {}).json()["conversations"][0]["conversation_id"]


def test_it_survives_a_restart(ask, new_user, open_store, monkeypatch):
    user = new_user()
    project = new_project(user)
    ask(user, DECISION, workspace_id=project)
    before = detail(user, project)["memory_items"]
    assert before
    previous = api.storage
    monkeypatch.setattr(api, "storage", open_store())
    assert api.storage is not previous
    assert detail(user, project)["memory_items"] == before
    prompt = ask(user, QUESTION, workspace_id=project)
    assert "Relevant workspace memory" in prompt and DECISION in prompt.split("Relevant workspace memory")[1]
    assert DECISION in prompt.split("Workspace summary for Launch")[1].split("Relevant workspace memory")[0]


def test_it_stays_out_of_other_projects_and_general_chats(ask, new_user):
    user = new_user()
    first, second = new_project(user, "First"), new_project(user, "Second")
    ask(user, DECISION, workspace_id=first)
    ask(user, "I love Zephyr pancakes", workspace_id=first)  # the kind of fact that is saved about a user
    user.post("/knowledge", files={"file": ("plan.txt", b"Zephyr budget: 40", "text/plain")}, data={"workspace_id": first})
    assert SECRET not in ask(user, QUESTION, workspace_id=second)
    assert SECRET not in ask(user, QUESTION)
    assert SECRET not in str(detail(user, second)) + str(user.get("/memory").json())
    assert SECRET in ask(user, QUESTION, workspace_id=first)


def test_general_and_other_project_chats_stay_out_of_a_shared_project(ask, new_user):
    """What a project chat is told can end up in the project's memory, which every member sees."""
    user = new_user()
    project = new_project(user)
    ask(user, "My Quokka diagnosis is private.")
    assert "Quokka" not in ask(user, QUESTION, workspace_id=project)


def test_general_chats_still_remember_each_other(ask, new_user):
    user = new_user()
    ask(user, "I love Quokka pancakes")
    prompt = ask(user, "What should I cook?")
    assert "Recent conversation history" in prompt and "Known user facts" in prompt and prompt.count("Quokka") >= 2


def test_nothing_said_in_a_project_changes_the_account(ask, new_user):
    user = new_user()
    ask(user, "My name is Ada. I love Quokka pancakes")
    before = user.get("/memory").json()
    ask(user, "I'm acquiring Zephyr next month", workspace_id=new_project(user))  # reads like a name: "I'm Ada"
    assert user.get("/memory").json() == before
    prompt = ask(user, "What should I cook?")
    assert "Name: Ada" in prompt and "Quokka" in prompt and "acquiring" not in prompt


def test_another_user_never_sees_it(ask, new_user):
    owner, stranger = new_user(), new_user()
    project, other = new_project(owner), new_project(stranger)
    ask(owner, DECISION, workspace_id=project)
    chat, saved = only_chat(owner, project), item(owner, project)
    for scope in ({}, {"workspace_id": other}):
        assert SECRET not in ask(stranger, QUESTION, **scope)
    guest = TestClient(api.app)
    assert SECRET not in ask(guest, QUESTION)
    for user, status in ((stranger, 403), (guest, 401)):
        assert user.get(f"/workspaces/{project}").status_code == status
        for body in ({"workspace_id": project}, {"conversation_id": chat}):
            assert user.post("/chat/stream", json={"message": "hi", **body}).status_code in (status, 403)
        path = f"/workspaces/{project}/memory/{saved['id']}"
        assert user.patch(path, json={"content": "changed"}).status_code == status
        assert user.delete(path).status_code == status
    # Its id does not work through a project the stranger does belong to.
    path = f"/workspaces/{other}/memory/{saved['id']}"
    assert stranger.patch(path, json={"content": "changed"}).status_code == stranger.delete(path).status_code == 404
    assert item(owner, project)["content"] == DECISION


def test_members_share_project_memory_but_not_what_is_known_about_each_other(ask, new_user):
    owner, member = new_user(), new_user()
    project = new_project(owner)
    ask(owner, "I love Quokka pancakes")
    ask(owner, DECISION, workspace_id=project)
    assert owner.post(f"/workspaces/{project}/invite", json={"email": member.email}).status_code == 200
    chat = only_chat(owner, project)
    assert SECRET in ask(member, QUESTION, workspace_id=project)
    prompt = ask(member, "And after that?", conversation_id=chat)
    assert SECRET in prompt and "Quokka" not in prompt
    assert "Quokka" not in str(member.get("/memory").json())
    assert "Quokka" not in ask(member, "What should I cook?")


@pytest.mark.parametrize("times", [1, 2])
def test_a_correction_counts_from_the_next_question(ask, new_user, times):
    user = new_user()
    project = new_project(user)
    for _ in range(times):
        ask(user, DECISION, workspace_id=project)
    path = f"/workspaces/{project}/memory/{item(user, project)['id']}"
    response = user.patch(path, json={"content": "  We decided to launch Boreas on June 2.  "})
    assert response.status_code == 200
    assert response.json()["content"] == item(user, project)["content"] == "We decided to launch Boreas on June 2."
    assert SECRET not in str({k: v for k, v in detail(user, project).items() if k in ("summary", "memory_items")})
    prompt = ask(user, "When do we launch Boreas?", workspace_id=project)
    assert SECRET not in prompt and "June 2" in prompt.split("Relevant workspace memory")[1]


@pytest.mark.parametrize("times", [1, 2])
def test_deleted_memory_is_gone_from_the_next_question(ask, new_user, times):
    user = new_user()
    project = new_project(user)
    for _ in range(times):
        ask(user, DECISION, workspace_id=project)
    ask(user, "We decided to hire Boreas.", workspace_id=project)
    path = f"/workspaces/{project}/memory/{memory(user, project, SECRET)[0]['id']}"
    assert user.delete(path).status_code == 200
    assert user.delete(path).status_code == 404
    left = detail(user, project)
    assert SECRET not in str(left["summary"]) + str(left["memory_items"])
    prompt = ask(user, QUESTION, workspace_id=project)
    assert SECRET not in prompt and "Boreas" in prompt


def test_changes_only_reach_their_own_project(ask, new_user):
    user = new_user()
    projects = [new_project(user, name) for name in ("First", "Second", "Third")]
    for project in projects:
        ask(user, DECISION, workspace_id=project)
    first, second, third = projects
    assert user.patch(f"/workspaces/{first}/memory/{item(user, first)['id']}", json={"content": "We chose Boreas."}).status_code == 200
    assert user.delete(f"/workspaces/{second}/memory/{item(user, second)['id']}").status_code == 200
    assert not memory(user, first, SECRET) and not memory(user, second, SECRET)
    prompt = ask(user, QUESTION, workspace_id=third)
    assert DECISION in prompt.split("Workspace summary for Third")[1] and "Boreas" not in prompt


def test_memory_outlives_the_chat_it_came_from(ask, new_user):
    user = new_user()
    project = new_project(user)
    ask(user, DECISION, workspace_id=project)
    assert user.delete(f"/conversations/{only_chat(user, project)}").status_code == 200
    assert DECISION in ask(user, QUESTION, workspace_id=project)


@pytest.mark.parametrize("kind", ["project file", "chat attachment"])
def test_a_deleted_file_is_forgotten(ask, new_user, kind):
    user = new_user()
    project = new_project(user)
    file = {"file": ("plan.txt", b"The Zephyr budget is 40.", "text/plain")}
    if kind == "project file":
        kept = {"file": ("plan.txt", b"The Boreas budget is 50.", "text/plain")}
        assert user.post("/knowledge", files=kept, data={"workspace_id": project}).status_code == 200
        upload = user.post("/knowledge", files=file, data={"workspace_id": project}).json()
        path = f"/knowledge/{upload['id']}"
    else:
        ask(user, "Hello there", workspace_id=project)
        chat = only_chat(user, project)
        assert user.post("/upload", files=file, data={"conversation_id": chat}).status_code == 200
        path = f"/conversations/{chat}"
    assert memory(user, project, SECRET)
    assert SECRET in ask(user, "What is the budget?", workspace_id=project)
    assert user.delete(path).status_code == 200
    left = detail(user, project)
    assert SECRET not in str(left["summary"]) + str(left["memory_items"])
    if kind == "project file":
        assert memory(user, project, "Boreas") and "plan.txt" in left["summary"]["summary_text"]
    else:
        assert "plan.txt" not in str(left["summary"])
    assert SECRET not in ask(user, "What is the budget?", workspace_id=project)


def test_who_may_change_a_memory(ask, new_user):
    owner, author, member = new_user(), new_user(), new_user()
    project = new_project(owner)
    for user in (author, member):
        owner.post(f"/workspaces/{project}/invite", json={"email": user.email})
    ask(author, DECISION, workspace_id=project)
    path = f"/workspaces/{project}/memory/{item(author, project)['id']}"
    assert [item(user, project)["can_change"] for user in (owner, author, member)] == [True, True, False]
    assert member.patch(path, json={"content": "x"}).status_code == member.delete(path).status_code == 403
    assert author.patch(path, json={"content": "   "}).status_code == 422
    assert author.patch(path, json={"content": "We decided to wait."}).status_code == 200
    assert owner.delete(path).status_code == 200


def summaries(user, project):
    return [m for m in detail(user, project)["memory_items"] if m["memory_type"] == "summary"]


def test_forgetting_one_summary_keeps_the_others(ask, new_user):
    user = new_user()
    project = new_project(user)
    for city in ("Oslo", "Bergen", "Tromso"):
        ask(user, f"Tell me about {city}", workspace_id=project)
    (target,) = [m for m in summaries(user, project) if "Bergen" in m["content"]]
    assert user.delete(f"/workspaces/{project}/memory/{target['id']}").status_code == 200
    assert len(summaries(user, project)) == 2 and not memory(user, project, "Bergen")


def test_a_member_cannot_remove_what_others_added(ask, new_user):
    owner, member = new_user(), new_user()
    project = new_project(owner)
    owner.post(f"/workspaces/{project}/invite", json={"email": member.email})
    for user in (owner, member):
        ask(user, DECISION, workspace_id=project)
    mine = next(m for m in detail(member, project)["memory_items"] if m["can_change"] and m["memory_type"] == "decision")
    path = f"/workspaces/{project}/memory/{mine['id']}"
    assert member.patch(path, json={"content": "a"}).status_code == 200  # a letter that every summary contains
    assert member.delete(path).status_code == 200
    left = detail(member, project)["memory_items"]
    assert sorted(m["memory_type"] for m in left) == ["decision", "summary"] and not any(m["can_change"] for m in left)
    assert owner.delete(f"/workspaces/{project}/memory/{item(owner, project)['id']}").status_code == 200
    assert detail(owner, project)["memory_items"] == []


@pytest.mark.parametrize(
    "sentence, quoted",
    [
        ("We decided to launch Zephyr on May 1.", True),
        ("We decided to use the very long name " + "Zephyr " * 40, True),  # cut short in the summary
        ("The user prefers dark mode for every single dashboard.", False),
        ("a", False),
    ],
)
def test_which_summaries_quote_a_sentence(sentence, quoted):
    said = sentence if quoted else "The user prefers dark mode for every single phone app."
    summary = extract_workspace_memory_items(said, "Noted.", "Launch")[0]
    assert summary["memory_type"] == "summary"
    assert is_quoted(sentence, summary["content"]) is quoted
