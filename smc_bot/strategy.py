"""
Multi-timeframe SMC entry model

  1H  (liquidity TF) : where the liquidity is + premium/discount bias
                       - 1H swing highs/lows (LuxAlgo internal 5-bar and swing 50-bar pivots)
                       - 1H equal highs / equal lows
                       - previous day high / low (PDH / PDL, UTC day)
                       - Asian session high / low (00:00-06:00 UTC)
  15m (sweep TF)     : liquidity sweep = candle wicks through an untaken level
                       and CLOSES back on the other side
  5m  (entry TF)     : after the sweep, a 5m CHoCH/BOS in the opposite direction;
                       limit order at the 5m FVG left by that move (else its order block)

Stop and target come from the setup itself:
  SL  = beyond the sweep wick (the price that proves the idea wrong) + a small
        ATR buffer, kept between min/max multiples of the normal 5m candle range
  TP  = just in front of the next liquidity on the other side, if it pays at
        least min_rr; capped at max_rr. Stop moves to entry at breakeven_r.

Sideways-market protection:
  1. room to target  - skip if the next opposite liquidity is closer than min_rr
  2. daily loss stop - after N stop-outs in a day, no new setups until tomorrow
  3. dead market     - skip sweeps when the last hour moved far less than normal

News filter: inside a high-impact news window (news.py) no new sweeps are
taken, pending limits are cancelled and an open trade gets a warning.

Only 5m candles are downloaded; 15m and 1H are built from them (complete candles
only). The whole thing is a deterministic replay, so the live bot and the
backtest use exactly the same logic.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from .news import active_window
from .smc import BEAR, BULL, Bar, analyze

DAY = 86400


@dataclass
class Level:
    price: float
    side: str          # "high" = buy-side liquidity above price, "low" = sell-side below
    label: str
    avail: int         # time from which the level is known (closed candle)
    taken: bool = False


@dataclass
class SEvent:
    t: int             # open time of the entry-TF candle on which it happened
    kind: str
    data: dict = field(default_factory=dict)


@dataclass
class StratResult:
    events: list
    bars: list
    htf_bars: list
    htf_snapshot: Optional[tuple]
    levels: list
    armed: Optional[dict]
    pending: Optional[dict]
    trade: Optional[dict]
    atr: Optional[float]
    paused_today: bool


# --------------------------------------------------------------------------- #
def resample(bars: list[Bar], minutes: int) -> list[Bar]:
    """Build higher-TF candles from lower-TF ones; keep only completed candles."""
    if not bars:
        return []
    step = minutes * 60
    last_end = bars[-1].t + (bars[-1].t - bars[-2].t if len(bars) > 1 else 0)
    out, cur, key = [], None, None
    for b in bars:
        k = b.t - b.t % step
        if k != key:
            if cur:
                out.append(cur)
            key, cur = k, Bar(k, b.o, b.h, b.l, b.c)
        else:
            cur.h, cur.l, cur.c = max(cur.h, b.h), min(cur.l, b.l), b.c
    if cur:
        out.append(cur)
    return [c for c in out if c.t + step <= last_end]


def _atr_series(bars, n):
    """Pine-style ATR (RMA of true range) and a short rolling mean of TR."""
    atr, out, seed = None, [], 0.0
    trs = []
    for i, b in enumerate(bars):
        tr = b.h - b.l if i == 0 else max(b.h - b.l, abs(b.h - bars[i - 1].c), abs(b.l - bars[i - 1].c))
        trs.append(tr)
        if i < n:
            seed += tr
            if i == n - 1:
                atr = seed / n
        else:
            atr = (atr * (n - 1) + tr) / n
        out.append(atr)
    return out, trs


def _build_levels(bars_ltf, htf, res_h, htf_sec, cfg) -> list[Level]:
    use = set(cfg.get("liquidity", ["1h_pivots", "equal_hl", "pdh_pdl", "asian"]))
    levels, seen = [], set()

    def add(price, side, label, avail):
        key = (side, round(price, 6))
        if key in seen:
            return
        seen.add(key)
        levels.append(Level(price, side, label, avail))

    tf = f"{htf_sec // 60}m" if htf_sec < 3600 else f"{htf_sec // 3600}H"
    for ev in res_h.events:
        avail = htf[ev.idx].t + htf_sec
        if ev.kind == "pivot" and "1h_pivots" in use:
            major = ev.data["scope"] == "swing"
            add(ev.data["level"], ev.data["side"], f"{tf} {'swing ' if major else ''}{ev.data['side']}", avail)
        elif ev.kind in ("eqh", "eql") and "equal_hl" in use:
            lv = max(ev.data["level1"], ev.data["level2"]) if ev.kind == "eqh" else \
                min(ev.data["level1"], ev.data["level2"])
            add(lv, "high" if ev.kind == "eqh" else "low",
                f"{tf} equal {'highs' if ev.kind == 'eqh' else 'lows'}", avail)

    days: dict[int, list] = {}
    for b in bars_ltf:
        days.setdefault(b.t - b.t % DAY, []).append(b)
    step = bars_ltf[1].t - bars_ltf[0].t if len(bars_ltf) > 1 else 300
    for d, bs in days.items():
        if "pdh_pdl" in use and len(bs) * step >= 6 * 3600:
            add(max(b.h for b in bs), "high", "PDH", d + DAY)
            add(min(b.l for b in bs), "low", "PDL", d + DAY)
        asia = [b for b in bs if b.t < d + 6 * 3600]
        if "asian" in use and len(asia) * step >= 3 * 3600:
            add(max(b.h for b in asia), "high", "Asian high", d + 6 * 3600)
            add(min(b.l for b in asia), "low", "Asian low", d + 6 * 3600)
    levels.sort(key=lambda lv: lv.avail)
    return levels


def _taken_times(levels, b_sweep, max_age):
    """When each level was first traded through."""
    out = {}
    for lv in levels:
        for c in b_sweep:
            if c.t < lv.avail:
                continue
            if c.t - lv.avail > max_age:
                break
            if (lv.side == "high" and c.h > lv.price) or (lv.side == "low" and c.l < lv.price):
                out[id(lv)] = c.t
                break
    return out


def _in_session(t, sessions):
    if not sessions:
        return True
    h = (t % DAY) / 3600
    return any(a <= h < b if a < b else (h >= a or h < b) for a, b in sessions)


# --------------------------------------------------------------------------- #
def run_strategy(bars: list[Bar], engine_cfg: dict, strat: dict, sym: dict,
                 news_windows: Optional[list] = None) -> StratResult:
    ltf_sec = bars[1].t - bars[0].t
    sweep_min = strat.get("sweep_tf_minutes", 15)
    htf_min = strat.get("liquidity_tf_minutes", 60)
    sweep_sec, htf_sec = sweep_min * 60, htf_min * 60
    tz = ZoneInfo(strat.get("day_timezone", "Asia/Kolkata"))

    def day_of(t):
        return datetime.fromtimestamp(t, tz).date()

    b_sweep = resample(bars, sweep_min)
    b_htf = resample(bars, htf_min)
    ecfg = dict(engine_cfg, ob_tap_signals=False)
    res_h = analyze(b_htf, ecfg, {})
    res_l = analyze(bars, ecfg, {})
    htf_ends = [c.t + htf_sec for c in b_htf]
    atr, trs = _atr_series(bars, strat.get("atr_length", 200))
    quiet_n = max(1, strat.get("dead_market_lookback_minutes", 60) * 60 // ltf_sec)

    def htf_state(at):
        k = bisect.bisect_right(htf_ends, at) - 1
        return res_h.snapshots[k] if k >= 0 else None

    levels = _build_levels(bars, b_htf, res_h, htf_sec, strat)
    max_age = strat.get("level_max_age_hours", 72) * 3600
    taken_at = _taken_times(levels, b_sweep, max_age)

    def untaken(lv, at):
        tt = taken_at.get(id(lv))
        return lv.avail <= at and at - lv.avail <= max_age and (tt is None or tt > at)

    def opposite_liquidity(direction, price, at):
        """Untaken liquidity on the far side of the trade, nearest first."""
        side = "high" if direction == BULL else "low"
        c = [lv for lv in levels if lv.side == side and untaken(lv, at)
             and ((lv.price > price) if direction == BULL else (lv.price < price))]
        return sorted(c, key=lambda lv: abs(lv.price - price))

    # ---- 1) sweeps on the sweep timeframe ----------------------------------
    sweeps_by_end = {}
    for c in b_sweep:
        hit_hi, hit_lo = [], []
        for lv in levels:
            if lv.avail > c.t:
                break
            if lv.taken or c.t - lv.avail > max_age:
                continue
            if lv.side == "high" and c.h > lv.price:
                lv.taken = True
                if c.c < lv.price:
                    hit_hi.append(lv)
            elif lv.side == "low" and c.l < lv.price:
                lv.taken = True
                if c.c > lv.price:
                    hit_lo.append(lv)
        if hit_hi and hit_lo:
            continue
        if hit_lo:
            sweeps_by_end[c.t + sweep_sec] = {"dir": BULL, "extreme": c.l, "t15": c.t,
                                             "levels": sorted(hit_lo, key=lambda x: x.price)}
        elif hit_hi:
            sweeps_by_end[c.t + sweep_sec] = {"dir": BEAR, "extreme": c.h, "t15": c.t,
                                             "levels": sorted(hit_hi, key=lambda x: -x.price)}

    # ---- 2) entry-TF replay --------------------------------------------------
    fvg_by_idx: dict[int, list] = {}
    struct_by_idx: dict[int, list] = {}
    scopes = strat.get("structure_scopes", ["internal", "swing"])
    for ev in res_l.events:
        if ev.kind == "fvg_new":
            fvg_by_idx.setdefault(ev.idx, []).append(ev.data["fvg"])
        elif ev.kind == "structure" and ev.data["scope"] in scopes:
            if strat.get("require_choch", False) and ev.data["tag"] != "CHoCH":
                continue
            struct_by_idx.setdefault(ev.idx, []).append(ev)

    choch_win = strat.get("choch_window_minutes", 120) * 60
    fill_win = strat.get("fill_window_minutes", 60) * 60
    max_losses = strat.get("max_losses_per_day", 2)
    be_r = strat.get("breakeven_r", 1.5)
    events: list[SEvent] = []
    armed = pending = trade = None
    losses_by_day: dict = {}

    def try_setup(i, arm):
        """Look for the 5m structure shift; returns ('setup', dict) | ('skip', dict) | None."""
        for k in range(arm["from_i"], i + 1):
            for ev in struct_by_idx.get(k, []):
                if ev.data["bias"] != arm["dir"] or not ev.data.get("ob"):
                    continue
                zone = _pick_entry_zone(bars, i, arm, ev.data["ob"], fvg_by_idx,
                                        strat.get("entry_model", "fvg_then_ob"))
                at = bars[i].t + ltf_sec
                plan = _plan_trade(bars[i], arm, zone, sym, atr[i],
                                   opposite_liquidity(arm["dir"], bars[i].c, at), strat)
                plan.update(i=i, t=bars[i].t, sweep=arm, structure=ev.data, zone=zone)
                return ("skipped" if plan.get("skip") else "setup"), plan
        return None

    news_windows = news_windows if sym.get("news_filter", True) else []

    for i, b in enumerate(bars):
        t = b.t
        nw = active_window(news_windows, t, t + ltf_sec) if news_windows else None

        # 0) high-impact news window: stand aside
        if nw:
            if pending:
                events.append(SEvent(t, "news_cancel", {**pending, "news": nw.title, "news_t": nw.event_t}))
                pending = None
            if armed:
                events.append(SEvent(t, "sweep_filtered", dict(armed, why=f"high-impact news ({nw.title})")))
                armed = None
            if trade and trade.get("news_warned") != nw.event_t:
                trade["news_warned"] = nw.event_t
                events.append(SEvent(t, "news_warning", {**trade, "news": nw.title, "news_t": nw.event_t}))

        # a) open trade: SL / TP / breakeven
        if trade and i > trade["fill_i"]:
            long_ = trade["side"] == "BUY"
            hit_sl = b.l <= trade["sl"] if long_ else b.h >= trade["sl"]
            hit_tp = b.h >= trade["tp"] if long_ else b.l <= trade["tp"]
            if hit_sl or hit_tp:
                if hit_sl:
                    kind = "be" if trade.get("be_done") else "sl"
                    exit_px = trade["sl"]
                else:
                    kind, exit_px = "tp", trade["tp"]
                events.append(SEvent(t, kind, {**trade, "both": hit_sl and hit_tp, "exit": exit_px}))
                if kind == "sl":
                    day = day_of(t)
                    losses_by_day[day] = losses_by_day.get(day, 0) + 1
                    if losses_by_day[day] == max_losses:
                        events.append(SEvent(t, "paused", {"losses": max_losses}))
                trade = None
            elif be_r and not trade.get("be_done"):
                trigger = trade["entry"] + be_r * trade["risk"] if long_ else trade["entry"] - be_r * trade["risk"]
                if (long_ and b.h >= trigger) or (not long_ and b.l <= trigger):
                    trade["be_done"] = True
                    trade["sl"] = trade["entry"]
                    events.append(SEvent(t, "breakeven", dict(trade)))

        # b) pending limit order
        if pending and i > pending["i"]:
            long_ = pending["side"] == "BUY"
            if t - pending["t"] >= fill_win:
                events.append(SEvent(t, "expired", dict(pending)))
                pending = None
            else:
                touched = b.l <= pending["entry"] if long_ else b.h >= pending["entry"]
                ran = b.h >= pending["tp"] if long_ else b.l <= pending["tp"]
                if touched:
                    trade = dict(pending, fill_i=i, fill_t=t)
                    events.append(SEvent(t, "filled", dict(trade)))
                    pending = None
                    if (long_ and b.l <= trade["sl"]) or (not long_ and b.h >= trade["sl"]):
                        events.append(SEvent(t, "sl", {**trade, "both": False, "exit": trade["sl"],
                                                       "same_candle": True}))
                        day = day_of(t)
                        losses_by_day[day] = losses_by_day.get(day, 0) + 1
                        if losses_by_day[day] == max_losses:
                            events.append(SEvent(t, "paused", {"losses": max_losses}))
                        trade = None
                elif ran:
                    events.append(SEvent(t, "missed", dict(pending)))
                    pending = None

        # c) armed sweep waiting for the 5m structure shift
        if armed and not pending and not trade:
            long_ = armed["dir"] == BULL
            if t - armed["armed_t"] > choch_win:
                events.append(SEvent(t, "sweep_expired", dict(armed)))
                armed = None
            elif (long_ and b.c < armed["extreme"]) or (not long_ and b.c > armed["extreme"]):
                events.append(SEvent(t, "sweep_failed", dict(armed)))
                armed = None
            else:
                armed["from_i"] = i
                r = try_setup(i, armed)
                if r:
                    kind, plan = r
                    events.append(SEvent(t, kind, dict(plan)))
                    if kind == "setup":
                        pending = plan
                    armed = None

        # d) a 15m sweep candle closes with this 5m candle
        sw = sweeps_by_end.get(t + ltf_sec)
        if sw and not pending and not trade:
            why = _filters(sw, htf_state(sw["t15"] + sweep_sec), strat, sym)
            if not why and nw:
                why = f"high-impact news ({nw.title})"
            if not why and losses_by_day.get(day_of(t), 0) >= max_losses:
                why = f"daily loss limit ({max_losses} stop-outs today)"
            if not why and atr[i]:
                recent = sum(trs[max(0, i - quiet_n + 1):i + 1]) / min(quiet_n, i + 1)
                ratio = strat.get("dead_market_ratio", 0.5)
                if recent < ratio * atr[i]:
                    why = f"market too quiet (last hour moved {recent / atr[i]:.0%} of normal)"
            if not why:
                lo_i = max(0, i - sweep_sec // ltf_sec + 1)
                seg = range(lo_i, i + 1)
                ext_i = (min(seg, key=lambda k: bars[k].l) if sw["dir"] == BULL
                         else max(seg, key=lambda k: bars[k].h))
                armed = dict(sw, armed_t=t + ltf_sec, from_i=ext_i + 1, ext_i=ext_i,
                             htf=htf_state(sw["t15"] + sweep_sec))
                events.append(SEvent(t, "sweep", dict(armed)))
                if ext_i + 1 <= i:
                    r = try_setup(i, armed)
                    if r:
                        kind, plan = r
                        events.append(SEvent(t, kind, dict(plan)))
                        if kind == "setup":
                            pending = plan
                        armed = None
            else:
                events.append(SEvent(t, "sweep_filtered", dict(sw, why=why)))

    end_t = bars[-1].t + ltf_sec
    live_levels = [lv for lv in levels if untaken(lv, end_t)]
    return StratResult(events, bars, b_htf, res_h.snapshots[-1] if res_h.snapshots else None,
                       live_levels, armed, pending, trade, atr[-1],
                       losses_by_day.get(day_of(bars[-1].t), 0) >= max_losses)


def _filters(sw, htf, strat, sym) -> str:
    if not _in_session(sw["t15"], sym.get("sessions_utc")):
        return "outside trading session"
    if htf is None:
        return "not enough 1H history"
    top, bottom, swing_bias, internal_bias = htf
    if strat.get("zone_filter", True) and top is not None and bottom is not None:
        eq = (top + bottom) / 2
        if sw["dir"] == BULL and sw["extreme"] > eq:
            return "sell-side sweep happened in 1H premium"
        if sw["dir"] == BEAR and sw["extreme"] < eq:
            return "buy-side sweep happened in 1H discount"
    tf = strat.get("htf_trend_filter", "none")
    if tf != "none":
        bias = swing_bias if tf == "swing" else internal_bias
        if bias != sw["dir"]:
            return f"against 1H {tf} trend"
    return ""


def _pick_entry_zone(bars, i, arm, ob, fvg_by_idx, model):
    """Newest untouched 5m FVG left by the move away from the sweep, else the
    order block of the break."""
    long_ = arm["dir"] == BULL
    ob_zone = {"kind": "order block", "top": ob.top, "bottom": ob.bottom}
    if model != "fvg_then_ob":
        return ob_zone
    for k in range(i, arm.get("ext_i", i), -1):
        for g in fvg_by_idx.get(k, []):
            if g.bias != arm["dir"]:
                continue
            edge = g.top if long_ else g.bottom
            if any((x.l <= edge) if long_ else (x.h >= edge) for x in bars[k + 1:i + 1]):
                continue
            return {"kind": "FVG", "top": max(g.top, g.bottom), "bottom": min(g.top, g.bottom), "ob": ob_zone}
    return ob_zone


def _plan_trade(bar: Bar, arm, zone, sym, atr, targets, strat) -> dict:
    """Entry, stop and target for one setup. Returns a dict; 'skip' holds the
    reason when the setup should not be traded."""
    long_ = arm["dir"] == BULL
    sgn = 1 if long_ else -1
    ob = zone.get("ob", zone)
    entry = zone["top"] if long_ else zone["bottom"]
    market = False
    if (long_ and bar.c <= entry) or (not long_ and bar.c >= entry):
        entry, market = bar.c, True
    base = {"side": "BUY" if long_ else "SELL", "entry": entry, "market": market}

    if sym.get("risk_mode", "setup") == "fixed":
        return _plan_fixed(base, arm, ob, sym, entry, long_)

    if not atr:
        return {**base, "skip": "not enough history"}
    buf = sym.get("sl_buffer_atr", 0.2) * atr
    min_sl = sym.get("min_sl_atr", 0.6) * atr
    max_sl = sym.get("max_sl_atr", 2.5) * atr
    if sym.get("max_sl_abs"):
        max_sl = min(max_sl, sym["max_sl_abs"])

    # --- stop: beyond the sweep wick, else beyond the order block ----------
    wick = arm["extreme"]
    ob_edge = ob["bottom"] if long_ else ob["top"]
    choices = [(min(wick, ob_edge) if long_ else max(wick, ob_edge), "beyond the sweep wick"),
               (ob_edge, "beyond the order block")]
    sl = risk = None
    for ref, why in choices:
        p = ref - sgn * buf
        d = (entry - p) * sgn
        if d <= 0:
            continue
        if d < min_sl:
            d, p, why = min_sl, entry - sgn * min_sl, f"{why}, widened to the minimum"
        if d <= max_sl:
            sl, risk, sl_why = p, d, why
            break
    if sl is None:
        return {**base, "skip": "stop too wide"}

    # --- target: next liquidity on the other side ----------------------------
    min_rr = strat.get("min_rr", 2.0)
    max_rr = strat.get("max_rr", 5.0)
    front = sym.get("tp_front_run_atr", 0.1) * atr
    tp, tp_why, target_level = None, None, None
    for lv in targets:
        p = lv.price - sgn * front
        rr = (p - entry) * sgn / risk
        if rr <= 0:
            continue
        if rr < min_rr:
            # nearest liquidity is too close: the range is too tight to pay
            return {**base, "sl": sl, "risk": risk,
                    "skip": f"range too tight ({rr:.1f}R to {lv.label})",
                    "target_level": lv}
        if rr > max_rr:
            tp, tp_why = entry + sgn * max_rr * risk, f"capped at {max_rr:g}R, {lv.label} is further"
        else:
            tp, tp_why = p, f"in front of {lv.label}"
        target_level = lv
        break
    if tp is None:
        rr = strat.get("fallback_rr", 3.0)
        tp, tp_why = entry + sgn * rr * risk, f"{rr:g}R (no liquidity marked beyond)"
    reward = (tp - entry) * sgn
    return {**base, "sl": sl, "tp": tp, "risk": risk, "reward": reward, "rr": reward / risk,
            "sl_why": sl_why, "tp_why": tp_why, "target_level": target_level,
            "next_liq": target_level}


def _plan_fixed(base, arm, ob, sym, entry, long_):
    """Old fixed-distance mode (tp / max_sl in price units)."""
    buf = sym.get("sl_buffer", 0.0)
    max_sl = sym.get("max_sl")
    ref = min(arm["extreme"], ob["bottom"]) - buf if long_ else max(arm["extreme"], ob["top"]) + buf
    d = (entry - ref) if long_ else (ref - entry)
    why = "beyond the sweep wick"
    if max_sl is not None and d > max_sl:
        d, why = max_sl, f"capped at {max_sl:g}"
    sl = entry - d if long_ else entry + d
    reward = sym.get("tp", 4 * d)
    tp = entry + reward if long_ else entry - reward
    return {**base, "sl": sl, "tp": tp, "risk": d, "reward": reward, "rr": reward / d,
            "sl_why": why, "tp_why": "fixed", "target_level": None, "next_liq": None}
