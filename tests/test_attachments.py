"""How much attached text reaches the model, and what the model is told about the rest."""
import sqlite3

import pytest

from cortex_engine import api
from cortex_engine.core import attachments
from cortex_engine.core.attachments import Document, build_document_context, find_citations, split_for_storage
from cortex_engine.core.config import AttachmentLimits, LLMConfigError, resolve_attachment_limits, resolve_llm_settings
from cortex_engine.core.documents import chunk_document
from cortex_engine.core.storage import ChatStorage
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

    def run(*files, endpoint="/chat", question="What is on the last one?"):
        conversation_id = None
        for name, payload, media_type in files:
            data = {"conversation_id": conversation_id} if conversation_id else {}
            response = api_client.post("/upload", files={"file": (name, payload, media_type)}, data=data)
            assert response.status_code == 200, response.text
            conversation_id = response.json()["conversation_id"]
        prompts.clear()
        response = api_client.post(endpoint, json={"message": question, "conversation_id": conversation_id})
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
    assert "[ONLY PART SHOWN" not in prompt and "[TRUNCATED" not in prompt and "[Reminder" not in prompt


@pytest.mark.parametrize(
    "name, payload, media_type",
    [
        ("deck.pptx", deck(40, 300), api.PPTX_MEDIA_TYPE),
        ("report.pdf", pdf(60, 45), "application/pdf"),
    ],
    ids=["pptx", "pdf"],
)
def test_long_file_gives_the_passages_that_answer_the_question(ask, name, payload, media_type):
    upload = type("Upload", (), {"filename": name, "content_type": media_type})()
    assert len(api._extract_uploaded_content(upload, payload)) > LOCAL_LIMIT
    where = "Slide {}" if name.endswith("pptx") else "p. {}"
    for number in (39, 25, 1):
        prompt = ask((name, payload, media_type), question=f"What does FACT-{number} say?")
        assert f"[{name}, {where.format(number)}]\n" in prompt and f"FACT-{number}." in prompt
        shown = prompt.split(f"=== Attached file: {name} ===")[1].split(f"=== End of {name} ===")[0]
        assert "[ONLY PART SHOWN" in shown and len(shown) < LOCAL_LIMIT * 1.1
        assert "Never say that such a file lacks" in prompt and "[Reminder: at least one file" in prompt


def test_pdf_pages_are_numbered_and_unreadable_ones_named(ask):
    prompt = ask(("scan.pdf", make_pdf([["First"], [], ["Third"]]), "application/pdf"))
    assert "[scan.pdf, p. 1]\nFirst" in prompt
    assert "[scan.pdf, p. 2]\n(no readable text on this page)" in prompt
    assert "[scan.pdf, p. 3]\nThird" in prompt


def test_end_of_a_very_long_file_is_searched(ask):
    text = "filler words go here. " * 20_000 + "The vault code is 7741."
    prompt = ask(("big.txt", text.encode(), "text/plain"), question="What is the vault code?")
    assert "The vault code is 7741." in prompt


def test_text_beyond_what_is_stored_is_announced(ask, monkeypatch):
    monkeypatch.setattr(attachments, "MAX_STORED_CHARS", 1_000)
    prompt = ask(("big.txt", b"a" * 1_500, "text/plain"))
    assert "[TRUNCATED: the last 500 of 1,500 characters of big.txt" in prompt


def test_files_share_a_total_budget(ask):
    files = [(f"f{n}.txt", (f"only{n} " * 3_000).encode(), "text/plain") for n in range(1, 5)]
    prompt = ask(*files, question="Compare these")
    assert all(f"=== Attached file: f{n}.txt ===" in prompt and f"only{n} only{n}" in prompt for n in range(1, 5))
    assert len(prompt) < 60_000


def doc(name, text, total="same", source="upload", file_id=1):
    chunks = chunk_document(name, "", text)
    document = Document(source, file_id, name, "Attached file", len(text), len(text) if total == "same" else total, chunks)
    document.body = text
    return document


def build(attached, question="", library=(), limits=AttachmentLimits(24_000, 48_000), **options):
    return build_document_context(list(attached), list(library), question, limits, lambda d: d.body, **options)


