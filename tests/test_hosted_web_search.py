"""The hosted app's web search through OpenAI, what a follow-up is searched for, and live quotes. And that Local Cortex uses none of it."""
import json

import httpx
import pytest
import requests

from cortex_engine import api
from cortex_engine.core import chat_service as cs
from cortex_engine.core import quotes
from cortex_engine.core.chat_service import ChatService
from cortex_engine.core.config import LLMSettings
from cortex_engine.core.llm_wrapper import LLMError, LLMUnavailable, LLMUnsupported, LLMWrapper, OpenAIBackend
from cortex_engine.core.search_tool import DisabledWebSearchTool
from cortex_engine.jobs import updater

PAGE = {"title": "NFL Power Rankings", "url": "https://www.nfl.com/news/rankings", "snippet": "", "provider": "openai"}
REPORT = "The Seattle Seahawks are first ([nfl.com](https://www.nfl.com/news/rankings))."
BEST, WHO = "what is the best team in the NFL rn", "who is that right now"
CHAT = [{"role": "user", "content": BEST}, {"role": "assistant", "content": "It is the top team of the league."}]


def settings(**changed):
    return LLMSettings(**{**vars(api.LLM_SETTINGS), "local_only": False, "provider": "openai", "model": "gpt-6-luna", **changed})


class Model:
    can_search_web = True

    def __init__(self, found=(REPORT, [PAGE], True), answer="The Seattle Seahawks."):
        self.found, self.answer, self.searches, self.asked = found, answer, [], []

    def search_web(self, turns, instructions, **options):
        self.searches.append((turns, instructions, options))
        if isinstance(self.found, Exception):
            raise self.found
        return self.found

    def chat(self, messages, **_):
        self.asked.append(messages[-1]["content"])
        return self.answer

    def chat_stream(self, messages, **_):
        yield self.chat(messages)


class OldSearch:
    def __init__(self):
        self.queries = []

    def search(self, query, **_):
        self.queries.append(query)
        return [{"title": "Best NFL team", "url": "https://espn.com/nfl", "snippet": "The Seahawks have the best record in the NFL standings, 13-3."}]


@pytest.fixture(params=["ask", "stream"])
def ask(request, monkeypatch):
    def run(question, history=(), model=None, search=None, local_only=False, **options):
        model, search = model or Model(), search or OldSearch()
        service = ChatService(llm=model, chunks=[], web_search_tool=search, local_only=local_only)
        service.live_store = type("Empty", (), {"get_latest": lambda *a, **k: []})()
        monkeypatch.setattr(cs.requests, "get", options.pop("get", lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))))
        monkeypatch.setattr(cs.time, "sleep", lambda s: None)
        if request.param == "ask":
            answer, _, pages, _ = service.ask(question, history=list(history), **options)
        else:
            done = list(service.ask_stream(question, history=list(history), **options))[-1][1]
            answer, pages = done["answer"], done["web_results"]
        return answer, pages, model, getattr(search, "queries", [])

    return run


# -- the search of the hosted model ------------------------------------------------------------------------------


def test_a_follow_up_is_searched_with_the_chat(ask):
    answer, pages, model, old = ask(WHO, CHAT, user_timezone="America/New_York")
    ((turns, instructions, options),) = model.searches
    assert [t["content"] for t in turns] == [CHAT[0]["content"], CHAT[1]["content"], WHO] and [t["role"] for t in turns] == ["user", "assistant", "user"]
    assert options["required"] is True and options["user_timezone"] == "America/New_York" and "Local datetime" in instructions
    assert REPORT in model.asked[0] and model.asked[0].endswith(WHO) and old == [] and pages == [PAGE]
    assert answer == "The Seattle Seahawks.\n\nSources: [NFL Power Rankings](https://www.nfl.com/news/rankings)"


