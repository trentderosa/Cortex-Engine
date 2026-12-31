"""Live quotes, weather and search results are context for the model. They never replace what it answered, and are only looked up when the user asks for them."""
import time

import pytest

from cortex_engine.core.chat_service import ChatService

HOURS = "The New York Stock Exchange opens at 9:30 a.m. Eastern Time, Monday to Friday."
RESULTS = [
    {"title": "Stock Market Hours", "url": "https://example.com/hours", "snippet": "The stock market is open from 9:30 a.m. to 4 p.m. Eastern Time on weekdays."},
    {"title": "NYSE Holidays", "url": "https://example.com/holidays", "snippet": "The market is closed on nine holidays each year, among them Christmas Day."},
]


class Model:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def chat(self, messages, **_):
        self.asked.append(messages[-1]["content"])
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def chat_stream(self, messages, **_):
        yield self.chat(messages)


class Search:
    def search(self, query, max_results=5, **_):
        return [dict(item) for item in RESULTS]


class Reply:
    def __init__(self, data):
        self.data, self.content, self.text = data, b"<rss/>", ""

    def json(self):
        return self.data


@pytest.fixture
def ask(monkeypatch):
    """ask(question, *what the model answers) through both ways; gives the answer, the prompts, and the addresses that were looked up."""

    def run(way, question, *answers, results=True, quotes=True):
        model = Model(*answers)
        service = ChatService(llm=model, chunks=[], web_search_tool=Search() if results else None, local_only=False)
        service.live_store = type("Empty", (), {"get_latest": lambda *a, **k: []})()
        looked = []

        def get(url, params=None, **_):
            looked.append(url)
            if "yahoo" in url and quotes:
                return Reply({"chart": {"result": [{"meta": {"symbol": url.rsplit("/", 1)[1], "regularMarketPrice": 512.25, "previousClose": 500}}]}})
            if "geocoding" in url:
                return Reply({"results": [{"latitude": 42.36, "longitude": -71.06}]})
            if "open-meteo" in url:
                return Reply({"current": {"temperature_2m": 31.5, "wind_speed_10m": 9}})
            raise OSError("not in this test")

        monkeypatch.setattr(service, "_http_get", get)
        if way == "ask":
            return service.ask(question, history=[])[0], model.asked, looked
        events = list(service.ask_stream(question, history=[]))
        assert [kind for kind, _ in events].count("replace") == len(model.asked) - 1, "nothing on the page changes unless the model answered again"
        return events[-1][1]["answer"], model.asked, looked

    return run


both = pytest.mark.parametrize("way", ["ask", "stream"])


@both
@pytest.mark.parametrize("results", [True, False])
@pytest.mark.parametrize("question, answer", [
    ("what time does the stock market open", HOURS),
    ("What is a stock split?", "A stock split gives each owner more shares, each worth less."),
    ("how does the weather affect flights", "Storms, wind and low clouds cause most delays."),
    ("What is the best hotel near the train station?", "The one next to the station."),
    ("How do I market my small business?", "Begin with the customers you have."),
    ("how does breaking news spread", "Mostly through phones."),
])  # fmt: skip
def test_an_ordinary_question_keeps_the_models_answer(ask, way, question, answer, results):
    said, asked, looked = ask(way, question, answer, results=results)
    assert said == answer and len(asked) == 1
    assert not [url for url in looked if "yahoo" in url or "stooq" in url or "open-meteo" in url]
    assert ("NYSE Holidays" in asked[0]) is results, "what the search found goes to the model"


@both
@pytest.mark.parametrize("answer", ["Nvidia is up a little today.", "NVDA trades at $512.25, up 2.45% today."])
def test_a_quote_is_context_and_the_model_answers(ask, way, answer):
    said, asked, looked = ask(way, "What is NVDA trading at?", answer)
    assert said == answer + "\n\nSources: [Yahoo Finance: NVDA](https://finance.yahoo.com/quote/NVDA)" and "NVDA: price=512.25, change=+2.45%" in asked[0] and [url for url in looked if "yahoo" in url] == ["https://query1.finance.yahoo.com/v8/finance/chart/NVDA"]