@pytest.mark.parametrize("char", ["7", "字", "😀", "A", "a"])
def test_token_heavy_text_stays_inside_the_window(char):
    limits = AttachmentLimits(24_000, 48_000, context_tokens=attachments.RESERVED_TOKENS + 6_000)
    context = build([doc("f.txt", char * 9_990)], limits=limits, other_tokens=1_000)
    assert char * 900 in context.text
    assert attachments.estimate_tokens(context.text) <= 5_000


@pytest.mark.parametrize("endpoint", ["/chat", "/chat/stream"])
def test_prompt_never_overflows_the_window(api_client, monkeypatch, endpoint):
    """Everything large at once, measured on the messages the model really receives."""
    sent = []
    monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: sent.append(messages) or "ok")
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter([sent.append(messages) or "ok"]))
    conversation = api.storage.create_conversation()
    for n in range(38):
        name = f"{n} " + "quarterly numbers 2026 " * 7 + ".csv"
        api.storage.add_uploaded_file(conversation, name, "text/csv", "1234567890 " * 2_700, 29_700)
    for n in range(8):
        api.storage.add_message(conversation, "user", f"{n}" + "h" * 1_400)
    api.storage.upsert_user_profile(conversation, {"facts": [f"I like {n} " + "4821, " * 1_000 for n in range(8)]})
    question = "I love these. Check these totals: " + "4821, " * 900
    response = api_client.post(endpoint, json={"message": question, "conversation_id": conversation})
    assert response.status_code == 200, response.text
    messages = next(m for m in sent if "User question:" in m[-1]["content"])
    total = sum(attachments.estimate_tokens(m["content"]) for m in messages)
    assert 18_000 < total < 32_768 - 2_048 - 1_500 - 4_096  # the model thinks too
    assert "[ONLY PART SHOWN" in messages[-1]["content"] and "[NOT SHOWN: " in messages[-1]["content"]


def test_files_past_the_limit_are_counted_and_named(ask, monkeypatch):
    monkeypatch.setattr(api, "MAX_ATTACHED_FILES", 2)
    prompt = ask(*[(f"f{n}.txt", b"x", "text/plain") for n in range(1, 5)])
    assert "[NOT SHOWN: 2 attached file(s) were left out entirely: f2.txt, f1.txt]" in prompt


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
    assert "how much is missing is unknown" in build([doc("old.pdf", "x" * 6000, None)]).text
    assert "[TRUNCATED" not in build([doc("short.pdf", "x" * 5999, None)]).text
    assert "[TRUNCATED" not in build([doc("new.pdf", "x" * 6000)]).text


def test_storage_split():
    stored, total = split_for_storage("x" * (attachments.MAX_STORED_CHARS + 5))
    assert (len(stored), total) == (attachments.MAX_STORED_CHARS, attachments.MAX_STORED_CHARS + 5)


LONG = "\n\n".join(f"[Page {n}]\nTopic{n} is described here. " + "common filler words. " * 60 for n in range(1, 81))


def pages(context):
    return {p.chunk.number for p in context.passages}


@pytest.mark.parametrize("question, expected", [
    ("What is topic77?", {77}), ("Summarize page 41", {41}), ("compare pages 60-62", {60, 61, 62}), ("what does the last page say", {80}),
])
def test_right_pages_are_picked(question, expected):
    assert expected <= pages(build([doc("long.pdf", LONG)], question))


def test_vague_question_samples_the_whole_file():
    shown = pages(build([doc("long.pdf", LONG)], "Summarize this please"))
    assert {1, 80} <= shown and all(shown & set(range(n, n + 20)) for n in (1, 21, 41, 61))


def test_follow_up_keeps_what_the_last_answer_cited():
    document = doc("long.pdf", LONG)
    cited = next(c for c in document.chunks if c.number == 53)
    small = AttachmentLimits(3_000, 3_000)
    assert 53 not in pages(build([document], "And who wrote that?", limits=small))
    assert 53 in pages(build([document], "And who wrote that?", limits=small, cited={("upload", 1, cited.ordinal)}))
    assert 71 in pages(build([document], "And who wrote that?", previous_question="What is topic71?"))


def test_library_files_appear_only_when_they_match():
    note = doc("note.txt", "The gate code is 9.", source="knowledge")
    assert "gate code is 9" in build([], "gate code?", [note]).text
    missed = build([], "weather today?", [doc("long.txt", "budget numbers " * 3_000, source="knowledge")]).text
    assert "budget numbers" not in missed and "had no passage that matches this question: long.txt]" in missed