def test_a_long_answer_does_not_hide_what_the_chat_is_about(ask):
    history = [CHAT[0], {"role": "assistant", "content": "Seattle. " + "x" * 9000}]
    (turns, _, _) = ask(WHO, history)[2].searches[0]
    assert [t["content"][:8] for t in turns] == [BEST[:8], "Seattle.", WHO[:8]] and max(len(t["content"]) for t in turns) == 1500


def test_an_ordinary_chat_with_memory_still_sends_both_sides(ask):
    assert [t["role"] for t in ask(WHO, CHAT, workspace_context="SECRET")[2].searches[0][0]] == ["user", "assistant", "user"]
    for project in ("", "Be brief."):
        assert [t["role"] for t in ask(WHO, CHAT, project_instructions=project)[2].searches[0][0]] == ["user", "user"]


def test_where_the_user_is_never_goes_into_a_search(ask):
    class Weather:
        def raise_for_status(self):
            pass

        def json(self):
            return {"current": {"temperature_2m": 31.5}}

    _, _, model, _ = ask("what's the weather today", user_location_label="38.449,-78.869", get=lambda *a, **k: Weather())
    assert "31.5" in model.searches[0][1] and "38.4" not in str(model.searches) and "38.4" in model.asked[0]


def test_links_that_are_in_the_answer_are_not_repeated(ask):
    said = "The Seahawks ([nfl.com](https://www.nfl.com/news/rankings))."
    assert ask(BEST, model=Model(answer=said))[0] == said


def test_files_memory_and_the_profile_never_go_into_a_search(ask):
    history = [*CHAT, {"role": "assistant", "content": "Your contract.pdf says SECRET-ANSWER."}]
    _, _, model, _ = ask(
        WHO, history, uploaded_file_context="SECRET-FILE\n", workspace_context="SECRET-MEMORY\n", user_profile={"name": "SECRET-NAME", "facts": ["SECRET-FACT"]}, project_instructions="SECRET-RULE",
        user_location_label="SECRET-PLACE",
    )
    ((turns, instructions, options),) = model.searches
    assert "SECRET" not in json.dumps([turns, instructions, str(options)]) and [t["role"] for t in turns] == ["user", "user"]
    assert "SECRET-FILE" in model.asked[0] and "SECRET-MEMORY" in model.asked[0] and REPORT in model.asked[0], "the answer still has both"


@pytest.mark.parametrize("found", [("NO SEARCH", [], False), ("NO SEARCH", [], True), ("Recursion is a function that calls itself.", [], False)])
def test_what_needs_no_search_is_an_ordinary_answer(ask, found):
    answer, pages, model, old = ask("explain recursion to me", model=Model(found=found, answer="A function that calls itself."))
    assert answer == "A function that calls itself." and pages == [] and old == [] and model.searches[0][2]["required"] is False
    assert "LIVE WEB RESULTS" not in model.asked[0] and "live sources" not in model.asked[0]


@pytest.mark.parametrize("found", [LLMUnavailable(), LLMError(), ("NO SEARCH", [], True), ("", [], False), ("From memory: the Jets.", [], False), ("", [], True)])
def test_the_other_search_steps_in(ask, found):
    answer, pages, model, old = ask(BEST, model=Model(found=found))
    assert old and pages[0]["url"] == "https://espn.com/nfl" and "13-3" in model.asked[0] and "Jets" not in model.asked[0] and answer == "The Seattle Seahawks."


def test_it_is_only_used_while_web_search_is_on(ask):
    assert ask(BEST, use_web_search=False)[2].searches == []
    assert ask(BEST, search=DisabledWebSearchTool())[2].searches == []
    assert ask("write a poem about the NFL")[2].searches == []
    assert ask(BEST, sources_only=True, workspace_context="Notes")[2].searches == []


# -- Local Cortex -------------------------------------------------------------------------------------------------


def test_local_cortex_never_searches_with_a_hosted_model(ask):
    for question in (BEST, WHO, "What is AAPL trading at?"):
        _, pages, model, old = ask(question, CHAT, local_only=True, get=lambda *a, **k: pytest.fail("a request left this computer"))
        assert model.searches == [] and old == [] and pages == []


