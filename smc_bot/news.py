"""
High-impact news calendar (ForexFactory weekly feed, free, no key) plus any
events you add by hand in settings.NEWS["extra_events"].

Each event becomes a blackout window [event - before, event + after] in which
the bot takes no new setups, cancels pending limits and warns about open trades.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CACHE_FILE = os.path.join(os.path.dirname(__file__), "news_cache.json")


@dataclass
class NewsWindow:
    title: str
    event_t: int       # unix seconds UTC
    start: int
    end: int

    def overlaps(self, t0, t1):
        return t0 < self.end and t1 > self.start


def _parse(s: str) -> int:
    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _fetch_feed(cache_hours: float) -> list[dict]:
    """Weekly calendar, cached on disk so the feed is hit at most every few hours."""
    try:
        with open(CACHE_FILE) as f:
            cached = json.load(f)
        if time.time() - cached.get("fetched", 0) < cache_hours * 3600:
            return cached["events"]
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        cached = None
    try:
        r = requests.get(FEED_URL, timeout=20, headers={"User-Agent": "smc-telegram-bot"})
        r.raise_for_status()
        events = r.json()
        with open(CACHE_FILE, "w") as f:
            json.dump({"fetched": time.time(), "events": events}, f)
        return events
    except Exception as e:
        print(f"news feed unavailable ({e}); using cache / manual events only")
        return cached["events"] if cached else []


def _label(titles: list[str]) -> str:
    low = " ".join(titles).lower()
    if "federal funds rate" in low or "fomc statement" in low:
        return "Fed rate decision (FOMC)"
    if "press conference" in low:
        return "Fed press conference"
    if "cpi" in low:
        return "US CPI inflation"
    if "non-farm" in low:
        return "US jobs report (NFP)"
    return " + ".join(titles[:2])


def load_windows(cfg: dict) -> list[NewsWindow]:
    if not cfg.get("enabled", True):
        return []
    countries = set(cfg.get("countries", ["USD"]))
    impacts = set(cfg.get("impact", ["High"]))
    before = cfg.get("before_minutes", 30) * 60
    after = cfg.get("after_minutes", 60) * 60
    major_words = [w.lower() for w in cfg.get("major_keywords", [])]
    m_before = cfg.get("major_before_minutes", 60) * 60
    m_after = cfg.get("major_after_minutes", 120) * 60

    raw = []
    if cfg.get("use_calendar_feed", True):
        for e in _fetch_feed(cfg.get("cache_hours", 6)):
            if e.get("country") in countries and e.get("impact") in impacts:
                try:
                    raw.append((e["title"], _parse(e["date"])))
                except (KeyError, ValueError):
                    continue
    for when, title in cfg.get("extra_events", []):
        raw.append((title, _parse(when)))

    # merge events at the same minute into one window ("FOMC Statement + Federal Funds Rate")
    by_time: dict[int, list[str]] = {}
    for title, t in raw:
        by_time.setdefault(t, [])
        if title not in by_time[t]:
            by_time[t].append(title)

    windows = []
    for t, titles in sorted(by_time.items()):
        major = any(w in x.lower() for x in titles for w in major_words)
        b, a = (m_before, m_after) if major else (before, after)
        windows.append(NewsWindow(_label(titles), t, t - b, t + a))
    return windows


def active_window(windows, t0, t1):
    for w in windows:
        if w.overlaps(t0, t1):
            return w
    return None
