"""Wrap-up commit: creator access, unlimited local use, .pptx text, safe crash logs, local defaults."""
import asyncio
import dataclasses
import importlib.util
import io
import logging
import time
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from cortex_engine import api
from cortex_engine.core import pptx_text
from cortex_engine.core.config import BASE_DIR, resolve_db_path
from cortex_engine.core.pptx_text import PptxError, extract_pptx_text
from cortex_engine.core.safe_logging import (
    SafeExceptionFilter,
    install_safe_exception_logging,
    safe_trace,
)

SECRET = "SUPER-SECRET-TEXT-4417"
CREATOR = "creator@example.com"

# ---------------------------------------------------------------------------------------------
# .pptx builder. Text goes in runs (a:p/a:r/a:t), as PowerPoint writes it.
# ---------------------------------------------------------------------------------------------
TRANSITIONAL = {
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
STRICT = {
    "p": "http://purl.oclc.org/ooxml/presentationml/main",
    "a": "http://purl.oclc.org/ooxml/drawingml/main",
    "r": "http://purl.oclc.org/ooxml/officeDocument/relationships",
}
MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


def para(*runs):
    return "<a:p>" + "".join(r if r.startswith("<") else f"<a:r><a:rPr/><a:t>{r}</a:t></a:r>" for r in runs) + "</a:p>"


def shape(*paragraphs, ph=None):
    placeholder = f'<p:ph type="{ph}"/>' if ph else ""
    return f"<p:sp><p:nvSpPr><p:nvPr>{placeholder}</p:nvPr></p:nvSpPr><p:txBody>{''.join(paragraphs)}</p:txBody></p:sp>"


def rels(entries):
    body = "".join(f'<Relationship Id="{i}" Type="x/{t}" Target="{target}"/>' for i, t, target in entries)
    return f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{body}</Relationships>'


def make_pptx(slides, notes=None, files=None, targets=None, ns=TRANSITIONAL, prefix=""):
    """slides: spTree XML per slide in deck order. files: part file names. notes: {index: spTree XML}."""
    notes = notes or {}
    files = files or [f"slide{i + 1}.xml" for i in range(len(slides))]
    targets = targets or [f"slides/{f}" for f in files]
    decl = " ".join(f'xmlns:{k}="{v}"' for k, v in ns.items()) + " " + MC
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i}"/>' for i in range(len(slides)))
        z.writestr("ppt/presentation.xml", f"<p:presentation {decl}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>")
        z.writestr("ppt/_rels/presentation.xml.rels", rels([(f"rId{i}", "slide", t) for i, t in enumerate(targets)]))
        for i, (name, tree) in enumerate(zip(files, slides)):
            if tree is None:
                continue
            z.writestr(f"ppt/slides/{name}", f"{prefix}<p:sld {decl}><p:cSld><p:spTree>{tree}</p:spTree></p:cSld></p:sld>")
            if i in notes:
                z.writestr(f"ppt/slides/_rels/{name}.rels", rels([("rId1", "notesSlide", f"../notesSlides/n{i}.xml")]))
                z.writestr(
                    f"ppt/notesSlides/n{i}.xml",
                    f"<p:notes {decl}><p:cSld><p:spTree>{notes[i]}</p:spTree></p:cSld></p:notes>",
                )
    return out.getvalue()