def test_the_wrapper_refuses_it_in_local_only_mode():
    class Backend(OpenAIBackend):
        def __init__(self):
            pass

        def search_web(self, *a, **k):
            pytest.fail("called")

    for wrapper in (LLMWrapper(settings=settings(local_only=True), backend=Backend()), LLMWrapper(settings=settings(), backend=object()), LLMWrapper(settings=api.LLM_SETTINGS)):
        assert wrapper.can_search_web is False
        with pytest.raises(LLMUnsupported):
            wrapper.search_web([], "")
    assert LLMWrapper(settings=settings(), backend=Backend()).can_search_web is True and api.llm.can_search_web is False


# -- the request to OpenAI ------------------------------------------------------------------------------------------


def openai_backend(reply):
    """The real SDK, with a stand-in for the network. (backend, the bodies that were sent)"""
    import openai

    sent = []

    def handle(request):
        sent.append((request.url.path, json.loads(request.content)))
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    backend = OpenAIBackend(settings(), api_key="sk-test")
    backend._client = openai.OpenAI(api_key="sk-test", http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    return backend, sent


def response(*output, status="completed"):
    return {"id": "r", "object": "response", "created_at": 1, "model": "gpt-6-luna", "status": status, "output": list(output), "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}


def message(text, *notes):
    notes = [{"type": "url_citation", "start_index": 0, "end_index": 1, "url": url, "title": title} for url, title in notes]
    return {"type": "message", "id": "m", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": notes, "logprobs": []}]}


SEARCHED = {"type": "web_search_call", "id": "w", "status": "completed", "action": {"type": "search", "queries": ["best NFL team"]}}


def test_the_request_and_its_citations():
    link = "https://www.nfl.com/a?utm_source=openai"
    backend, sent = openai_backend(response(SEARCHED, message(
        f"Seattle ([nfl.com]({link})).", (link, "Power [Rankings]\n<b>"), (link, "again"), ("https://x.com/a?utm_source=openai&b=1", ""), ("https://en.wikipedia.org/wiki/A_(b)?c=1&utm_source=openai", "Wiki"), ("javascript:alert(1)", "bad"),
        ("https://evil.com/a) [x](https://b.com", "bad"),
    )))
    text, pages, searched = backend.search_web([{"role": "user", "content": BEST}], "Look it up.", "gpt-6-luna", True, "America/New_York")
    assert text == "Seattle ([nfl.com](https://www.nfl.com/a))." and searched is True
    assert [(p["title"], p["url"]) for p in pages] == [("Power Rankings b", "https://www.nfl.com/a"), ("x.com", "https://x.com/a?b=1"), ("Wiki", "https://en.wikipedia.org/wiki/A_(b)?c=1")]
    ((path, body),) = sent
    assert path.endswith("/responses") and body["tools"] == [{"type": "web_search", "user_location": {"type": "approximate", "timezone": "America/New_York"}}]
    assert body["store"] is False and body["tool_choice"] == "required" and body["max_tool_calls"] == 3 and body["reasoning"] == {"effort": "low"} and body["input"] == [{"role": "user", "content": BEST}]


def test_pages_that_were_looked_at_stand_in_for_missing_citations():
    call = {**SEARCHED, "action": {"type": "search", "queries": ["q"], "sources": [{"type": "api", "name": "oai-sports"}, {"type": "url", "url": "oai-finance"}, {"type": "url", "url": "https://www.espn.com/nfl?utm_source=openai"}]}}
    backend, sent = openai_backend(response(call, message("Two teams are 13-2.")))
    assert [(p["title"], p["url"]) for p in backend.search_web([], "", "gpt-6-luna", True, None)[1]] == [("www.espn.com", "https://www.espn.com/nfl")]
    assert sent[0][1]["include"] == ["web_search_call.action.sources"]
    backend, _ = openai_backend(response(call, message("Two.", ("https://nfl.com/a", "NFL"))))
    assert [p["url"] for p in backend.search_web([], "", "gpt-6-luna", True, None)[1]] == ["https://nfl.com/a"], "real citations come alone"


def test_without_a_search_and_with_a_wrong_time_zone():
    backend, sent = openai_backend(response(message("NO SEARCH")))
    assert backend.search_web([], "", "gpt-4o", False, "Not/There") == ("NO SEARCH", [], False)
    assert sent[0][1]["tool_choice"] == "auto" and "reasoning" not in sent[0][1] and sent[0][1]["tools"][0]["user_location"] == {"type": "approximate"}


@pytest.mark.parametrize("reply", [httpx.Response(500, json={}), httpx.Response(429, json={}), httpx.Response(400, json={"error": {"message": "no such tool"}}), response(status="failed")])
def test_a_failure_is_an_error_after_one_attempt(reply):
    backend, sent = openai_backend(reply)
    with pytest.raises(LLMError):
        backend.search_web([], "", "gpt-6-luna", True, None)
    assert len(sent) == 1


def test_through_the_app(client, monkeypatch):
    """Two messages in one saved chat, on the database of the run."""
    model = Model()
    service = ChatService(llm=model, chunks=[], web_search_tool=OldSearch(), local_only=False)
    monkeypatch.setattr(api, "chat_service", service)
    first = client.post("/chat", json={"message": BEST}).json()
    text = client.post("/chat/stream", json={"message": WHO, "conversation_id": first["conversation_id"]}).text
    done = json.loads(text.split("event: done\ndata: ")[1].split("\n")[0])
    assert [t["content"] for t in model.searches[1][0]] == [BEST, first["answer"], WHO]
    assert done["web_results"] == [PAGE] and done["used_web_search"] is True and "Sources: [NFL Power Rankings]" in done["answer"]
    assert client.get(f"/conversations/{first['conversation_id']}").json()["messages"][-1]["content"] == done["answer"]


# -- what a follow-up is searched for ----------------------------------------------------------------------------------


@pytest.mark.parametrize("before, question, searched", [
    ([BEST], WHO, BEST),
    ([BEST], "who is their quarterback?", BEST + " quarterback"),
    ([BEST, WHO], "and what's their record", BEST + " record"),
    ([BEST], "and the Jets?", BEST + " Jets"),
    (["What is AAPL trading at?"], "how much is it now", "What is AAPL trading at"),
    ([BEST, "ok"], "really?", BEST),
    ([], WHO, WHO),
    ([BEST], "Who is the CEO of Apple?", "Who is the CEO of Apple?"),
    ([BEST], "what time is it in Tokyo", "what time is it in Tokyo"),
    *(([BEST], question, question) for question in (
        "is it legal to record calls in Virginia", "what is it like to live in Japan", "give me a recipe that uses eggs", "what is that movie where a guy relives the same day", "what is the price of gold these days",
        "movies that came out this summer", "how do you say it in French", "who are you", "what is it like in Japan", "Python lists", "capital of France",
    )),
    *(([BEST], question, BEST + more) for question, more in (
        ("tell me more", ""), ("tell me more about them", ""), ("can you tell me who that is", ""), ("who is that, can you tell me", ""), ("give me their record", " record"), ("show me his stats", " stats"),
        ("who do you think will win", " win"), ("I mean who is that", ""),
    )),
    *(([BEST], question, question) for question in ("tell me a joke", "my boss hates that", "what do you do", "can you help me")),
    ([BEST], "who won", BEST + " won"),
    ([BEST], "what's the score?", BEST + " score"),
    ([BEST], "when is the next game", BEST + " next game"),
    ([BEST], "is there a cure for the flu", "is there a cure for the flu"),
    ([BEST], "How old is Barack Obama and where does he live", "How old is Barack Obama and where does he live"),
    ([BEST], "what time does the stock market open", "what time does the stock market open"),
])  # fmt: skip
def test_what_a_follow_up_is_about(before, question, searched):
    service = ChatService(llm=Model(), chunks=[], local_only=False)
    history = [turn for text in before for turn in ({"role": "user", "content": text}, {"role": "assistant", "content": "It is so."})]
    assert service._with_topic(question, history) == searched


def test_the_other_search_never_looks_for_pronouns_alone(ask):
    model = Model()
    model.can_search_web = False
    _, pages, _, queries = ask(WHO, CHAT, model=model)
    assert queries and [q for q in queries if "nfl" not in q.lower()] == [] and pages and model.asked[0].endswith(WHO), "the model gets the user's own words"


# -- quotes ---------------------------------------------------------------------------------------------------------------


META = {"symbol": "AAPL", "currency": "USD", "regularMarketPrice": 339.98, "previousClose": 343.4, "regularMarketTime": 1798664401, "exchangeTimezoneName": "America/New_York", "regularMarketVolume": 5}
CNBC = {"symbol": "AAPL", "code": 0, "last": "1,339.98", "change_pct": "-1.00%", "currencyCode": "USD", "last_time": "2026-12-30", "timeZone": "EST", "volume": "7"}


class Reply:
    def __init__(self, status=200, meta=META, cnbc=None):
        self.status, self.meta, self.cnbc = status, meta, cnbc

    def raise_for_status(self):
        if self.status != 200:
            raise requests.HTTPError(str(self.status))

    def json(self):
        if self.cnbc:
            return {"FormattedQuoteResult": {"FormattedQuote": [self.cnbc]}}
        return {"chart": {"result": [{"meta": self.meta}] if self.meta else None}}


def yahoo(asked, down=()):
    """Like the real one: 429 for the name that `requests` gives itself."""
    def get(url, params=None, timeout=None, headers=None):
        asked.append(url)
        named = (headers or {}).get("User-Agent", "python-requests/2")
        if "cnbc" in url:
            return Reply(200 if "cnbc" not in down else 503, cnbc={**CNBC, "symbol": params["symbols"]})
        return Reply(429 if named.startswith("python-requests") or [host for host in down if host in url] else 200)

    return get


@pytest.mark.parametrize("down", [(), ("query1",)])
def test_a_quote_has_a_real_price(ask, down):
    asked = []
    answer, _, model, _ = ask("What is AAPL trading at?", get=yahoo(asked, down))
    assert "Sources: [Yahoo Finance: AAPL](https://finance.yahoo.com/quote/AAPL)" in answer
    line = "AAPL: price=339.98, change=-1.00%, currency=USD, time of this price=2026-12-30 16:00 EST"
    assert line in model.asked[0] and line in model.searches[0][1] and model.searches[0][2]["required"] is False, "with the price known, the model need not search"
    assert [url.split("/")[2][:6] for url in asked] == (["query1", "query2"] if down else ["query1"]) and all(url.endswith("/chart/AAPL") for url in asked)


def test_an_old_quote_from_the_database_does_not_replace_a_search(monkeypatch):
    model = Model()
    service = ChatService(llm=model, chunks=[], web_search_tool=OldSearch(), local_only=False)
    service.live_store = type("Old", (), {"get_latest": lambda *a, **k: [{"payload": {"symbol": "AAPL", "close": 1.5}}]})()
    monkeypatch.setattr(cs.requests, "get", lambda *a, **k: Reply(429))
    service.ask("What is AAPL trading at?", history=[])
    assert model.searches[0][2]["required"] is True and "1.5" not in model.searches[0][1] and "close=1.5" in model.asked[0]


@pytest.mark.parametrize("question, quoted", [("how much is it now", True), ("who is their CEO", False), ("is it legal to record calls in Virginia", False)])
def test_a_follow_up_gets_a_quote_only_if_it_asks_for_one(ask, question, quoted):
    asked = []
    ask(question, [{"role": "user", "content": "What is AAPL trading at?"}, {"role": "assistant", "content": "$339.98"}], get=yahoo(asked))
    assert bool(asked) is quoted


def test_and_another_stock(ask):
    asked = []
    ask("what about Tesla?", [{"role": "user", "content": "What is AAPL trading at?"}, {"role": "assistant", "content": "$339.98"}], get=yahoo(asked))
    assert [url.rsplit("/", 1)[1] for url in asked] == ["TSLA"]


def test_cnbc_has_the_price_where_yahoo_refuses_the_server(ask):
    asked = []
    answer, _, model, _ = ask("What is AAPL trading at?", get=yahoo(asked, ("yahoo",)))
    assert "AAPL: price=1339.98, change=-1.00%, currency=USD, time of this price=2026-12-30 [CNBC: AAPL](https://www.cnbc.com/quotes/AAPL)" in model.asked[0]
    assert len(asked) == 3 and "cnbc.com" in asked[2] and "Sources: [CNBC: AAPL](https://www.cnbc.com/quotes/AAPL)" in answer


@pytest.mark.parametrize("found, change, clock", [
    ({"last": "5", "change_pct": "UNCH", "last_time": "2026-12-31T10:16:11.062-0500", "timeZone": "EST"}, 0.0, "10:16 EST"), ({"last": "5"}, None, ""), ({"code": 1, "symbol": "NOPE"}, None, None), ({"last": ""}, None, None),
])  # fmt: skip
def test_what_cnbc_can_answer(found, change, clock):
    quote = quotes.fetch_quote("X", lambda url, **k: Reply(cnbc=found) if "cnbc" in url else Reply(429, meta=None))
    assert quote is None if clock is None else (quote["price"], quote["change"], quote["time"]) == (5.0, change, clock)


@pytest.mark.parametrize("symbol, name", [("^GSPC", ".SPX"), ("BRK-B", "BRK.B")])
def test_cnbc_has_its_own_names(symbol, name, caplog):
    asked = []
    assert quotes.fetch_quote(symbol, lambda url, params, **k: asked.append(params.get("symbols")) or Reply(429, meta=None)) is None
    assert asked == [None, None, name] and "quote_failed sources=query1:TypeError,query2:TypeError,cnbc:KeyError" in caplog.text and "BRK" not in caplog.text


def test_many_quotes_leave_room_for_what_the_search_cites(ask):
    answer = ask("How is the stock market doing today?", get=yahoo([]))[0]
    assert answer.endswith("Sources: [Yahoo Finance: SPY](https://finance.yahoo.com/quote/SPY), [NFL Power Rankings](https://www.nfl.com/news/rankings)")


def test_when_the_market_opens_needs_no_quote(ask):
    asked = []
    _, _, model, _ = ask("what time does the stock market open", get=yahoo(asked))
    assert asked == [] and len(model.searches) == 1


@pytest.mark.parametrize("meta", [None, {}, {"regularMarketPrice": None}, {"regularMarketPrice": "x"}])
def test_no_price_is_no_quote(meta):
    assert quotes.fetch_quote("AAPL", lambda *a, **k: Reply(meta=meta)) is None


def test_a_quote_with_little_known_and_an_index():
    asked = []
    found = quotes.fetch_quote("GSPC", lambda url, **k: asked.append(url) or Reply(meta={"regularMarketPrice": 7000, "exchangeTimezoneName": "No/Where", "regularMarketTime": 1}))
    assert quotes.as_line(found) == "- GSPC: price=7000.0 [Yahoo Finance: GSPC](https://finance.yahoo.com/quote/%5EGSPC)" and asked[0].endswith("/%5EGSPC")


def test_the_updater_uses_the_same_quotes(monkeypatch):
    monkeypatch.setattr(updater.requests, "get", yahoo([]))
    assert updater.fetch_stock_quotes(["AAPL"]) == [{"symbol": "AAPL", "close": 339.98, "volume": 5, "date": "2026-12-30", "time": "16:00 EST", "source": "Yahoo Finance"}]
