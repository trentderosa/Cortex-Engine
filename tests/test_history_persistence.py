"""Sign in, chat, see the chat in the history, restart, and still see it. On SQLite and on Postgres."""
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cortex_engine import api
from cortex_engine.core.config import BASE_DIR
from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email

SECOND = "And tomorrow?"


@pytest.fixture
def store(open_store, monkeypatch):
    monkeypatch.setattr(api, "storage", open_store())
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter(["It is ", "sunny."]))
    monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: "Weather chat")
    return api.storage


def sign_in(client):
    account = {"email": unique_email(), "password": DEFAULT_TEST_PASSWORD}
    assert client.post("/auth/register", json=account).status_code == 200
    client.cookies.clear()
    response = client.post("/auth/login", json=account)
    assert response.status_code == 200
    assert client.cookies.get(api.SESSION_COOKIE_NAME)  # from here on only the cookie identifies the user
    return account


def stream(client, message="Tell me a story", **body):
    response = client.post("/chat/stream", json={"message": message, **body})
    assert response.status_code == 200, response.text
    events = dict(part.split("\ndata: ", 1) for part in response.text.strip().split("\n\n"))
    assert "event: error" not in events, events
    return json.loads(events["event: done"])


def history(client, **params):
    response = client.get("/conversations", params=params)
    assert response.status_code == 200, response.text
    return response.json()["conversations"]


def contents(client, conversation):
    return [(m["role"], m["content"]) for m in client.get(f"/conversations/{conversation}").json()["messages"]]


def test_a_new_chat_is_in_the_history_at_once(client, store):
    sign_in(client)
    assert history(client) == []
    done = stream(client)
    (item,) = history(client)
    assert (item["conversation_id"], item["title"]) == (done["conversation_id"], "Weather chat")
    assert contents(client, item["conversation_id"]) == [("user", "Tell me a story"), ("assistant", done["answer"])]
    stream(client, SECOND, conversation_id=item["conversation_id"])
    assert len(history(client)) == 1
    assert client.get("/auth/me").json()["usage_last_hour"] == 2


def test_project_chats_are_in_the_project_history_at_once(client, store):
    sign_in(client)
    project = client.post("/workspaces", json={"name": "Launch"}).json()["id"]
    done = stream(client, workspace_id=project)
    assert done["workspace_id"] == project
    assert [c["conversation_id"] for c in history(client, workspace_id=project)] == [done["conversation_id"]]


def test_session_and_chats_survive_a_restart(client, store, open_store, monkeypatch):
    account = sign_in(client)
    first = stream(client)["conversation_id"]
    before = contents(client, first)
    monkeypatch.setattr(api, "storage", open_store())
    assert api.storage is not store
    assert client.get("/auth/me").json()["user"]["email"] == account["email"]
    assert [c["conversation_id"] for c in history(client)] == [first]
    assert contents(client, first) == before
    stream(client, SECOND, conversation_id=first)
    assert len(contents(client, first)) == 4


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("POST", "/chat/stream", {"json": {"message": "hi"}}),
        ("POST", "/chat", {"json": {"message": "hi"}}),
        ("POST", "/upload", {"files": {"file": ("a.txt", b"text", "text/plain")}}),
        ("POST", "/conversations", {}),
        ("GET", "/conversations", {}),
        ("GET", "/auth/me", {}),
    ],
)
def test_an_ended_session_is_reported_and_never_saved_as_a_guest_chat(client, store, method, path, body):
    """The original bug: with the session gone, the chat was saved without an owner and the history was 200 []."""
    sign_in(client)
    with store._connect() as conn:
        conn.execute("DELETE FROM user_sessions")
    response = client.request(method, path, **body)
    assert response.status_code == 401
    assert "session has ended" in response.json()["detail"]
    assert store.list_conversations() == []
    assert not client.cookies.get(api.SESSION_COOKIE_NAME)  # forgotten, so the browser can go on as a guest
    assert client.get("/conversations").json() == {"conversations": []}


def test_an_answer_that_cannot_be_saved_is_an_error(client, store, monkeypatch):
    sign_in(client)

    def fail(*_):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "add_turn", fail)
    text = client.post("/chat/stream", json={"message": "hi"}).text
    assert "event: error" in text and "could not be saved" in text
    assert "event: done" not in text and "locked" not in text


def test_a_turn_is_saved_whole_or_not_at_all(store, monkeypatch):
    chat = store.create_conversation()
    with pytest.raises(TypeError):
        store.add_turn(chat, "question", "answer", [{"not": {"json"}}])
    assert store.get_messages(chat) == []


def test_a_page_that_looks_signed_in_but_has_no_cookie_is_told(client, store):
    """For example after signing out in another tab."""
    response = client.post("/chat/stream", json={"message": "hi"}, headers={"X-Signed-In": "1"})
    assert response.status_code == 401
    assert store.list_conversations() == []
    assert client.post("/chat/stream", json={"message": "hi"}).status_code == 200  # a guest


