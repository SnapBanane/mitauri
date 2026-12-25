"""Stock quotes from Yahoo Finance's public chart data, which needs no account but is unofficial, so it
could change without warning. Prices can be delayed, so they're not for trading."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HEADERS = {"User-Agent": "Mozilla/5.0"}
TIMEOUT_SECONDS = 15
MAX_SYMBOLS = 10


def parse_quote(symbol: str, data: dict) -> dict:
    results = (data.get("chart") or {}).get("result") or []
    if not results:
        return {"symbol": symbol, "error": "No data for this symbol."}
    meta = results[0]["meta"]
    if meta.get("regularMarketPrice") is None or meta.get("regularMarketTime") is None:
        return {"symbol": symbol, "error": "No price for this symbol."}
    price, previous = meta["regularMarketPrice"], meta.get("chartPreviousClose")
    return {
        "symbol": meta.get("symbol", symbol),
        "name": meta.get("longName") or meta.get("shortName"),
        "price": price,
        "currency": meta.get("currency"),
        "change_percent": round((price - previous) / previous * 100, 2) if previous else None,
        "as_of": datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc).isoformat(),
    }


def _quote(symbol: str) -> dict:
    request = Request(URL.format(symbol=quote(symbol.strip().upper(), safe="")), headers=HEADERS)
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return parse_quote(symbol, json.load(response))
    except HTTPError as error:
        if error.code == 404:
            return {"symbol": symbol, "error": "No data for this symbol."}
        return {"symbol": symbol, "error": "The stock service couldn't be reached."}
    except (OSError, ValueError, KeyError, TypeError):  # one symbol's trouble mustn't hide the others' prices
        return {"symbol": symbol, "error": "The stock service couldn't be reached."}


def quotes(symbols: list[str]) -> list[dict]:
    """All at once, as someone is waiting for the answer."""
    if not symbols:
        return []
    with ThreadPoolExecutor(MAX_SYMBOLS) as pool:
        return list(pool.map(_quote, symbols[:MAX_SYMBOLS]))