@pytest.mark.parametrize("ns", [TRANSITIONAL, STRICT], ids=["transitional", "strict"])
def test_pptx_titles_body_tables_and_notes(ns):
    table = (
        "<p:graphicFrame><a:graphic><a:graphicData><a:tbl>"
        f"<a:tr><a:tc><a:txBody>{para('Region')}</a:txBody></a:tc><a:tc><a:txBody>{para('Sales')}</a:txBody></a:tc></a:tr>"
        f"<a:tr><a:tc><a:txBody>{para('East')}</a:txBody></a:tc><a:tc><a:txBody>{para('40')}</a:txBody></a:tc></a:tr>"
        "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )
    first = (
        shape(para("Quarterly ", "review"), ph="ctrTitle")
        + shape(para("Growth is ", "<a:br/>", "steady"), para(), para("Costs fell"))
        + f"<p:grpSp><p:grpSp>{shape(para('Nested point'))}</p:grpSp></p:grpSp>"
        + table
        + "".join(shape(para("skip me"), ph=ph) for ph in ("sldNum", "ftr", "dt", "hdr"))
    )
    second = shape(para("No title here"))
    notes = {0: shape(para("Mention the audit")) + shape(para("Pause for questions"), ph="body") + shape(para("7"), ph="sldNum")}
    assert extract_pptx_text(make_pptx([first, second], notes=notes, ns=ns)) == (
        "Slide 1: Quarterly review\n"
        "Growth is  steady\n"
        "Costs fell\n"
        "Nested point\n"
        "Region | Sales\n"
        "East | 40\n"
        "Notes: Pause for questions\n"
        "\n"
        "Slide 2\n"
        "No title here"
    )


def test_pptx_uses_deck_order_and_all_target_styles():
    slides = [shape(para(t), ph="title") for t in ("Intro", "Middle", "End")]
    payload = make_pptx(
        slides,
        files=["slide10.xml", "slide2.xml", "slide1.xml"],
        targets=["slides/slide10.xml", "/ppt/slides/slide2.xml", "../ppt/slides/slide1.xml"],
    )
    assert extract_pptx_text(payload).split("\n\n") == ["Slide 1: Intro", "Slide 2: Middle", "Slide 3: End"]


def test_pptx_missing_slide_keeps_numbering_and_fallback_is_not_repeated():
    choice = f"<mc:AlternateContent><mc:Choice>{shape(para('Once'))}</mc:Choice><mc:Fallback>{shape(para('Once'))}</mc:Fallback></mc:AlternateContent>"
    assert extract_pptx_text(make_pptx([None, choice])) == "Slide 2\nOnce"


def test_pptx_without_text_is_empty():
    assert extract_pptx_text(make_pptx([shape(para()), "<p:pic/>"])) == ""


def test_pptx_limits(monkeypatch):
    big = make_pptx([shape(para(SECRET + "x" * 5000))])
    assert SECRET in extract_pptx_text(big)
    monkeypatch.setattr(pptx_text, "MAX_PART_BYTES", 3000)
    with pytest.raises(PptxError) as part:
        extract_pptx_text(big)
    monkeypatch.undo()

    many = make_pptx([shape(para("y" * 1000))] * 6)
    monkeypatch.setattr(pptx_text, "MAX_TOTAL_BYTES", 5000)
    with pytest.raises(PptxError):
        extract_pptx_text(many)
    monkeypatch.undo()
    monkeypatch.setattr(pptx_text, "MAX_SLIDES", 5)
    with pytest.raises(PptxError):
        extract_pptx_text(many)
    assert SECRET not in str(part.value)


@pytest.mark.parametrize(
    "payload",
    [
        b"not a zip",
        make_pptx([shape(para("x"))], prefix='<!DOCTYPE p [<!ENTITY a "b">]>'),
        make_pptx(["<p:sp>"]),  # malformed XML
        make_pptx(["<p:grpSp>" * 5000 + "</p:grpSp>" * 5000]),  # nested past the recursion limit
    ],
    ids=["not-zip", "doctype", "malformed", "deep-nesting"],
)
def test_pptx_bad_files_raise_one_error_type(payload):
    with pytest.raises(PptxError):
        extract_pptx_text(payload)


@pytest.mark.parametrize("where", ["slide", "notes"])
@pytest.mark.parametrize("tag", ["a:p", "p:sp"])
def test_pptx_nested_elements_cost_linear_time(where, tag):
    """A tiny crafted file must not hang the server (it once took 37s for under 1 KB)."""
    depth = 20_000
    text = f"<a:p><a:r><a:t>{'z' * 50_000}</a:t></a:r></a:p>" if tag == "p:sp" else ""
    tree = f"<{tag}>" * depth + text + f"</{tag}>" * depth
    if tag == "a:p":
        tree = f'<p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr><p:txBody>{tree}</p:txBody></p:sp>'
    payload = make_pptx([tree]) if where == "slide" else make_pptx([shape(para("x"))], notes={0: tree})
    started = time.process_time()
    try:
        assert len(extract_pptx_text(payload)) < 60_000
    except PptxError:
        pass
    assert time.process_time() - started < 2


def test_pptx_unknown_encoding():
    payload = make_pptx([shape(para("x"))], prefix='<?xml version="1.0" encoding="no-such-codec"?>')
    with pytest.raises(PptxError):
        extract_pptx_text(payload)


def test_pptx_zip_without_presentation():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", "<x/>")
    with pytest.raises(PptxError):
        extract_pptx_text(out.getvalue())


@pytest.mark.parametrize("content_type", [api.PPTX_MEDIA_TYPE, "application/octet-stream", "application/zip"])
def test_uploaded_pptx_text_reaches_the_model(client, make_user, monkeypatch, content_type):
    headers = make_user()["headers"]
    deck = make_pptx([shape(para("Apollo launch"), ph="title")], notes={0: shape(para("Budget is 90k"), ph="body")})
    up = client.post("/upload", files={"file": ("Deck.PPTX", deck, content_type)}, headers=headers)
    assert up.status_code == 200
    assert up.json()["extracted_preview"] == "Slide 1: Apollo launch\nNotes: Budget is 90k"

    sent = []
    monkeypatch.setattr(api.llm._backend, "chat", lambda messages, *a, **_: sent.append(str(messages)) or "ok")
    client.post("/chat", json={"message": "Summarise the deck", "conversation_id": up.json()["conversation_id"]}, headers=headers)
    assert "Budget is 90k" in sent[0]


@pytest.mark.parametrize(
    "name, payload, expected",
    [
        ("bad.pptx", b"junk", "text extraction failed"),
        ("blank.pptx", make_pptx([shape(para())]), "no extractable text"),
        ("old.ppt", b"\xd0\xcf\x11\xe0", "Save it as .pptx"),
    ],
)
def test_unreadable_powerpoint_uploads_explain_why(client, make_user, name, payload, expected):
    up = client.post("/upload", files={"file": (name, payload, "application/octet-stream")}, headers=make_user()["headers"])
    assert up.status_code == 200
    assert expected in up.json()["extracted_preview"]


# ---------------------------------------------------------------------------------------------
# Creator access and usage limits
# ---------------------------------------------------------------------------------------------
@pytest.fixture()
def hosted(monkeypatch):
    monkeypatch.setattr(api, "LLM_SETTINGS", dataclasses.replace(api.LLM_SETTINGS, local_only=False))


@pytest.fixture()
def over_limit(monkeypatch):
    """Every account and anonymous client has already used far more than the free allowance."""
    monkeypatch.setattr(api.storage, "usage_count_last_hour", lambda *a, **k: 10_000)
    monkeypatch.setattr(api.anon_input_hour_limiter, "allow", lambda key: False)
    monkeypatch.setattr(api.llm._backend, "chat", lambda *a, **_: "ok")
    monkeypatch.setattr(api.llm._backend, "chat_stream", lambda *a, **_: iter(["ok"]))


@pytest.fixture()
def creator(monkeypatch):
    monkeypatch.setattr(api, "CREATOR_EMAIL", CREATOR)
    monkeypatch.setattr(api, "CREATOR_PASSWORD", "creator password 1")
    api._ensure_creator_account(reason="test")


def _login(client, password="creator password 1"):
    return client.post("/auth/login", json={"email": CREATOR, "password": password})


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_hosted_limits_apply_to_everyone_but_the_creator(client, make_user, hosted, over_limit, creator, path):
    def send(headers):
        client.cookies.clear()
        return client.post(path, json={"message": "hello"}, headers=headers).status_code

    normal = make_user()["headers"]
    token = _login(client).json()["token"]
    assert send(normal) == 402
    assert send({}) == 402
    assert send({"Authorization": f"Bearer {token}"}) == 200


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_local_mode_has_no_hourly_cap(client, make_user, over_limit, path):
    headers = make_user()["headers"]
    client.cookies.clear()
    assert client.post(path, json={"message": "hello"}, headers=headers).status_code == 200
    assert client.post(path, json={"message": "hello"}).status_code == 200
    assert client.get("/auth/me", headers=headers).json()["limits"]["inputs_per_hour"] is None


def test_creator_email_cannot_be_registered(client, creator):
    resp = client.post("/auth/register", json={"email": CREATOR.upper(), "password": "someone else 123"})
    assert resp.status_code != 200


def test_creator_takeover_ends_earlier_sessions_but_restarts_do_not(client, monkeypatch):
    email = "early-creator@example.com"
    squatter = client.post("/auth/register", json={"email": email, "password": "squatter pass 1"}).json()["token"]
    monkeypatch.setattr(api, "CREATOR_EMAIL", email)
    monkeypatch.setattr(api, "CREATOR_PASSWORD", "creator password 1")
    api._ensure_creator_account(reason="startup")
    client.cookies.clear()
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {squatter}"}).status_code == 401

    owner = client.post("/auth/login", json={"email": email, "password": "creator password 1"}).json()["token"]
    api._ensure_creator_account(reason="startup")  # a restart with the same password
    client.cookies.clear()
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {owner}"})
    assert me.status_code == 200
    assert me.json()["user"]["is_creator"] is True


def test_billing_is_refused_in_local_mode_even_with_a_stripe_key(client, make_user, monkeypatch):
    monkeypatch.setattr(api, "STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setattr(api.stripe.Customer, "create", lambda **k: pytest.fail("Stripe was called"))
    headers = make_user()["headers"]
    assert client.post("/billing/checkout", json={"plan": "pro5"}, headers=headers).status_code == 400
    assert client.post("/billing/portal", headers=headers).status_code == 400


# ---------------------------------------------------------------------------------------------
# Crash logs
# ---------------------------------------------------------------------------------------------
def _nested_error():
    try:
        raise KeyError(SECRET)
    except KeyError as inner:
        raise ValueError(f"bad value {SECRET}") from inner


def test_safe_trace_has_types_and_locations_only():
    try:
        _nested_error()
    except ValueError as exc:
        trace = safe_trace(exc)
        exc.__cause__.__cause__ = exc  # a cycle must not hang
        assert safe_trace(exc) == trace
    assert SECRET not in trace
    assert trace.startswith("ValueError at test_wrapup.py:")
    assert "in _nested_error < test_wrapup.py:" in trace
    assert " | caused by KeyError at test_wrapup.py:" in trace


# Spelled out, not imported: dropping a logger from the app's list must fail a test.
PROTECTED_LOGGERS = ["trent_gpt_api", "cortex.chat", "cortex.search", "uvicorn.error", "asyncio"]


@pytest.mark.parametrize("name", PROTECTED_LOGGERS)
def test_importing_the_app_protects_its_loggers(name):
    assert sum(isinstance(f, SafeExceptionFilter) for f in logging.getLogger(name).filters) == 1


def test_installing_twice_adds_one_filter():
    for _ in range(2):
        install_safe_exception_logging(("wrapup.test",))
    assert len(logging.getLogger("wrapup.test").filters) == 1


def test_filter_leaves_normal_records_alone(caplog):
    log = logging.getLogger("trent_gpt_api")
    with caplog.at_level(logging.INFO):
        log.info("count=%s name=%s", 3, "x")
    assert caplog.records[-1].args == (3, "x")
    assert caplog.records[-1].getMessage() == "count=3 name=x"


@pytest.mark.parametrize("name", PROTECTED_LOGGERS)
def test_exception_messages_never_reach_the_log(caplog, name):
    log = logging.getLogger(name)
    log.addHandler(caplog.handler)  # uvicorn's loggers may not propagate
    try:
        _nested_error()
    except ValueError as exc:
        log.error("crash 100%% id=%s err=%s", 7, exc, exc_info=True, stack_info=True)
    finally:
        log.removeHandler(caplog.handler)
    assert ("details withheld" if name == "asyncio" else "crash 100% id=7 err=ValueError") in caplog.text
    assert "exc=ValueError at" in caplog.text
    assert SECRET not in caplog.text


def test_real_asyncio_errors_log_no_text(caplog):
    def callback(value):
        raise RuntimeError(value)

    async def main():
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        future.set_exception(RuntimeError(SECRET))
        loop.call_exception_handler({"message": f"never retrieved {SECRET}", "future": future, "exception": future.exception()})
        loop.call_exception_handler({"message": "no exception given", "future": future})
        loop.call_soon(callback, SECRET)  # asyncio's own message quotes the callback arguments
        await asyncio.sleep(0.01)

    asyncio.run(main())
    records = [r for r in caplog.records if r.name == "asyncio" and r.levelno >= logging.ERROR]
    assert len(records) == 3
    assert "exc=RuntimeError" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_crash_while_saving_a_message_logs_no_text(make_user, monkeypatch, caplog, path):
    headers = make_user()["headers"]
    monkeypatch.setattr(api.llm._backend, "chat", lambda *a, **_: "ok")
    monkeypatch.setattr(api.llm._backend, "chat_stream", lambda *a, **_: iter(["ok"]))

    def explode(conversation_id, question, *_):
        raise RuntimeError(f"database rejected: {question}")

    monkeypatch.setattr(api.storage, "add_turn", explode)
    # Not used as a context manager: that would rerun app startup and shutdown.
    crashing = TestClient(api.app, raise_server_exceptions=False)
    with caplog.at_level(logging.DEBUG):
        try:
            crashing.post(path, json={"message": SECRET}, headers=headers)
        except RuntimeError as exc:  # a stream that has already started re-raises here; uvicorn logs it
            logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=exc)
    assert "RuntimeError at test_wrapup.py:" in caplog.text
    assert SECRET not in caplog.text


# ---------------------------------------------------------------------------------------------
# Local defaults
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "env, local_only, expected",
    [
        ({}, True, Path.home() / ".cortex-engine" / "cortex.db"),
        ({}, False, BASE_DIR / "cortex.db"),
        ({"RENDER": "true"}, False, Path("/var/data/cortex.db")),
        ({"DB_PATH": "~/x/my.db", "RENDER": "true"}, True, Path.home() / "x" / "my.db"),
        ({"DB_PATH": "  "}, True, Path.home() / ".cortex-engine" / "cortex.db"),
    ],
)
def test_database_location(env, local_only, expected):
    assert resolve_db_path(env, local_only) == expected


def _load_run_api():
    spec = importlib.util.spec_from_file_location("run_api_under_test", BASE_DIR / "run_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "local_only, env, expected",
    [
        (True, {}, "127.0.0.1"),
        (True, {"HOST": "0.0.0.0"}, "127.0.0.1"),
        (False, {}, "0.0.0.0"),
        (False, {"HOST": "10.0.0.5"}, "10.0.0.5"),
    ],
)
def test_bind_host(local_only, env, expected):
    assert _load_run_api().bind_host(local_only, env) == expected


def test_page_hides_billing_unless_hosted(client):
    html = client.get("/").text
    assert "const billingAvailable = !!authRuntime && !authRuntime.local_only;" in html
    assert "loggedIn && !isCreator && billingAvailable" in html
    assert html.count('accept=".txt,.md,.pdf,.docx,.pptx"') == 2
