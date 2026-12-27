"""What the app remembers about a person: right, only theirs, and gone once forgotten. On SQLite and on Postgres."""
import pytest

from gpt_project import api
from tests.test_project_memory import ask, new_project, new_user, prompts  # noqa: F401  (fixtures)

FACT = "I love Quokka pancakes"


def remembered(user):
    return user.get("/memory").json()["memory"]


def forget(user, *keys):
    assert user.post("/memory/forget", json={"keys": list(keys)}).status_code == 200


def chats(user):
    return [c["conversation_id"] for c in user.get("/conversations").json()["conversations"]]


@pytest.mark.parametrize("keys", [(), ("facts", "name")])
def test_forgotten_facts_do_not_come_back_from_an_old_chat(ask, new_user, keys):  # noqa: F811
    user = new_user()
    ask(user, f"My name is Ada. {FACT}")
    (chat,) = chats(user)
    assert remembered(user)["name"] == "Ada" and remembered(user)["facts"] == [FACT]
    forget(user, *keys)
    prompt = ask(user, "What should I cook?", conversation_id=chat)
    assert "Known user facts" not in prompt and "Name: Ada" not in prompt
    assert not remembered(user).get("facts") and not remembered(user).get("name")


def test_forgetting_while_an_answer_is_being_written(prompts, new_user, monkeypatch):  # noqa: F811
    user = new_user()
    assert user.post("/chat/stream", json={"message": FACT}).status_code == 200
    account = api.storage.get_user_by_email(user.email)["id"]

    def chat_stream(messages, model=None, **_):
        api.storage.upsert_user_memory(account, {})  # what /memory/forget does
        return iter(["Noted."])

    monkeypatch.setattr(api.llm, "chat_stream", chat_stream)
    assert user.post("/chat/stream", json={"message": "I live in Oslo"}).status_code == 200
    assert remembered(user)["facts"] == ["I live in Oslo"]


def test_facts_are_shared_between_general_chats(ask, new_user):  # noqa: F811
    user = new_user()
    ask(user, FACT)
    (first,) = chats(user)
    ask(user, "I live in Oslo")
    prompt = ask(user, "Where am I?", conversation_id=first)
    assert f"  - {FACT}" in prompt and "  - I live in Oslo" in prompt
    assert remembered(user)["facts"] == [FACT, "I live in Oslo"]


@pytest.mark.parametrize("route", ["claim", "claim_many"])
def test_what_a_guest_said_moves_to_the_account_with_the_chat(ask, new_user, client, route):  # noqa: F811
    client.cookies.clear()
    ask(client, f"My name is Ada. {FACT}")
    (chat,) = [c["conversation_id"] for c in api.storage.list_conversations()]
    assert f"  - {FACT}" in ask(client, "What should I cook?", conversation_id=chat)  # a guest chat remembers by itself
    user = new_user()
    ask(user, "My name is Grace. I live in Oslo")
    body = {"conversation_id": chat} if route == "claim" else {"conversation_ids": [chat]}
    assert user.post(f"/conversations/{route}", json=body).status_code == 200
    assert remembered(user)["name"] == "Grace"  # the account knows better
    assert sorted(remembered(user)["facts"]) == sorted([FACT, "I live in Oslo"])
    forget(user)
    user.post(f"/conversations/{route}", json=body)  # the page may ask again; the chat is already theirs
    assert not remembered(user).get("facts")


def test_nobody_gets_facts_by_claiming_a_chat_that_is_not_a_guest_chat(ask, new_user):  # noqa: F811
    owner, stranger = new_user(), new_user()
    ask(owner, FACT)
    for route, body in (("claim", {"conversation_id": chats(owner)[0]}), ("claim_many", {"conversation_ids": chats(owner)})):
        stranger.post(f"/conversations/{route}", json=body)
    assert not remembered(stranger).get("facts")


def test_an_untouched_project_chat_learns_nothing_about_the_user(ask, new_user):  # noqa: F811
    user = new_user()
    ask(user, FACT, workspace_id=new_project(user))
    assert not remembered(user).get("facts")


@pytest.mark.parametrize("text, name", [
    ("My name is Ada", "Ada"),
    ("hi, my name is ada and I need help", "ada"),
    ("my name's Zoë!", "Zoë"),
    ("My name is O'Brien.", "O'Brien"),
    ("My name is Anne-Marie", "Anne-Marie"),
    ("I'm tired", None),
    ("I am acquiring Initech next month", None),
    ("I'm HIV positive", None),
    ("i'm not sure what to do", None),
    ("My name is not on the list", None),
    ("My name is spelled wrong here", None),
    ("My name is on the form", None),
])
def test_what_counts_as_a_name(text, name):
    assert api.chat_service._extract_name(text) == name
