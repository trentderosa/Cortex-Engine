"""Citations end to end: saved with the answer, shown on reload, and never a way into someone else's files."""
import json
import sqlite3

import pytest

from cortex_engine import api
from cortex_engine.core.chat_service import ChatService
from cortex_engine.core.storage import ChatStorage
from tests.test_attachments import make_pdf

PDF = make_pdf([["Opening page."], ["The launch budget is 88,400 dollars."]])
ANSWER = "The budget is $88,400 [Simmer Proposal.pdf, p. 2]. Also [Simmer Proposal.pdf, p. 9]."


@pytest.fixture
def answer(monkeypatch):
    def set_answer(text):
        monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: text)
        monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter([text]))

    set_answer(ANSWER)
    return set_answer


def upload(client, name="Simmer Proposal.pdf", payload=PDF, **data):
    response = client.post("/upload", files={"file": (name, payload, "application/pdf")}, data=data)
    assert response.status_code == 200, response.text
    return response.json()["conversation_id"]


def chat(client, conversation, endpoint="/chat", message="What is the budget?"):
    response = client.post(endpoint, json={"message": message, "conversation_id": conversation})
    assert response.status_code == 200, response.text
    if endpoint == "/chat":
        return response.json()
    done = next(e for e in response.text.split("\n\n") if e.startswith("event: done"))
    return json.loads(done.split("data:", 1)[1])


def passage(client, conversation, message_id, index=0):
    return client.get(f"/conversations/{conversation}/messages/{message_id}/citations/{index}")


@pytest.mark.parametrize("endpoint", ["/chat", "/chat/stream"])
def test_citation_opens_the_exact_passage_and_survives_reload(api_client, answer, endpoint):
    conversation = upload(api_client)
    result = chat(api_client, conversation, endpoint)
    assert result["answer"] == ANSWER
    (citation,) = result["citations"]  # page 9 does not exist, so it is not offered as a source
    assert citation == {"index": 0, "group": 0, "text": "[Simmer Proposal.pdf, p. 2]", "label": "Simmer Proposal.pdf, p. 2"}
    opened = passage(api_client, conversation, result["message_id"])
    assert opened.json() == {"label": "Simmer Proposal.pdf, p. 2", "text": "The launch budget is 88,400 dollars.", "mark": [0, 36]}
    saved = api_client.get(f"/conversations/{conversation}").json()["messages"][-1]
    assert (saved["id"], saved["citations"]) == (result["message_id"], result["citations"])
    assert passage(api_client, conversation, result["message_id"], 1).status_code == 404
    assert passage(api_client, conversation, result["message_id"], -1).status_code == 404


def test_a_message_of_another_chat_is_not_reachable(api_client, answer):
    first = upload(api_client)
    message_id = chat(api_client, first)["message_id"]
    second = upload(api_client)
    assert passage(api_client, second, message_id).status_code == 404


def test_passages_need_access_to_the_chat(api_client, answer):
    store = api.storage
    owner, other = (int(store.create_user(f"{n}@cite.example", "password123")["id"]) for n in ("owner", "other"))
    conversation = store.create_conversation(user_id=owner)
    file_id = store.add_uploaded_file(conversation, "a.txt", "text/plain", "secret text")
    citation = {"group": 0, "text": "[a.txt, part 1]", "label": "a.txt, part 1", "source": "upload", "file_id": file_id, "ordinal": 0}
    message_id = store.add_message(conversation, "assistant", "x [a.txt, part 1]", [citation])

    def status(user_id):
        api_client.cookies.clear()
        headers = {"Authorization": f"Bearer {store.create_session(user_id)}"} if user_id else {}
        response = api_client.get(f"/conversations/{conversation}/messages/{message_id}/citations/0", headers=headers)
        return response.status_code, "secret text" in response.text

    assert status(owner) == (200, True)
    assert status(other)[0] in (403, 404) and not status(other)[1]
    assert status(None)[0] in (401, 403, 404) and not status(None)[1]


def test_private_note_cited_in_a_project_chat_opens_only_for_its_owner(api_client):
    store = api.storage
    owner, member = (int(store.create_user(f"{n}@note.example", "password123")["id"]) for n in ("owner", "member"))
    project = store.create_workspace("Heron", owner)["id"]
    store.add_workspace_member(project, member)
    conversation = store.create_conversation(user_id=owner, workspace_id=project)
    note = store.add_user_knowledge_file(owner, "n.txt", "private words")
    file_id = note["id"] if isinstance(note, dict) else note
    citation = {"group": 0, "text": "[n.txt, part 1]", "label": "n.txt, part 1", "source": "knowledge", "file_id": file_id, "ordinal": 0}
    message_id = store.add_message(conversation, "assistant", "x [n.txt, part 1]", [citation])
    for user_id, expected in ((owner, 200), (member, 403)):
        api_client.cookies.clear()
        response = api_client.get(
            f"/conversations/{conversation}/messages/{message_id}/citations/0",
            headers={"Authorization": f"Bearer {store.create_session(user_id)}"},
        )
        assert response.status_code == expected and ("private words" in response.text) == (expected == 200)