def test_other_accounts_and_projects_stay_private(client, store):
    sign_in(client)
    projects = [client.post("/workspaces", json={"name": name}).json()["id"] for name in "AB"]
    chat, project_chat = stream(client)["conversation_id"], stream(client, workspace_id=projects[0])["conversation_id"]
    assert history(client, workspace_id=projects[1]) == []
    client.cookies.clear()
    sign_in(client)
    assert history(client) == history(client, include_ids=f"{chat},{project_chat}") == []
    for conversation in (chat, project_chat):
        assert client.get(f"/conversations/{conversation}").status_code == 403
        assert client.delete(f"/conversations/{conversation}").status_code == 403
        assert client.post("/chat/stream", json={"message": "hi", "conversation_id": conversation}).status_code == 403
    assert client.get("/conversations", params={"workspace_id": projects[0]}).status_code == 403


def test_files_can_be_added_to_a_project(client, store):
    sign_in(client)
    project = client.post("/workspaces", json={"name": "Launch"}).json()["id"]
    file = {"file": ("plan.txt", b"The launch is in May.", "text/plain")}
    assert client.post("/knowledge", files=file, data={"workspace_id": project}).status_code == 200
    detail = client.get(f"/workspaces/{project}").json()
    assert [f["filename"] for f in detail["files"]] == ["plan.txt"]
    assert detail["summary"]["summary_text"]


def test_an_email_with_a_hidden_character_is_not_someone_elses(client, store):
    account = sign_in(client)
    for email in (account["email"].replace("@", "\x00@"), account["email"] + "\x00"):
        assert client.post("/auth/login", json={**account, "email": email}).status_code == 401
        assert store.create_password_reset_token(email) is None


@pytest.mark.parametrize("limit", [-1, 0, 10**30])
def test_odd_list_limits_are_harmless(client, store, limit):
    sign_in(client)
    stream(client)
    assert len(history(client, limit=limit)) == 1


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_deleting_a_chat_right_after_the_answer_was_saved_keeps_the_reply(client, store, monkeypatch, path):
    sign_in(client)
    save = store.add_turn

    def save_then_delete(conversation, *args):
        ids = save(conversation, *args)
        store.delete_conversation(conversation)
        return ids

    monkeypatch.setattr(store, "add_turn", save_then_delete)
    response = client.post(path, json={"message": "hi"})
    assert response.status_code == 200
    assert path == "/chat" or "event: done" in response.text


def test_chat_reports_an_answer_that_cannot_be_saved(client, store, monkeypatch):
    sign_in(client)
    monkeypatch.setattr(store, "add_turn", lambda *_: 1 / 0)
    response = client.post("/chat", json={"message": "hi"})
    assert response.status_code == 503 and "could not be saved" in response.json()["detail"]


def test_registering_one_email_twice_at_once(store):
    email, start = unique_email(), threading.Barrier(4)

    def register(_):
        start.wait()
        try:
            return store.create_user(email, DEFAULT_TEST_PASSWORD)["email"]
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(4) as pool:
        results = sorted(pool.map(register, range(4)))
    assert results == sorted([email] + ["Email is already registered."] * 3)


HOSTED_RUN = """
import json, sys
from starlette.testclient import TestClient
from cortex_engine import api
api.llm.chat_stream = lambda messages, model=None, **_: iter(["Sunny."])
api.llm.chat = lambda messages, model=None, **_: "Weather chat"
api.chat_service.local_only = True  # no news, weather or market lookups
with TestClient(api.app, base_url="https://testserver") as client:
    token = sys.argv[1]
    if token:
        client.cookies.set(api.SESSION_COOKIE_NAME, token)
    else:
        client.post("/auth/register", json={"email": "a@example.com", "password": "correct horse"})
        client.post("/chat/stream", json={"message": "Tell me a story", "use_web_search": False})
    print("RESULT" + json.dumps({
        "token": client.cookies.get(api.SESSION_COOKIE_NAME),
        "me": client.get("/auth/me").json(),
        "titles": [c["title"] for c in client.get("/conversations").json()["conversations"]],
        "database": client.get("/health").json()["database"],
    }))
"""


def test_the_hosted_app_keeps_everything_across_real_restarts(postgres_url, tmp_path):
    """Two separate processes, configured as on Render, with a new empty disk each time."""

    def run(token, disk):
        env = {
            **os.environ, "LOCAL_ONLY": "false", "LLM_PROVIDER": "openai", "RENDER": "true", "DATABASE_URL": postgres_url,
            "DB_PATH": str(tmp_path / disk / "gpt.db"), "ALWAYS_WEB_SEARCH": "false", "APP_BASE_URL": "https://testserver",
        }
        result = subprocess.run([sys.executable, "-c", HOSTED_RUN, token], cwd=BASE_DIR, env=env, capture_output=True, text=True, timeout=90)
        lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT")]
        assert lines, result.stderr[-3000:]
        assert "DATABASE_URL is not set" not in result.stderr
        assert not (tmp_path / disk).exists()  # nothing was written to the disk that Render erases
        return json.loads(lines[0][len("RESULT"):])

    first = run("", "disk1")
    second = run(first["token"], "disk2")
    assert first["database"] == second["database"] == "postgres"
    assert second["me"]["user"] == first["me"]["user"]
    assert second["me"]["usage_last_hour"] == 1
    assert second["titles"] == first["titles"] == ["Weather chat"]
