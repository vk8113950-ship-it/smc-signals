"""Candle data: Twelve Data API (XAU/USD and BTC/USD) or a local CSV."""

from __future__ import annotations

import csv
import os
import time
from datetime import datetime, timezone

import requests

from .smc import Bar

INTERVAL_SECONDS = {
    "1min": 60, "5min": 300, "15min": 900, "30min": 1800, "45min": 2700,
    "1h": 3600, "2h": 7200, "4h": 14400,
}


class DataError(Exception):
    pass


def _parse_time(s: str) -> int:
    s = s.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    if s.isdigit():
        v = int(s)
        return v // 1000 if v > 10**12 else v
    raise DataError(f"Unrecognised time format: {s}")


def fetch_twelvedata(symbol: str, interval: str, outputsize: int, api_key: str | None = None) -> list[Bar]:
    api_key = api_key or os.environ.get("TWELVEDATA_API_KEY")
    if not api_key:
        raise DataError("TWELVEDATA_API_KEY is not set")
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": min(outputsize, 5000),
        "timezone": "UTC",
        "apikey": api_key,
    }
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=30)
            j = r.json()
        except Exception as e:  # network hiccup
            last_err = str(e)
            time.sleep(5)
            continue
        if j.get("status") == "ok":
            bars = [
                Bar(_parse_time(v["datetime"]), float(v["open"]), float(v["high"]),
                    float(v["low"]), float(v["close"]))
                for v in j.get("values", [])
            ]
            bars.sort(key=lambda b: b.t)
            return bars
        last_err = j.get("message", str(j))
        if j.get("code") == 429:      # per-minute limit: wait and retry
            time.sleep(20)
            continue
        break
    raise DataError(f"Twelve Data error for {symbol}: {last_err}")


def load_csv(path: str) -> list[Bar]:
    """CSV with columns time,open,high,low,close (header names are case-insensitive;
    'datetime' or 'date' also accepted for time)."""
    bars = []
    with open(path, newline="") as f:
        rows = csv.DictReader(f)
        for row in rows:
            r = {k.strip().lower(): v for k, v in row.items()}
            t = r.get("time") or r.get("datetime") or r.get("date")
            bars.append(Bar(_parse_time(t), float(r["open"]), float(r["high"]),
                            float(r["low"]), float(r["close"])))
    bars.sort(key=lambda b: b.t)
    return bars


def closed_only(bars: list[Bar], interval: str, now: float | None = None) -> list[Bar]:
    """Drop the candle that is still forming."""
    now = time.time() if now is None else now
    step = INTERVAL_SECONDS[interval]
    return [b for b in bars if b.t + step <= now]
