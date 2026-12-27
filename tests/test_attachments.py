"""How much attached text reaches the model, and what the model is told about the rest."""
import sqlite3

import pytest

from gpt_project import api
from gpt_project.core import attachments
from gpt_project.core.attachments import build_attachment_context, excerpt, split_for_storage
from gpt_project.core.config import AttachmentLimits, LLMConfigError, resolve_attachment_limits, resolve_llm_settings
from gpt_project.core.storage import ChatStorage
from tests.test_wrapup import make_pptx, para, shape

HOSTED = {"LOCAL_ONLY": "false", "LLM_PROVIDER": "openai"}
LOCAL_LIMIT = 24_000


def make_pdf(pages):
    """A minimal valid PDF, one line of text per entry in each page's list."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        text = " ".join(f"({line}) Tj 0 -14 Td" for line in lines)
        stream = f"BT /F1 12 Tf 40 760 Td {text} ET"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objects)} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>"
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF"
    return out.encode("latin-1")


def deck(slides, filler):
    trees = [shape(para(f"Topic {n}"), ph="title") + shape(para(f"FACT-{n}. " + "word " * filler)) for n in range(1, slides + 1)]
    return make_pptx(trees, notes={slides - 1: shape(para("NOTE-LAST"), ph="body")})


def pdf(pages, lines):
    return make_pdf([[f"FACT-{n}."] + ["some words that fill the line"] * lines for n in range(1, pages + 1)])


@pytest.fixture
def ask(api_client, monkeypatch):
    """Upload files to one conversation, ask a question, and return the prompt the model received."""
    prompts = []

    def fake_chat(messages, model=None, **_):
        prompts.append(messages[-1]["content"])
        return "ok"

    def fake_stream(messages, model=None, **_):
        prompts.append(messages[-1]["content"])
        yield "ok"

    monkeypatch.setattr(api.llm, "chat", fake_chat)
    monkeypatch.setattr(api.llm, "chat_stream", fake_stream)

    def run(*files, endpoint="/chat"):
        conversation_id = None
        for name, payload, media_type in files:
            data = {"conversation_id": conversation_id} if conversation_id else {}
            response = api_client.post("/upload", files={"file": (name, payload, media_type)}, data=data)
            assert response.status_code == 200, response.text
            conversation_id = response.json()["conversation_id"]
        prompts.clear()
        response = api_client.post(endpoint, json={"message": "What is on the last one?", "conversation_id": conversation_id})
        assert response.status_code == 200, response.text
        return next(p for p in prompts if "User question:" in p)

    return run


@pytest.mark.parametrize("endpoint", ["/chat", "/chat/stream"])
@pytest.mark.parametrize(
    "name, payload, media_type, last",
    [
        ("deck.pptx", deck(12, 100), api.PPTX_MEDIA_TYPE, "NOTE-LAST"),
        ("report.pdf", pdf(12, 30), "application/pdf", "FACT-12."),
    ],
    ids=["pptx", "pdf"],
)
def test_whole_file_reaches_the_model_when_it_fits(ask, endpoint, name, payload, media_type, last):
    prompt = ask((name, payload, media_type), endpoint=endpoint)
    assert all(f"FACT-{n}." in prompt for n in range(1, 13))
    assert last in prompt
    assert "[TRUNCATED" not in prompt and "[Reminder" not in prompt


@pytest.mark.parametrize(
    "name, payload, media_type",
    [
        ("deck.pptx", deck(40, 300), api.PPTX_MEDIA_TYPE),
        ("report.pdf", pdf(60, 45), "application/pdf"),
    ],
    ids=["pptx", "pdf"],
)
def test_long_file_is_cut_with_the_exact_count(ask, name, payload, media_type):
    prompt = ask((name, payload, media_type))
    upload = type("Upload", (), {"filename": name, "content_type": media_type})()
    total = len(api._extract_uploaded_content(upload, payload))
    assert total > LOCAL_LIMIT
    notice = (
        f"[TRUNCATED: only the first 24,000 of {total:,} characters of {name} are shown. "
        f"{total - LOCAL_LIMIT:,} characters after this point were omitted.]"
    )
    before, shown, after = prompt.split(notice)
    assert len(shown.strip("\n")) == pytest.approx(LOCAL_LIMIT, abs=2)
    assert "Never say that a cut file lacks" in before
    assert "[Reminder: at least one file above was cut." in after
    assert "FACT-10." in shown
    assert "NOTE-LAST" not in prompt and "FACT-60." not in prompt


def test_pdf_pages_are_numbered_and_unreadable_ones_named(ask):
    prompt = ask(("scan.pdf", make_pdf([["First"], [], ["Third"]]), "application/pdf"))
    assert "[Page 1]\nFirst" in prompt
    assert "[Page 2]\n(no readable text on this page)" in prompt
    assert "[Page 3]\nThird" in prompt


def test_count_is_exact_beyond_the_stored_part(ask):
    prompt = ask(("big.txt", b"a" * 150_000, "text/plain"))
    assert "first 24,000 of 150,000 characters of big.txt" in prompt
    assert "126,000 characters after this point were omitted" in prompt


def test_files_share_a_total_budget_and_every_cut_is_announced(ask):
    prompt = ask(*[(f"f{n}.txt", "abcd"[n - 1].encode() * 20_000, "text/plain") for n in range(1, 5)])
    assert "a" * 100 not in prompt and "first 0 of 20,000 characters of f1.txt" in prompt
    assert "first 8,000 of 20,000 characters of f2.txt" in prompt
    assert "c" * 20_000 in prompt and "d" * 20_000 in prompt


def row(name, text, total="same"):
    return {"filename": name, "media_type": "text/plain", "extracted_text": text, "total_chars": len(text) if total == "same" else total}


@pytest.mark.parametrize("char, shown", [("7", 3_000), ("字", 3_000), ("😀", 1_000), ("A", 5_000), ("a", 9_990)])
def test_token_heavy_text_is_cut_sooner(char, shown):
    files = [row("f.txt", char * 9_990)]
    overhead = attachments.estimate_tokens(attachments._render(files, AttachmentLimits(24_000, 48_000), [], 0))
    limits = AttachmentLimits(24_000, 48_000, context_tokens=attachments.RESERVED_TOKENS + overhead + 4_000)
    context = build_attachment_context(files, limits, other_tokens=1_000)
    assert char * shown in context and char * (shown + 1) not in context
    assert ("[TRUNCATED" in context) == (shown < 9_990)


@pytest.mark.parametrize("endpoint", ["/chat", "/chat/stream"])
def test_prompt_never_overflows_the_window(api_client, monkeypatch, endpoint):
    """Everything large at once, measured on the messages the model really receives."""
    sent = []
    monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: sent.append(messages) or "ok")
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter([sent.append(messages) or "ok"]))
    conversation = api.storage.create_conversation()
    for n in range(38):
        name = f"{n} " + "quarterly numbers 2026 " * 7 + ".csv"
        api.storage.add_uploaded_file(conversation, name, "text/csv", "1234567890" * 3_000, 30_000)
    for n in range(8):
        api.storage.add_message(conversation, "user", f"{n}" + "h" * 1_400)
    api.storage.upsert_user_profile(conversation, {"facts": [f"I like {n} " + "4821, " * 1_000 for n in range(8)]})
    question = "I love these. Check these totals: " + "4821, " * 900
    response = api_client.post(endpoint, json={"message": question, "conversation_id": conversation})
    assert response.status_code == 200, response.text
    messages = next(m for m in sent if "User question:" in m[-1]["content"])
    total = sum(attachments.estimate_tokens(m["content"]) for m in messages)
    assert 25_000 < total < 32_768 - 2_048 - 1_500
    assert "[TRUNCATED" in messages[-1]["content"] and "[NOT SHOWN: 30 older" in messages[-1]["content"]


def test_skipped_files_are_counted_and_named(ask):
    prompt = ask(*[(f"f{n}.txt", b"x", "text/plain") for n in range(1, 16)])
    assert "[NOT SHOWN: 7 older attached file(s) were left out entirely: f7.txt, f6.txt, f5.txt, f4.txt, f3.txt, f2.txt, f1.txt]" in prompt


@pytest.mark.parametrize("endpoint", ["/chat", "/chat/stream"])
def test_regenerated_answers_still_see_the_file(api_client, monkeypatch, endpoint):
    prompts = []

    def fake_chat(messages, model=None, **_):
        prompts.append(messages[-1]["content"])
        return "As of my last update, I am not sure."

    monkeypatch.setattr(api.llm, "chat", fake_chat)
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter([fake_chat(messages)]))
    upload = api_client.post("/upload", files={"file": ("plan.txt", b"FACT-IN-FILE", "text/plain")}).json()
    body = {"message": "What is the latest news in this file today?", "conversation_id": upload["conversation_id"]}
    assert api_client.post(endpoint, json=body).status_code == 200
    answers = [p for p in prompts if "User question:" in p or "Question: What is the latest" in p]
    assert len(answers) >= 3
    assert all("FACT-IN-FILE" in p for p in answers)


def test_old_upload_cut_at_6000_says_the_rest_is_unknown():
    limits = AttachmentLimits(24_000, 48_000)
    old = build_attachment_context([row("old.pdf", "x" * 6000, None)], limits)
    assert "the number omitted is unknown" in old
    assert "[TRUNCATED" not in build_attachment_context([row("short.pdf", "x" * 5999, None)], limits)
    assert "[TRUNCATED" not in build_attachment_context([row("new.pdf", "x" * 6000)], limits)


def test_excerpt_and_storage_split():
    assert excerpt("n.txt", "abc", 5, 3) == "abc"
    assert "first 2 of 3 characters of n.txt" in excerpt("n.txt", "abc", 2, 3)
    stored, total = split_for_storage("x" * (attachments.MAX_STORED_CHARS + 5))
    assert (len(stored), total) == (attachments.MAX_STORED_CHARS, attachments.MAX_STORED_CHARS + 5)


def limits_for(env):
    limits = resolve_attachment_limits(env, resolve_llm_settings(env))
    return limits.per_file, limits.total


def test_limits_by_mode():
    assert limits_for({}) == (24_000, 48_000)
    assert limits_for(HOSTED) == (16_000, 48_000)
    assert limits_for({"ATTACHMENT_MAX_CHARS": "40000"}) == (40_000, 48_000)
    assert resolve_attachment_limits({}, resolve_llm_settings({})).context_tokens == 32_768
    assert resolve_attachment_limits(HOSTED, resolve_llm_settings(HOSTED)).context_tokens is None
    assert limits_for({**HOSTED, "ATTACHMENT_MAX_CHARS": "90000"}) == (90_000, 90_000)
    with pytest.raises(LLMConfigError):
        limits_for({"ATTACHMENT_MAX_CHARS": "0"})


def test_personal_and_workspace_notes_announce_cuts(tmp_path, monkeypatch):
    store = ChatStorage(tmp_path / "notes.db")
    monkeypatch.setattr(api, "storage", store)
    user = store.create_user("notes@example.com", "password123")
    user_id = int(user["id"]) if isinstance(user, dict) else int(user)
    workspace = store.create_workspace("Heron", user_id)
    store.add_user_knowledge_file(user_id, "mine.txt", "budget " * 500, total_chars=3500)
    notes = api._build_personal_knowledge_context(user_id)
    assert "first 2,000 of 3,500 characters of mine.txt" in notes and "NOT SHOWN" not in notes

    conversation = store.create_conversation(user_id=user_id, workspace_id=workspace["id"])
    store.add_uploaded_file(conversation, "plan.pdf", "application/pdf", "budget " * 1500, total_chars=20_000)
    context, _ = api._build_workspace_context_block(workspace, "budget")
    assert "first 260 of 20,000 characters of plan.pdf" in context
    api._ingest_workspace_file_memory(workspace, user_id, conversation, "plan.pdf", "Budget is set. Then much more.")
    context, _ = api._build_workspace_context_block(workspace, "budget")
    assert "- [file] (opening excerpt only, not the whole file) plan.pdf: Budget is set." in context
    for n in range(6):
        store.add_user_knowledge_file(user_id, f"n{n}.txt", "x", total_chars=1)
    assert "[NOT SHOWN: 2 older note file(s) were left out entirely.]" in api._build_personal_knowledge_context(user_id)


def test_existing_database_gains_the_column_without_losing_files(tmp_path):
    path = tmp_path / "old.db"
    store = ChatStorage(path)
    conversation = store.create_conversation()
    store.add_uploaded_file(conversation, "a.txt", "text/plain", "hello")
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE uploaded_files DROP COLUMN total_chars")
        conn.execute("ALTER TABLE user_knowledge_files DROP COLUMN total_chars")
    for _ in range(2):
        rows = ChatStorage(path).get_uploaded_files(conversation)
    assert (rows[0]["extracted_text"], rows[0]["total_chars"]) == ("hello", None)


def test_two_processes_starting_together_both_succeed(tmp_path):
    """The other process adds the column after this one has looked for it."""

    class LateLook(sqlite3.Connection):
        def execute(self, sql, *args):
            return super().execute("SELECT 1 AS name WHERE 0" if sql == "PRAGMA table_info(uploaded_files)" else sql, *args)

    class Racing(ChatStorage):
        def _connect(self):
            conn = sqlite3.connect(self.db_path, factory=LateLook)
            conn.row_factory = sqlite3.Row
            return conn

    ChatStorage(tmp_path / "race.db")
    store = Racing(tmp_path / "race.db")
    assert store.get_uploaded_files(store.create_conversation()) == []
