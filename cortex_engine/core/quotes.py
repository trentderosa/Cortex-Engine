"""Stock quotes from Yahoo Finance, for the hosted app. Local Cortex never gets here: ChatService and the updater don't look anything up there."""
from __future__ import annotations

from datetime import datetime
from typing import Callable
from urllib.parse import quote as url_quote
from zoneinfo import ZoneInfo

# Yahoo answers 429 to the default name of `requests`, and to an empty one.
HEADERS = {"User-Agent": "CortexEngine/1.0", "Accept": "application/json"}
HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")  # the second one if the first doesn't answer
_INDEXES = {"GSPC": "^GSPC", "DJI": "^DJI", "IXIC": "^IXIC"}


def fetch_quote(symbol: str, get: Callable) -> dict | None:
    """The latest price of one symbol, or None. get(url, params=, headers=, timeout=) returns a response, or raises."""
    key = symbol.strip().upper().lstrip("^")
    ticker = url_quote(_INDEXES.get(key, key), safe="")
    for host in HOSTS:
        try:
            found = get(f"https://{host}/v8/finance/chart/{ticker}", params={"range": "1d", "interval": "5m"}, headers=HEADERS, timeout=8).json()
            meta = found["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
        except Exception:  # not reachable, refused, or no such symbol
            continue
        before = meta.get("previousClose") or meta.get("chartPreviousClose")
        return {
            "symbol": str(meta.get("symbol") or key).upper(),
            "price": round(price, 4),
            "currency": str(meta.get("currency") or ""),
            "change": round((price - before) / before * 100, 2) if isinstance(before, (int, float)) and before else None,
            "time": _local_time(meta),
            "volume": meta.get("regularMarketVolume"),
        }
    return None


def _local_time(meta: dict) -> datetime | None:
    """When this price was made, at the exchange."""
    try:
        return datetime.fromtimestamp(int(meta["regularMarketTime"]), ZoneInfo(meta.get("exchangeTimezoneName") or "America/New_York"))
    except (KeyError, TypeError, ValueError, OSError):  # an unknown time zone is a KeyError
        return None


def as_line(quote: dict) -> str:
    change = f", change={quote['change']:+.2f}%" if quote["change"] is not None else ""
    currency = f", currency={quote['currency']}" if quote["currency"] else ""
    made = f", time of this price={quote['time']:%Y-%m-%d %H:%M %Z}" if quote["time"] else ""
    return f"- {quote['symbol']}: price={quote['price']}{change}{currency}{made}"
