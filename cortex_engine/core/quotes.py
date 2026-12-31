"""Stock quotes from Yahoo Finance or CNBC, for the hosted app. Local Cortex never gets here: ChatService and the updater don't look anything up there."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable
from urllib.parse import quote as url_quote
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Yahoo answers 429 to the default name of `requests`, and to an empty one.
HEADERS = {"User-Agent": "CortexEngine/1.0", "Accept": "application/json"}
_INDEXES = {"GSPC": ("^GSPC", ".SPX"), "DJI": ("^DJI", ".DJI"), "IXIC": ("^IXIC", ".IXIC")}  # what Yahoo and CNBC call them


def fetch_quote(symbol: str, get: Callable) -> dict | None:
    """The latest price of one symbol, or None. get(url, params=, headers=, timeout=) returns a response, or raises."""
    key = symbol.strip().upper().lstrip("^")
    at_yahoo, at_cnbc = _INDEXES.get(key, (key, key.replace("-", ".")))  # BRK-B is BRK.B at CNBC
    failed = []
    # Yahoo refuses the servers of some hosting companies, Render's among them, so CNBC is behind it.
    for name, ask in (("query1", _yahoo), ("query2", _yahoo), ("cnbc", _cnbc)):
        try:
            return {"symbol": key, **ask(name, at_cnbc if name == "cnbc" else at_yahoo, get)}
        except Exception as exc:  # not reachable, refused, or no such symbol
            failed.append(f"{name}:{getattr(getattr(exc, 'response', None), 'status_code', None) or type(exc).__name__}")
    logger.warning("quote_failed sources=%s", ",".join(failed))
    return None


def _yahoo(host: str, ticker: str, get: Callable) -> dict:
    url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{url_quote(ticker, safe='')}"
    meta = get(url, params={"range": "1d", "interval": "5m"}, headers=HEADERS, timeout=8).json()["chart"]["result"][0]["meta"]
    price = float(meta["regularMarketPrice"])
    before = meta.get("previousClose") or meta.get("chartPreviousClose")
    try:
        made = datetime.fromtimestamp(int(meta["regularMarketTime"]), ZoneInfo(meta.get("exchangeTimezoneName") or "America/New_York"))  # at the exchange
    except (KeyError, TypeError, ValueError, OSError):  # an unknown time zone is a KeyError
        made = None
    return {
        "price": round(price, 4),
        "currency": str(meta.get("currency") or ""),
        "change": round((price - before) / before * 100, 2) if isinstance(before, (int, float)) and before else None,
        "date": f"{made:%Y-%m-%d}" if made else "",
        "time": f"{made:%H:%M %Z}" if made else "",
        "volume": meta.get("regularMarketVolume"),
        "source": "Yahoo Finance",
        "page": f"https://finance.yahoo.com/quote/{url_quote(ticker, safe='')}",
    }


def _cnbc(_: str, ticker: str, get: Callable) -> dict:
    url = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
    found = get(url, params={"symbols": ticker, "requestMethod": "itv", "noform": "1", "output": "json"}, headers=HEADERS, timeout=8).json()["FormattedQuoteResult"]["FormattedQuote"][0]
    price = float(found["last"].replace(",", ""))  # there is no "last" if CNBC doesn't know the symbol
    try:
        change = float(found["change_pct"].rstrip("%").replace(",", ""))
    except (KeyError, AttributeError, ValueError):  # "UNCH"
        change = 0.0 if found.get("change_pct") == "UNCH" else None
    date, _, clock = str(found.get("last_time") or "").partition("T")  # only a date once the market is closed
    return {
        "price": round(price, 4),
        "currency": str(found.get("currencyCode") or ""),
        "change": change,
        "date": date,
        "time": f"{clock[:5]} {found.get('timeZone') or ''}".strip() if clock else "",
        "volume": found.get("volume"),
        "source": "CNBC",
        "page": f"https://www.cnbc.com/quotes/{url_quote(ticker, safe='')}",
    }


def as_line(quote: dict) -> str:
    change = f", change={quote['change']:+.2f}%" if quote["change"] is not None else ""
    currency = f", currency={quote['currency']}" if quote["currency"] else ""
    made = f", time of this price={quote['date']} {quote['time']}".rstrip() if quote["date"] else ""
    return f"- {quote['symbol']}: price={quote['price']}{change}{currency}{made} [{quote['source']}: {quote['symbol']}]({quote['page']})"