@pytest.mark.parametrize("names", [("budget_2024.txt", "budget-2024.txt"), ("report 2.txt", "report.txt", "report.txt")])
def test_similar_names_never_open_each_other(names):
    files = [doc(name, f"The total is {n}11.", file_id=n) for n, name in enumerate(names, 1)]
    context = build(files, "total?")
    for document in files:
        (citation,) = find_citations(f"The total is 5 [{document.label}, part 1].", context.passages)
        assert (citation["file_id"], citation["label"]) == (document.file_id, f"{document.label}, part 1")


def test_a_file_keeps_its_tag_when_a_newer_one_has_the_same_name():
    old, new = doc("a.txt", "old", file_id=1), doc("a.txt", "new", file_id=2)
    build([new, old])
    assert (old.label, new.label) == ("a.txt", "a (2).txt")


def test_notes_can_be_asked_for_by_name_and_are_otherwise_not_named():
    note = doc("groceries.txt", "milk eggs flour " * 3_000, source="knowledge")
    note.heading = attachments.PERSONAL_NOTE
    assert "milk eggs" in build([], "what is in my groceries note", [note]).text
    missed = build([], "weather?", [note]).text
    assert "groceries" not in missed and "[NOT SHOWN: 1 personal note(s)" in missed


def test_same_names_get_different_tags():
    files = [doc("a.txt", "first", file_id=1), doc("a.txt", "second", file_id=2)]
    context = build(files, "x")
    assert "[a (2).txt, part 1]\nfirst" in context.text and "[a.txt, part 1]\nsecond" in context.text
    assert [c["file_id"] for c in find_citations("[a (2).txt, part 1] [a.txt, part 1]", context.passages)] == [1, 2]


@pytest.mark.parametrize("tag, labels", [
    ("[long.pdf, p. 3]", [3]), ("[long.pdf, page 3]", [3]), ("[Long.PDF, pp. 3-5]", [3, 4, 5]), ("[long.pdf, p. 3, 5]", [3, 5]),
    ("[long.pdf, p. 3; long.pdf, p. 4]", [3, 4]), ("[long.pdf, p. 3; p. 4]", [3, 4]),
    ("[long.pdf, pp. 3, 5 and 6]", [3, 5, 6]), ("[long.pdf, p. 3, Section 2.1]", [3]), ("[long.pdf, p. 3, 2 May]", [3]),
    ("[long.pdf, page 6 of 5]", [6]), ("[long.pdf, p. 99]", []), ("[other.pdf, p. 3]", []), ("[long.pdf, Slide 3]", []), ("[1]", []), ("[see page 3]", []),
])
def test_only_passages_the_model_saw_become_citations(tag, labels):
    text = "\n\n".join(f"[Page {n}]\nText {n}." for n in range(1, 7))
    found = find_citations(f"A fact {tag}.", build([doc("long.pdf", text)]).passages)
    assert [c["label"] for c in found] == [f"long.pdf, p. {n}" for n in labels]
    assert all(c["text"] == tag for c in found)


def test_citation_points_to_the_matching_passage_of_a_long_page():
    text = "[Page 1]\n" + "Unrelated opening text. " * 60 + "\n\nThe launch budget is 88,400 dollars.\n\n" + "Closing remarks. " * 60
    context = build([doc("p.pdf", text)])
    (citation,) = find_citations("The launch budget is $88,400 [p.pdf, p. 1].", context.passages)
    passage = next(p for p in context.passages if p.chunk.ordinal == citation["ordinal"])
    start, end = citation["mark"]
    assert passage.text[start:end] == "The launch budget is 88,400 dollars."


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


def test_existing_database_gains_the_column_without_losing_files(tmp_path):
    path = tmp_path / "old.db"
    store = ChatStorage(path)
    conversation = store.create_conversation()
    store.add_uploaded_file(conversation, "a.txt", "text/plain", "hello")
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE uploaded_files DROP COLUMN total_chars")
        conn.execute("ALTER TABLE user_knowledge_files DROP COLUMN total_chars")
    for _ in range(2):
        rows = ChatStorage(path).list_attached_documents(conversation)
    assert (rows[0]["stored_chars"], rows[0]["total_chars"]) == (5, None)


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
    assert store.list_attached_documents(store.create_conversation()) == []