@both
def test_without_quotes_the_model_still_answers(ask, way):
    said, asked, _ = ask(way, "AAPL stock price", "Apple closed near its high this week.", quotes=False)
    assert said == "Apple closed near its high this week." and "Stock Market Hours" in asked[0]


@both
def test_the_weather_is_context_and_the_model_answers(ask, way):
    said, asked, _ = ask(way, "What's the weather in Boston today?", "It is 31 degrees in Boston.")
    assert said == "It is 31 degrees in Boston." and "31.5" in asked[0]


@both
def test_a_refusal_is_answered_again_by_the_model_and_never_by_a_template(ask, way):
    refusal = "I don't have access to live data. As of my last update it was higher."
    said, asked, _ = ask(way, "How is the stock market doing today?", refusal, "Stocks are up today.")
    assert said.startswith("Stocks are up today.\n\nSources: [Yahoo Finance: SPY](") and len(asked) == 2
    said, asked, _ = ask(way, "How is the stock market doing today?", refusal, results=False, quotes=False)
    assert said == refusal, "even then the words are the model's"


@pytest.fixture
def service():
    return ChatService(llm=Model("x"), chunks=[], local_only=True)


@pytest.mark.parametrize("question, symbols", [
    ("AAPL price", ["AAPL"]), ("What is NVDA trading at?", ["NVDA"]), ("how much is tesla stock", ["TSLA"]), ("$pltr", ["PLTR"]), ("Tesla stock", ["TSLA"]), ("nvda", ["NVDA"]), ("Is Apple up today?", ["AAPL"]),
    ("How is the stock market doing today?", []), ("is the market down", []), ("How did the Dow do today?", ["DIA"]), ("how's the market", []), ("What is the RIVN share price?", ["RIVN"]), ("WHAT IS THE PRICE OF NVDA", ["NVDA"]),
    ("AAPL today", ["AAPL"]), ("what did AAPL close at", ["AAPL"]), ("where is NVDA at", ["NVDA"]), ("check TSLA", ["TSLA"]), ("TSLA after hours", ["TSLA"]), ("what is apple stock at", ["AAPL"]), ("What’s Tesla at right now?", ["TSLA"]),
])  # fmt: skip
def test_what_asks_for_a_quote(service, question, symbols):
    assert service._needs_market_context(question) and service._extract_symbols_from_question(question) == symbols


@pytest.mark.parametrize("question", [
    "what time does the stock market open", "when does the NYSE close", "is the stock market open today", "What are the trading hours of the Nasdaq?", "why do stock prices fall when rates rise",
    "how does the stock market work", "what is a stock", "Explain market cap", "What is the price of eggs in NYC?", "how do I market my app", "who founded Apple", "my arm hurts, what is it worth to see a doctor",
    "Is artificial intelligence worth it?", "How did the war end?", "Write a story about a supermarket",
    "HELLO", "PDF?", "What is Apple?", "what did Apple announce today", "is Apple open today", "where is Apple", "how many apples are in a pie today",
])  # fmt: skip
def test_what_does_not_ask_for_a_quote(service, question):
    assert not service._needs_market_context(question)


