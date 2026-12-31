"""How much a local model thinks: which levels there are, what Ollama is sent, and that only Local Cortex offers a choice."""
import json
from dataclasses import replace

import httpx
import pytest

from cortex_engine import api
from cortex_engine.core.config import resolve_llm_settings
from cortex_engine.core.llm_wrapper import LLMBadRequest, LLMEmptyResponse, LLMWrapper, OllamaBackend, _read_efforts
from tests.test_page_history import open_page, page, pytestmark as needs_node, server  # noqa: F401

QWEN = {"thinking": {"values": [False, "off", "low", "high", "xhigh"], "default": "high"}}  # as Ollama 0.40.22 answers
PLAIN = {"thinking": {"values": [False], "default": False}}
LEVELS = ("off", "low", "high", "xhigh")


@pytest.mark.parametrize("info, wanted", [
    (QWEN, (LEVELS, "high")), (PLAIN, ((), None)), ({}, ((), None)), ({"thinking": {"values": [False, True], "default": True}}, ((), None)),
    ({"thinking": {"values": ["low", "medium"], "default": "medium"}}, (("low", "medium"), "medium")), ({"thinking": {"values": [False, "low"], "default": False}}, (("off", "low"), "off")),
    ({"thinking": {"values": ["low", "<b>", 7, None], "default": "gone"}}, (("low",), "low")), ({"thinking": "yes"}, ((), None)), ({"thinking": {"values": "high"}}, ((), None)),
])  # fmt: skip
def test_the_levels_come_from_ollama(info, wanted):
    assert _read_efforts(info) == wanted


class Ollama:
    """A stand-in that records what it is sent, and gives these replies in turn."""

    def __init__(self, *replies, info=QWEN):
        self.replies, self.info, self.sent = list(replies), info, []
        self.settings = resolve_llm_settings({})
        self.backend = OllamaBackend(self.settings, transport=httpx.MockTransport(self.answer))

    def answer(self, request):
        if request.url.path == "/api/show":
            return httpx.Response(200, json=self.info)
        self.sent.append(json.loads(request.content))
        message, reason = self.replies.pop(0)
        return httpx.Response(200, text=json.dumps({"message": message, "done": True, "done_reason": reason}) + "\n")

    @property
    def thinks(self):
        return [body["think"] for body in self.sent]


OK, USED_UP = ({"content": "Yes."}, "stop"), ({"thinking": "Hmm", "content": ""}, "length")
ASK = [{"role": "user", "content": "q"}]


def ways(ollama, **named):
    yield lambda: ollama.backend.chat(ASK, **named)
    yield lambda: "".join(ollama.backend.chat_stream(ASK, **named))
    yield lambda: list(ollama.backend.chat_tools(ASK, [], 2048, **named))


@pytest.mark.parametrize("effort, think", [(None, False), ("off", False), ("low", "low"), ("xhigh", "xhigh")])
def test_the_chosen_level_is_sent_with_room_for_it(effort, think):
    ollama = Ollama(OK, OK, OK)
    for way in ways(ollama, effort=effort):
        way()
    assert ollama.thinks == [think] * 3
    assert {body["options"]["num_predict"] for body in ollama.sent} == {2048 + (4096 if think else 0)}


def test_a_level_that_the_model_does_not_have_is_refused():
    """Ollama itself would silently use something else."""
    for info, effort in ((QWEN, "banana"), (QWEN, "medium"), (PLAIN, "high"), (PLAIN, "off")):
        ollama = Ollama(info=info)
        for way in ways(ollama, effort=effort):
            with pytest.raises(LLMBadRequest):
                way()
        assert ollama.sent == []


def test_a_model_without_levels_works_as_before():
    ollama = Ollama(OK, OK, OK, info=PLAIN)
    for way in ways(ollama):
        way()
    assert ollama.thinks == [False] * 3


def test_when_thinking_uses_up_the_space_it_answers_without_it():
    ollama = Ollama(USED_UP, OK, USED_UP, OK)
    chat, stream, _ = ways(ollama, effort="high")
    assert chat() == stream() == "Yes." and ollama.thinks == ["high", False] * 2
    ollama = Ollama(*[({"content": ""}, "length")] * 4)
    for way in list(ways(ollama, effort="high"))[:2]:
        with pytest.raises(LLMEmptyResponse):
            way()
    assert len(ollama.sent) == 4  # once more, not forever


def test_thinking_never_reaches_the_answer():
    reply = ({"thinking": "The user is wrong.", "content": "Yes."}, "stop")
    ollama = Ollama(reply, reply, reply)
    chat, stream, tools = ways(ollama, effort="high")
    assert chat() == stream() == "Yes."
    assert tools() == [("thinking", "The user is wrong."), ("content", "Yes."), ("done", "stop")]