def test_who_can_read_which_file(tmp_path):
    store = ChatStorage(tmp_path / "a.db")
    one, two = (int(store.create_user(f"{n}@x.example", "password123")["id"]) for n in ("one", "two"))
    project = store.create_workspace("Heron", one)["id"]
    elsewhere = store.create_workspace("Other", two)["id"]
    chat_a = store.create_conversation(user_id=one, workspace_id=project)
    chat_b = store.create_conversation(user_id=two, workspace_id=project)
    private = store.create_conversation(user_id=one)
    upload_a = store.add_uploaded_file(chat_a, "a.txt", "text/plain", "a")
    upload_private = store.add_uploaded_file(private, "p.txt", "text/plain", "p")
    shared = store.add_user_knowledge_file(one, "s.txt", "s", workspace_id=project)
    foreign = store.add_user_knowledge_file(two, "f.txt", "f", workspace_id=elsewhere)
    note = store.add_user_knowledge_file(one, "n.txt", "n")
    ids = [r["id"] if isinstance(r, dict) else r for r in (shared, foreign, note)]

    def can(source, file_id, conversation, user):
        return store.can_read_document(source, file_id, conversation, user)

    assert can("upload", upload_a, chat_b, two) and can("knowledge", ids[0], chat_b, two)
    assert not can("upload", upload_private, chat_a, one)
    assert not can("knowledge", ids[1], chat_a, one)
    assert can("knowledge", ids[2], chat_a, one) and not can("knowledge", ids[2], chat_a, two)
    assert not can("knowledge", ids[2], chat_a, None)
    assert {r["filename"] for r in store.list_project_documents(project, chat_b, 9)} == {"a.txt", "s.txt"}
    assert [r["filename"] for r in store.list_personal_documents(one, 9)] == ["n.txt"]
    assert store.list_personal_documents(two, 9) == []


def test_passages_are_deleted_with_their_file(tmp_path):
    path = tmp_path / "a.db"
    store = ChatStorage(path)
    user = int(store.create_user("d@x.example", "password123")["id"])
    keep, drop = store.create_conversation(user_id=user), store.create_conversation(user_id=user)
    for conversation in (keep, drop):
        store.add_uploaded_file(conversation, "a.txt", "text/plain", "hello world")
    note = store.add_user_knowledge_file(user, "n.txt", "note")
    note_id = note["id"] if isinstance(note, dict) else note

    def rows():
        with sqlite3.connect(path) as conn:
            return sorted(r[0] for r in conn.execute("SELECT source FROM document_chunks"))

    assert rows() == ["knowledge", "upload", "upload"]
    store.delete_conversation(drop)
    store.delete_user_knowledge_file(note_id, user)
    assert rows() == ["upload"]


def test_files_from_before_passages_existed_are_indexed_when_needed(tmp_path):
    path = tmp_path / "old.db"
    store = ChatStorage(path)
    file_id = store.add_uploaded_file(store.create_conversation(), "a.txt", "text/plain", "hello world")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE document_chunks")
        conn.execute("ALTER TABLE messages DROP COLUMN citations")
    store = ChatStorage(path)
    first = store.get_document_chunks("upload", file_id)
    assert len(first) == 1 and store.get_document_chunks("upload", file_id) == first
    note = store.add_user_knowledge_file(1, "n.txt", "a note")
    note_id = note["id"] if isinstance(note, dict) else note
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM document_chunks")
    assert [c.terms for c in store.get_document_chunks("knowledge", note_id)] == ["not"]  # the stem of "note"


@pytest.mark.parametrize("text", [
    "It costs 5 [Simmer Proposal.pdf, p. 6].", "See [Deck v2.pptx, Slide 8]; also [a.b.docx, part 3].", "Open notes.txt first.",
])
def test_tidying_an_answer_leaves_citations_alone(text):
    assert ChatService.__new__(ChatService)._normalize_response_punctuation(text) == text


def test_fake_page_marker_inside_a_pdf_does_not_move_pages(api_client, answer):
    conversation = upload(api_client, payload=make_pdf([["Start", "", "[Page 2]", "Fake"], ["Real second page"]]))
    file_id = api.storage.list_attached_documents(conversation)[0]["id"]
    text = api.storage.get_document_text("upload", file_id)
    chunks = api.storage.get_document_chunks("upload", file_id)
    assert [(c.number, "Real" in text[c.start:c.end]) for c in chunks] == [(1, False), (2, True)]


def test_word_tables_and_headings_are_read(api_client):
    from io import BytesIO

    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_heading("Costs", level=1)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Hosting", "42 dollars"
    document.add_paragraph("After the table.")
    out = BytesIO()
    document.save(out)
    upload_file = type("Upload", (), {"filename": "a.docx", "content_type": ""})()
    assert api._extract_uploaded_content(upload_file, out.getvalue()) == "# Costs\nHosting | 42 dollars\nAfter the table."
