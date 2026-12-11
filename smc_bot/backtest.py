"""
Backtest the 1H liquidity -> 15m sweep -> 5m CHoCH model on past candles.

  python -m smc_bot.backtest                       # both symbols, last 5000 5m candles from Twelve Data
  python -m smc_bot.backtest --symbol XAUUSD
  python -m smc_bot.backtest --csv XAUUSD=gold_5m.csv   # your own 5m export: time,open,high,low,close

Uses exactly the same code as the live bot. If TP and SL fall inside the same
5m candle it is counted as a loss.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from . import settings as S
from .data import closed_only, fetch_twelvedata, load_csv
from .news import load_windows
from .strategy import run_strategy


def report(sym, bars, res, d):
    tz = ZoneInfo(S.TIMEZONE)
    fmt = lambda t: datetime.fromtimestamp(t, tz).strftime("%d %b %H:%M")
    print(f"\n=== {sym}  {fmt(bars[0].t)} → {fmt(bars[-1].t)}  ({len(bars)} x 5m candles) ===")
    counts = Counter(e.kind for e in res.events)
    print(f"Sweeps taken: {counts['sweep']}  ignored by filters: {counts['sweep_filtered']}  "
          f"no CHoCH: {counts['sweep_expired'] + counts['sweep_failed']}  setups: {counts['setup']}  "
          f"not filled: {counts['expired'] + counts['missed']}")
    print(f"Skipped (range too tight / stop too wide): {counts['skipped']}  days paused: {counts['paused']}")
    wins = losses = bes = 0
    net = net_r = 0.0
    for e in res.events:
        x = e.data
        if e.kind in ("tp", "sl", "be"):
            pnl = (x["exit"] - x["entry"]) if x["side"] == "BUY" else (x["entry"] - x["exit"])
            net += pnl
            net_r += pnl / x["risk"]
            wins += e.kind == "tp"
            losses += e.kind == "sl"
            bes += e.kind == "be"
            print(f"{fmt(x['fill_t'])}  {x['side']:<4} entry {x['entry']:.{d}f}  SL {x['risk']:.{d}f} away  "
                  f"TP 1:{x['rr']:.1f}  -> {e.kind.upper()} {pnl:+.{d}f} ({pnl / x['risk']:+.1f}R)  (closed {fmt(e.t)})")
    if res.trade:
        print(f"Still open: {res.trade['side']} from {res.trade['entry']:.{d}f}")
    n = wins + losses + bes
    print(f"Trades: {n}  Wins: {wins}  Losses: {losses}  Breakeven: {bes}  "
          f"Win rate: {(wins / n * 100 if n else 0):.1f}%  Net: {net:+.{d}f} price units ({net_r:+.1f}R)")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", choices=list(S.SYMBOLS))
    p.add_argument("--csv", action="append", help="SYMBOL=path.csv")
    a = p.parse_args()
    csv_map = dict(x.split("=", 1) for x in (a.csv or []))
    try:
        news = load_windows(S.NEWS)   # the feed only covers the current week
    except Exception:
        news = []
    for sym, cfg in S.SYMBOLS.items():
        if a.symbol and sym != a.symbol:
            continue
        if sym in csv_map:
            bars = load_csv(csv_map[sym])
        elif csv_map:
            continue
        else:
            bars = closed_only(fetch_twelvedata(cfg["data_symbol"], S.ENTRY_TF, 5000), S.ENTRY_TF)
        res = run_strategy(bars, S.ENGINE, S.STRATEGY, cfg, news)
        report(sym, bars, res, cfg["decimals"])


if __name__ == "__main__":
    main()
