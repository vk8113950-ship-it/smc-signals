"""
SMC (LuxAlgo rules) Telegram alert bot for XAUUSD and BTCUSD.
1H liquidity -> 15m sweep -> 5m CHoCH/BOS entry.

Run once (GitHub Actions / cron):   python -m smc_bot.main
Keep running on a laptop:           python -m smc_bot.main --loop
Print instead of sending:           python -m smc_bot.main --dry-run
Send a market snapshot now:         python -m smc_bot.main --status
"""

from __future__ import annotations

import argparse
import json
import os
import time
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import settings as S
from .data import INTERVAL_SECONDS, DataError, closed_only, fetch_twelvedata, load_csv
from .smc import BEAR, BULL
from .news import load_windows
from .strategy import run_strategy
from .telegram import Telegram

STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")
STEP = INTERVAL_SECONDS[S.ENTRY_TF]


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def fp(x, d):
    return f"{x:,.{d}f}"


def clock(ts: int) -> str:
    return datetime.fromtimestamp(ts, ZoneInfo(S.TIMEZONE)).strftime("%d %b %H:%M")


def hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, ZoneInfo(S.TIMEZONE)).strftime("%I:%M %p").lstrip("0")


def news_heads_up_text(w) -> str:
    return f"📅 <b>{w.title}</b> {hm(w.event_t)}\n⏸ No new trades {hm(w.start)} – {hm(w.end)}"


def short_levels(levels, d):
    return ", ".join(f"{lv.label} {fp(lv.price, d)}" for lv in levels[:2])


def pre(lines):
    """Monospace block so the numbers line up in Telegram."""
    return "<pre>" + "\n".join(lines) + "</pre>"


def signed(x, d):
    return f"{'+' if x >= 0 else '−'}{fp(abs(x), d)}"


def format_event(sym, ev, d):
    x = ev.data
    k = ev.kind
    side = x.get("side", "")
    icon = "🟢" if side == "BUY" else "🔴"

    if k == "sweep":
        up = x["dir"] == BEAR                       # buy-side (highs) swept -> look for sells
        arrow = "⬆️" if up else "⬇️"
        want = "SELL" if up else "BUY"
        return (f"💧 <b>{sym}</b> sweep {arrow} {fp(x['extreme'], d)}\n"
                f"Took {short_levels(x['levels'], d)}\n"
                f"Watching 5m for {want}")
    if k == "setup":
        kind = "MARKET" if x["market"] else "LIMIT"
        return (f"{icon} <b>{side} {sym}</b> · {kind}\n"
                + pre([f"Entry {fp(x['entry'], d)}",
                       f"SL    {fp(x['sl'], d)}  {signed(-x['risk'], d)}",
                       f"TP    {fp(x['tp'], d)}  {signed(x['reward'], d)}"])
                + f"\nR:R 1:{x['rr']:.1f}"
                + ("" if x["market"] else f" · valid {S.STRATEGY['fill_window_minutes']}m")
                + f"\n{x['sweep']['levels'][0].label} sweep → 5m {x['structure']['tag']}")
    if k == "filled":
        return f"▶️ <b>{sym} {side}</b> filled @ {fp(x['entry'], d)}"
    if k == "breakeven":
        return f"🔒 <b>{sym} {side}</b> move SL → {fp(x['entry'], d)}"
    if k in ("tp", "sl", "be"):
        pts = (x["exit"] - x["entry"]) if side == "BUY" else (x["entry"] - x["exit"])
        icon2, word = {"tp": ("✅", "TP"), "sl": ("❌", "SL"), "be": ("⚪", "breakeven")}[k]
        return f"{icon2} <b>{sym} {side}</b> {signed(pts, d)} ({word})"
    if k == "expired":
        return f"⌛ {sym} {side} limit not filled — cancelled"
    if k == "missed":
        return f"⏭ {sym} {side} missed — price left without entry"
    if k == "skipped":
        return f"➖ {sym} {side} skipped · {x['skip']}"
    if k == "paused":
        return f"⏸ <b>{sym} paused today</b> · {x['losses']} losses"
    if k == "news_cancel":
        return f"📰 {sym} {side} limit cancelled · {x['news']} {hm(x['news_t'])}"
    if k == "news_warning":
        return (f"⚠️ <b>{sym} {side} open</b> · {x['news']} {hm(x['news_t'])}\n"
                f"Close or move SL → {fp(x['entry'], d)}")
    if k in ("sweep_expired", "sweep_failed"):
        why = "no 5m CHoCH" if k == "sweep_expired" else "sweep failed"
        return f"➖ {sym} sweep {fp(x['extreme'], d)} dropped · {why}"
    if k == "sweep_filtered":
        return f"➖ {sym} sweep {fp(x['extreme'], d)} ignored · {x['why']}"
    return None