@pytest.mark.parametrize("question, live", [
    ("What's the weather in Boston?", True), ("weather", True), ("Will it rain tomorrow?", True), ("is it cold outside", True), ("How hot is it in Phoenix", True), ("temperature right now", True), ("Forecast for Denver", True), ("Do I need an umbrella, is rain coming tonight?", True),
    ("Boston weather", True), ("weather boston", True), ("what is the Boston weather", True), ("New York weather tomorrow", True), ("Will it be rainy in Boston this weekend?", True), ("hourly forecast", True), ("10 day forecast", True), ("weather update", True), ("my weather", True), ("weather forecast", True), ("check the weather", True), ("Boston weather please", True), ("show me the 10-day weather forecast", True),
    ("give me a 30 day forecast of cash flow", False), ("extended forecast model in my document", False), ("fix my weather app", False), ("add weather radar to the project", False), ("my weather dashboard code crashes", False), ("Can you check the weather station firmware?", False), ("summarize the hourly forecast section of the report", False), ("severe weather", False), ("weather balloons", False), ("What is a weather forecast", False),
    ("how does the weather affect flights", False), ("why does it rain", False), ("best hotel in Boston", False), ("What is a cold front?", False), ("I have a cold now", False), ("Which window is open today?", False), ("train to Boston today", False), ("history of weather balloons", False),
])  # fmt: skip
def test_what_asks_for_the_weather_now(service, question, live):
    assert service._needs_weather_context(question) is live and (service._classify_query(question) == "weather") is live


@pytest.mark.parametrize("question, category", [("what does underscore mean in python", "general_factual"), ("where can I buy a matchbox", "general_factual"), ("who won the NBA game", "sports"), ("NBA scores", "sports"), ("latest news", "current_events_news"), ("what is a newsletter", "general_factual")])
def test_topics_are_whole_words(service, question, category):
    assert service._classify_query(question) == category


def test_the_search_for_market_hours_is_not_about_quotes(service):
    assert not any("SPY" in query for query in service._web_queries("what time does the stock market open"))
    assert any("SPY" in query for query in service._web_queries("how is the stock market doing today"))


@pytest.mark.parametrize("text", [
    HOURS, "It opens at 9:30 a.m. and closes at 4 p.m. on weekdays.", "The U.S. market is closed.", "Use `os.path.join` for that.", "- opens at 9:30 a.m.\n- closes at 4 p.m.", "The U.S. is big. So is Canada.",
])  # fmt: skip
def test_abbreviations_and_code_stay_as_they_are(service, text):
    assert service._normalize_response_punctuation(text) == text


def test_a_sentence_still_gets_its_space_and_capital(service):
    assert service._normalize_response_punctuation("it opens at nine.it closes at four.") == "It opens at nine. It closes at four."


@pytest.mark.parametrize("question", ["What's the weather in Boston today?", "weather in Boston", "Will it rain in Boston tomorrow?", "Boston weather", "weather Boston?", "what is the Boston weather today", "Will it be rainy in Boston this weekend?"])
def test_the_place_is_found_also_before_a_question_mark(service, question):
    assert service._extract_weather_location_from_question(question) == "Boston"


@pytest.mark.parametrize("question, place", [("current Boston weather", "Boston"), ("Boston weather please", "Boston"), ("Boston weather forecast", "Boston"), ("weather in the city of London", "the city of London"), ("10 day forecast for Salt Lake City", "Salt Lake City"), ("New York weather this weekend", "New York")])
def test_only_the_place_is_looked_up(service, question, place):
    assert service._extract_weather_location_from_question(question) == place


@pytest.mark.parametrize("question", [
    "what is the current weather", "local weather", "today's weather", "today’s weather", "my weather", "weather forecast", "what is the weather forecast", "weather update", "weather radar", "weather please", "weather in the morning",
    "hourly forecast", "10 day forecast", "10-day weather forecast", "what's the weather forecast for today", "what is the weather forecast for this weekend", "demand forecast", "how is your weather", "I love this weather", "weather", "weather tomorrow", "bad weather",
])  # fmt: skip
def test_a_word_that_is_no_place_is_never_looked_up_as_one(service, question):
    """Else the weather of some town of that name would be given as the user's own."""
    assert service._extract_weather_location_from_question(question) is None


@pytest.mark.parametrize("text", ["a" + " " * 6000 + "b", "weather " * 750, "in " * 2000, "Boston weather" + " " * 5000 + "x"])
def test_a_long_message_is_sorted_fast(service, text):
    started = time.perf_counter()
    service._classify_query(text)
    service._extract_weather_location_from_question(text)
    assert time.perf_counter() - started < 1