# -- the app ----------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def ollama(monkeypatch):
    found = Ollama(*[OK] * 20)
    monkeypatch.setattr(api.llm, "_backend", found.backend)
    monkeypatch.setattr(api.llm, "list_models", lambda: [api.DEFAULT_MODEL])
    return found


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_message_uses_the_chosen_level_and_its_title_does_not_think(client, ollama, path):
    for body, think in (({}, "high"), ({"effort": "low"}, "low"), ({"effort": "off"}, False)):
        ollama.sent.clear()
        assert "Yes." in client.post(path, json={"message": "Is it?", **body}).text
        assert ollama.thinks[0] == think and set(ollama.thinks[1:]) <= {False}


def test_space_for_thinking_is_kept_free_only_when_the_model_thinks(client, ollama, monkeypatch):
    free = []
    original = api._load_prompt_context
    monkeypatch.setattr(api, "_load_prompt_context", lambda *args: free.append(args[-1]) or original(*args))
    for info, body in ((QWEN, {}), (QWEN, {"effort": "off"}), (PLAIN, {})):
        ollama.backend._verified_models.clear()
        ollama.info = info
        for path in ("/chat", "/chat/stream"):
            client.post(path, json={"message": "Is it?", **body})
    assert free == [4096, 4096, 0, 0, 0, 0] and set(ollama.thinks[-2:]) == {False}


def test_an_unknown_level_is_an_error_and_not_another_level(client, ollama):
    response = client.post("/chat", json={"message": "Is it?", "effort": "banana"})
    assert response.status_code == 400 and "no effort level" in response.json()["detail"] and ollama.sent == []
    assert client.post("/chat", json={"message": "Is it?", "effort": "x" * 21}).status_code == 422


def test_the_menu_gets_the_levels(client, ollama, monkeypatch):
    assert client.get("/models").json()["efforts"] == {api.DEFAULT_MODEL: {"levels": list(LEVELS), "default": "high"}}
    ollama.backend._efforts.clear()
    ollama.backend._verified_models.clear()
    ollama.info = PLAIN
    assert client.get("/models").json()["efforts"] == {}
    monkeypatch.setattr(api.llm._backend, "efforts", lambda model: (_ for _ in ()).throw(LLMBadRequest("no")))
    assert client.get("/models").json() == {"models": [api.DEFAULT_MODEL], "default": api.DEFAULT_MODEL, "provider": "ollama", "local_only": True, "efforts": {}}


def test_hosted_mode_has_no_levels(client, ollama, monkeypatch):
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    assert "efforts" not in client.get("/models").json()
    assert client.post("/chat", json={"message": "Is it?", "effort": "low"}).status_code == 400 and ollama.sent == []
    client.post("/chat", json={"message": "Is it?"})
    assert set(ollama.thinks) == {False}


def test_a_hosted_backend_never_sees_an_effort():
    seen = []

    class Hosted:
        def chat(self, *args, **named):
            seen.append(named)
            return "ok"

    llm = LLMWrapper(settings=replace(resolve_llm_settings({}), local_only=False), backend=Hosted())
    assert llm.chat(ASK, effort="high") == "ok" and seen == [{}] and llm.efforts() == ((), None)


# -- the page ---------------------------------------------------------------------------------------------------------------------

SHOWN = "[effortWrapEl.style.display, effortSelectEl.children.map(o => o.textContent), effortSelectEl.value]"


@pytest.fixture
def local_only():
    return True


@pytest.fixture
def two_models(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api.llm, "list_models", lambda: [api.DEFAULT_MODEL, "plain"])
    monkeypatch.setattr(api.llm._backend, "efforts", lambda model: ((), None) if model == "plain" else (LEVELS, "high"))
    seen = []
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, effort=None, **_: iter([seen.append((model, effort)) or "Yes."]))
    return seen


def choose(page, element, value):  # noqa: F811
    page.run(f"({element}.value = {json.dumps(value)}, {element}.fire('change'))")


@needs_node
def test_the_page_offers_the_levels_remembers_the_choice_and_sends_it(two_models, open_page):  # noqa: F811
    page = open_page()  # noqa: F811
    page.run("loadModels()")
    assert page.run(SHOWN) == ["", ["Off", "Low", "High (default)", "Extra high"], "high"]
    page.send()
    choose(page, "effortSelectEl", "xhigh")
    page.send()
    choose(page, "modelSelectEl", "plain")
    assert page.run(SHOWN)[:2] == ["none", []]
    page.send()
    choose(page, "modelSelectEl", api.DEFAULT_MODEL)
    assert page.run(SHOWN)[2] == "xhigh"
    assert two_models == [(api.DEFAULT_MODEL, "high"), (api.DEFAULT_MODEL, "xhigh"), ("plain", None)]
    page.run(f"localStorage.setItem('cortex_effort:{api.DEFAULT_MODEL}', 'gone')")  # the model was replaced by one without it
    page.run("loadModels()")
    assert page.run(SHOWN)[2] == "high"


class TestHostedPage:
    @pytest.fixture
    def local_only(self):
        return False

    @needs_node
    def test_it_has_no_selector(self, two_models, open_page):  # noqa: F811
        page = open_page()  # noqa: F811
        page.run("loadModels()")
        assert page.run(SHOWN)[:2] == ["none", []]
        page.send()
        assert two_models == [(api.DEFAULT_MODEL, None)]
