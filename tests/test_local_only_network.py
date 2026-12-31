"""Local-only mode: ChatService must make ZERO outbound HTTP requests, whatever the question.

News, market and weather helpers in chat_service.py call requests.get directly (not through the
web search tool), so they are checked separately from search-provider settings.
"""
import pytest
import requests

from cortex_engine.core import chat_service as cs
from cortex_engine.core.search_tool import CompositeWebSearchTool, DisabledWebSearchTool

SECRET = "ACME-SECRET-MERGER"
QUESTIONS = [
    f"latest news on {SECRET} today",
    f"what is the stock price of AAPL right now, also {SECRET}",
    f"what's the weather in Harrisonburg today? {SECRET}",
    f"latest sports scores tonight {SECRET}",
]


class FakeLLM:
    provider = "ollama"
    model = "qwen4:35b-a3b"

    def chat(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        return "local answer"

    def chat_stream(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        yield "local "
        yield "answer"


@pytest.fixture()
def outbound(monkeypatch):
    calls = []

    def record(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("url"))
        raise AssertionError("outbound request attempted in local-only mode")

    for name in ("get", "post", "request"):
        monkeypatch.setattr(requests, name, record)
        monkeypatch.setattr(cs.requests, name, record)
    monkeypatch.setattr(requests.Session, "request", lambda self, *a, **k: record(*a, **k))
    return calls


def _service(**kwargs):
    return cs.ChatService(llm=FakeLLM(), chunks=[], **kwargs)


@pytest.mark.parametrize("question", QUESTIONS)
@pytest.mark.parametrize("use_web_search", [True, False])
def test_ask_makes_no_outbound_requests(outbound, question, use_web_search):
    answer, *_ = _service(local_only=True).ask(
        question, history=[], use_web_search=use_web_search, user_location_label="Harrisonburg, VA"
    )
    assert answer
    assert outbound == []


@pytest.mark.parametrize("question", QUESTIONS)
def test_ask_stream_makes_no_outbound_requests(outbound, question):
    events = list(
        _service(local_only=True).ask_stream(question, history=[], use_web_search=True, user_location_label="Harrisonburg, VA")
    )
    assert events and events[-1][0] == "done"
    assert outbound == []


def test_local_only_discards_a_configured_search_tool():
    service = _service(local_only=True, web_search_tool=CompositeWebSearchTool(providers=[]))
    assert isinstance(service.web_search_tool, DisabledWebSearchTool)


def test_http_get_blocked_before_any_request(outbound):
    with pytest.raises(cs.ExternalFetchBlocked):
        _service(local_only=True)._http_get("https://news.google.com/rss/search", params={"q": SECRET})
    assert outbound == []


def test_default_follows_config_local_only():
    assert _service().local_only is True  # conftest pins LOCAL_ONLY=true


def test_hosted_mode_still_fetches(monkeypatch):
    seen = []

    class Resp:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(cs.requests, "get", lambda url, params=None, timeout=None, headers=None: seen.append(url) or Resp())
    _service(local_only=False)._http_get("https://example.com/feed")
    assert seen == ["https://example.com/feed"]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s._weather_context("Harrisonburg, VA", "America/New_York", f"weather today {SECRET}"),
        lambda s: s._weather_context("38.45,-78.87", "America/New_York", "weather today"),
        lambda s: s._live_market_context(f"AAPL stock price now {SECRET}"),
        lambda s: s._topic_news_context(f"latest news on {SECRET}"),
    ],
)
def test_live_context_helpers_make_no_requests_directly(outbound, call):
    """Covers geocoding/weather too, which the ask() questions don't reach."""
    assert isinstance(call(_service(local_only=True)), str)
    assert outbound == []


def test_hosted_mode_keeps_configured_search_tool():
    tool = CompositeWebSearchTool(providers=[])
    assert _service(local_only=False, web_search_tool=tool).web_search_tool is tool


def test_hosted_mode_news_question_still_fetches(monkeypatch):
    seen = []

    class Resp:
        status_code = 200
        text = "<rss><channel></channel></rss>"
        content = text.encode()

        def raise_for_status(self):
            pass

        def json(self):
            return {}

    monkeypatch.setattr(cs.requests, "get", lambda url, params=None, timeout=None, headers=None: seen.append(url) or Resp())
    _service(local_only=False)._topic_news_context("latest news on the election today")
    assert seen, "hosted mode should still fetch live news"