ALERT_KEY = {"news_cancel": "news_cancel", "news_warning": "news_warning",
             "sweep": "sweep", "setup": "setup", "filled": "filled", "tp": "exit", "sl": "exit",
             "be": "exit", "breakeven": "breakeven", "skipped": "skipped", "paused": "paused",
             "expired": "cancelled", "missed": "cancelled", "sweep_expired": "sweep_no_entry",
             "sweep_failed": "sweep_no_entry", "sweep_filtered": "sweep_filtered"}


def status_text(sym, res, d, next_news=None):
    last = res.bars[-1]
    lines = [f"📊 <b>{sym} {fp(last.c, d)}</b> · {hm(last.t + STEP)}"]
    snap = res.htf_snapshot
    if snap and snap[0] is not None and snap[1] is not None:
        top, bottom, sw, _ = snap
        eq = (top + bottom) / 2
        trend = "up" if sw == BULL else "down" if sw == BEAR else "flat"
        look = "SELLS (premium)" if last.c > eq else "BUYS (discount)"
        lines.append(f"Look for {look} · 1H {trend}")
        lines.append(f"Range {fp(bottom, d)}–{fp(top, d)} · mid {fp(eq, d)}")
    above = sorted([lv.price for lv in res.levels if lv.side == "high" and lv.price > last.c])[:3]
    below = sorted([lv.price for lv in res.levels if lv.side == "low" and lv.price < last.c], reverse=True)[:3]
    if above:
        lines.append("▲ " + " · ".join(fp(p, d) for p in above))
    if below:
        lines.append("▼ " + " · ".join(fp(p, d) for p in below))
    if res.trade:
        p = res.trade
        lines.append(f"Open {p['side']} {fp(p['entry'], d)} · SL {fp(p['sl'], d)} · TP {fp(p['tp'], d)}")
    elif res.pending:
        p = res.pending
        lines.append(f"Pending {p['side']} {fp(p['entry'], d)} · SL {fp(p['sl'], d)} · TP {fp(p['tp'], d)}")
    elif res.armed:
        want = "BUY" if res.armed["dir"] == BULL else "SELL"
        lines.append(f"Watching: sweep {fp(res.armed['extreme'], d)} → 5m {want}")
    else:
        lines.append("No setup")
    if res.paused_today:
        lines.append("⏸ Paused today (2 losses)")
    if next_news:
        lines.append(f"📅 {next_news.title} {hm(next_news.event_t)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, indent=2)


# --------------------------------------------------------------------------- #
def process_symbol(sym, bars, state, tg, force_status=False, news=None, status_to=None):
    cfg = S.SYMBOLS[sym]
    d = cfg["decimals"]
    if len(bars) < 1500:
        print(f"{sym}: only {len(bars)} candles, skipping")
        return
    res = run_strategy(bars, S.ENGINE, S.STRATEGY, cfg, news)
    st = state.setdefault(sym, {"last_bar": None})
    last = st.get("last_bar")
    newest = bars[-1].t
    if last is not None:
        oldest_ok = newest - S.MAX_CATCHUP_MINUTES * 60
        for ev in res.events:
            if ev.t > last and ev.t >= oldest_ok and S.ALERTS.get(ALERT_KEY.get(ev.kind, ""), False):
                msg = format_event(sym, ev, d)
                if msg:
                    tg.send(msg)
    if last is None or force_status or status_to:
        nxt = [w for w in (news or []) if w.end > time.time()] if cfg.get("news_filter", True) else []
        txt = status_text(sym, res, d, nxt[0] if nxt else None)
        if last is None or force_status:
            tg.send(txt)                       # everyone
        else:
            tg.send(txt, to=sorted(status_to))  # only the chat(s) that asked
    st["last_bar"] = newest


SYMBOL_ALIASES = {
    "gold": ["XAUUSD"], "xau": ["XAUUSD"], "xauusd": ["XAUUSD"],
    "btc": ["BTCUSD"], "bitcoin": ["BTCUSD"], "btcusd": ["BTCUSD"],
}

HELP_TEXT = ("🤖 <b>Commands</b>\n"
             "/status — both markets\n"
             "/status gold — XAUUSD only\n"
             "/status btc — BTCUSD only\n"
             "Replies come with the next check (within 5 min).")


def run_once(args):
    state = load_state(args.state)
    tg = Telegram(dry_run=args.dry_run)
    if not state.get("_started_v5"):
        tg.send("🤖 <b>SMC bot on</b> · XAUUSD & BTCUSD\n1H liquidity → 15m sweep → 5m entry")
        state["_started_v5"] = True

    news = []
    try:
        news = load_windows(S.NEWS)
    except Exception:
        traceback.print_exc()

    # one heads-up per news event, shortly before it
    sent = state.setdefault("news_sent", [])
    now = time.time()
    for w in news:
        if S.ALERTS.get("news_heads_up", True) and w.event_t - S.NEWS.get("heads_up_minutes", 60) * 60 <= now < w.end \
                and w.event_t not in sent:
            tg.send(news_heads_up_text(w))
            sent.append(w.event_t)
    state["news_sent"] = sent[-50:]

    # Telegram commands sent since the last run: /status, /status gold, /help
    asked: dict[str, set] = {}
    cmds, state["tg_offset"] = tg.get_commands(state.get("tg_offset"))
    for chat, cmd, arg in cmds:
        if cmd in ("/status", "status"):
            for sym in SYMBOL_ALIASES.get(arg, list(S.SYMBOLS)):
                asked.setdefault(sym, set()).add(chat)
        elif cmd in ("/help", "/start", "help"):
            tg.send(HELP_TEXT, to=[chat])

    csv_map = dict(x.split("=", 1) for x in (args.csv or []))
    for sym, cfg in S.SYMBOLS.items():
        try:
            if sym in csv_map:
                bars = load_csv(csv_map[sym])
            else:
                bars = closed_only(fetch_twelvedata(cfg["data_symbol"], S.ENTRY_TF, S.HISTORY_BARS), S.ENTRY_TF)
            process_symbol(sym, bars, state, tg, force_status=args.status, news=news,
                           status_to=asked.get(sym))
        except DataError as e:
            print(f"{sym}: {e}")
        except Exception:
            traceback.print_exc()
    save_state(args.state, state)


def main():
    p = argparse.ArgumentParser(description="SMC Telegram bot")
    p.add_argument("--dry-run", action="store_true", help="print messages instead of sending")
    p.add_argument("--loop", action="store_true", help="keep running, check after every 5m candle")
    p.add_argument("--status", action="store_true", help="send a snapshot of both markets now")
    p.add_argument("--state", default=STATE_FILE)
    p.add_argument("--csv", action="append", help="SYMBOL=path.csv of 5m candles (testing)")
    args = p.parse_args()

    if not args.loop:
        run_once(args)
        return
    while True:
        run_once(args)
        args.status = False
        now = time.time()
        wake = (now // STEP + 1) * STEP + 20      # 20 s after the next candle closes
        print(f"next check {datetime.fromtimestamp(wake, timezone.utc):%H:%M:%S} UTC")
        time.sleep(max(5, wake - now))


if __name__ == "__main__":
    main()
