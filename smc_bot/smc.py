"""
Smart Money Concepts engine — a Python port of the rules used by the
"Smart Money Concepts [LuxAlgo]" TradingView indicator (default settings):

  * Swing structure   (pivot length 50)  -> swing BOS / CHoCH
  * Internal structure (pivot length 5)  -> internal BOS / CHoCH
  * Order blocks      (stored on every structure break, filtered with ATR(200),
                       removed when price trades through them — High/Low mitigation)
  * Fair value gaps   (3-candle gap with LuxAlgo's auto threshold)
  * Equal highs / lows (pivot length 3, threshold 0.1 x ATR(200))
  * Premium / discount zones from the trailing swing extremes

This module only marks the market (one timeframe at a time). The
multi-timeframe entry model (1H liquidity -> 15m sweep -> 5m CHoCH) lives in
strategy.py. Everything is computed on CLOSED candles only, so nothing repaints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

BULL = 1
BEAR = -1


# --------------------------------------------------------------------------- #
# Data containers
# --------------------------------------------------------------------------- #
@dataclass
class Bar:
    t: int          # candle open time, unix seconds (UTC)
    o: float
    h: float
    l: float
    c: float


@dataclass
class Pivot:
    level: Optional[float] = None
    last: Optional[float] = None
    crossed: bool = False
    idx: Optional[int] = None


@dataclass
class Trend:
    bias: int = 0


@dataclass
class OrderBlock:
    top: float
    bottom: float
    idx: int            # bar index of the order-block candle
    bias: int
    scope: str          # "internal" or "swing"
    made_idx: int       # bar index of the structure break that created it
    used: bool = False  # already produced a trade signal

    @property
    def mid(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass
class FairValueGap:
    top: float
    bottom: float
    bias: int
    idx: int


@dataclass
class Event:
    idx: int            # bar index the event happened on (closed candle)
    kind: str           # structure | ob_new | ob_mitigated | fvg_new | eqh | eql | signal
    data: dict = field(default_factory=dict)


@dataclass
class Result:
    events: list
    swing_trend: int
    internal_trend: int
    top: Optional[float]
    bottom: Optional[float]
    internal_obs: list
    swing_obs: list
    fvgs: list
    atr: Optional[float]
    # per-candle state after each bar: (top, bottom, swing_bias, internal_bias)
    snapshots: list = field(default_factory=list)

    @property
    def equilibrium(self) -> Optional[float]:
        if self.top is None or self.bottom is None:
            return None
        return (self.top + self.bottom) / 2


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _Leg:
    """LuxAlgo leg(): 0 = bearish leg (after a new high), 1 = bullish leg."""

    def __init__(self, size: int):
        self.size = size
        self.leg = 0

    def update(self, H, L, i) -> int:
        s = self.size
        prev = self.leg
        if i >= s:
            new_high = H[i - s] > max(H[i - s + 1:i + 1])
            new_low = L[i - s] < min(L[i - s + 1:i + 1])
            if new_high:
                self.leg = 0
            elif new_low:
                self.leg = 1
        return self.leg - prev   # +1 -> pivot low confirmed, -1 -> pivot high


def _cross_over(c_prev, c_now, lvl_prev, lvl_now) -> bool:
    if None in (c_prev, lvl_prev, lvl_now):
        return False
    return c_now > lvl_now and c_prev <= lvl_prev


def _cross_under(c_prev, c_now, lvl_prev, lvl_now) -> bool:
    if None in (c_prev, lvl_prev, lvl_now):
        return False
    return c_now < lvl_now and c_prev >= lvl_prev


# --------------------------------------------------------------------------- #
# Main analysis
# --------------------------------------------------------------------------- #
def analyze(bars: list[Bar], cfg: dict, risk: dict) -> Result:
    """
    Run the SMC rules over a list of closed candles (oldest first).

    cfg  : ENGINE settings (lengths, filters, entry rule switches)
    risk : per-symbol risk settings (tp, max_sl, sl_buffer, ...)
    """
    n = len(bars)
    O = [b.o for b in bars]
    H = [b.h for b in bars]
    L = [b.l for b in bars]
    C = [b.c for b in bars]

    swing_len = cfg.get("swing_length", 50)
    internal_len = cfg.get("internal_length", 5)
    eq_len = cfg.get("equal_hl_length", 3)
    eq_thr = cfg.get("equal_hl_threshold", 0.1)
    atr_len = cfg.get("atr_length", 200)
    ob_filter = cfg.get("ob_filter", "atr")              # "atr" | "range"
    ob_mitigation = cfg.get("ob_mitigation", "highlow")  # "highlow" | "close"
    fvg_auto = cfg.get("fvg_auto_threshold", True)
    max_obs = 100

    swing_leg, internal_leg, eq_leg = _Leg(swing_len), _Leg(internal_len), _Leg(eq_len)
    swing_high, swing_low = Pivot(), Pivot()
    internal_high, internal_low = Pivot(), Pivot()
    eq_high, eq_low = Pivot(), Pivot()
    swing_trend, internal_trend = Trend(), Trend()
    trail_top: Optional[float] = None
    trail_bottom: Optional[float] = None

    internal_obs: list[OrderBlock] = []
    swing_obs: list[OrderBlock] = []
    fvgs: list[FairValueGap] = []
    events: list[Event] = []
    snapshots: list = []

    parsed_h: list[float] = []
    parsed_l: list[float] = []

    atr = None
    tr_sum_seed = 0.0
    tr_cum = 0.0
    fvg_cum = 0.0

    # previous-bar values used for crossover detection (one per call site)
    prev_lvl = {"ih": None, "il": None, "sh": None, "sl": None}

    for i in range(n):
        h, l, c, o = H[i], L[i], C[i], O[i]

        # ---- ATR(200) as Pine's ta.atr (RMA of true range) -----------------
        tr = h - l if i == 0 else max(h - l, abs(h - C[i - 1]), abs(l - C[i - 1]))
        tr_cum += tr
        if i < atr_len:
            tr_sum_seed += tr
            if i == atr_len - 1:
                atr = tr_sum_seed / atr_len
        else:
            atr = (atr * (atr_len - 1) + tr) / atr_len

        # ---- parsed highs/lows (ignore high-volatility candles for OBs) ----
        if ob_filter == "atr":
            vol = atr
        else:
            vol = tr_cum / i if i > 0 else None
        high_vol = vol is not None and (h - l) >= 2 * vol
        parsed_h.append(l if high_vol else h)
        parsed_l.append(h if high_vol else l)

        # ---- pivots: swing, internal, equal highs/lows ---------------------
        for leg, ph, pl, scope in (
            (swing_leg, swing_high, swing_low, "swing"),
            (internal_leg, internal_high, internal_low, "internal"),
            (eq_leg, eq_high, eq_low, "equal"),
        ):
            change = leg.update(H, L, i)
            if change == 0:
                continue
            s = leg.size
            if change == 1:  # pivot low confirmed at bar i - s
                new_level = L[i - s]
                if scope == "equal" and pl.level is not None and atr is not None \
                        and abs(pl.level - new_level) < eq_thr * atr:
                    events.append(Event(i, "eql", {"level1": pl.level, "level2": new_level,
                                                   "idx1": pl.idx, "idx2": i - s}))
                pl.last, pl.level, pl.crossed, pl.idx = pl.level, new_level, False, i - s
                if scope != "equal":
                    events.append(Event(i, "pivot", {"scope": scope, "side": "low",
                                                     "level": new_level, "pivot_idx": i - s}))
                if scope == "swing":
                    trail_bottom = new_level
            else:            # pivot high confirmed at bar i - s
                new_level = H[i - s]
                if scope == "equal" and ph.level is not None and atr is not None \
                        and abs(ph.level - new_level) < eq_thr * atr:
                    events.append(Event(i, "eqh", {"level1": ph.level, "level2": new_level,
                                                   "idx1": ph.idx, "idx2": i - s}))
                ph.last, ph.level, ph.crossed, ph.idx = ph.level, new_level, False, i - s
                if scope != "equal":
                    events.append(Event(i, "pivot", {"scope": scope, "side": "high",
                                                     "level": new_level, "pivot_idx": i - s}))
                if scope == "swing":
                    trail_top = new_level

        # ---- structure breaks (internal first, then swing — as LuxAlgo) ----
        c_prev = C[i - 1] if i > 0 else None
        for scope in ("internal", "swing"):
            if scope == "internal":
                ph, pl, trend, kh, kl = internal_high, internal_low, internal_trend, "ih", "il"
                extra_bull = internal_high.level != swing_high.level
                extra_bear = internal_low.level != swing_low.level
            else:
                ph, pl, trend, kh, kl = swing_high, swing_low, swing_trend, "sh", "sl"
                extra_bull = extra_bear = True

            # bullish break of the last pivot high
            if _cross_over(c_prev, c, prev_lvl[kh], ph.level) and not ph.crossed and extra_bull:
                tag = "CHoCH" if trend.bias == BEAR else "BOS"
                ph.crossed = True
                trend.bias = BULL
                ob = _make_ob(ph, i, BULL, scope, parsed_h, parsed_l, pl)
                events.append(Event(i, "structure", {"scope": scope, "tag": tag, "bias": BULL,
                                                     "level": ph.level, "pivot_idx": ph.idx, "ob": ob}))
                if ob:
                    _push(internal_obs if scope == "internal" else swing_obs, ob, max_obs)
                    events.append(Event(i, "ob_new", {"ob": ob}))

            # bearish break of the last pivot low
            if _cross_under(c_prev, c, prev_lvl[kl], pl.level) and not pl.crossed and extra_bear:
                tag = "CHoCH" if trend.bias == BULL else "BOS"
                pl.crossed = True
                trend.bias = BEAR
                ob = _make_ob(pl, i, BEAR, scope, parsed_h, parsed_l, ph)
                events.append(Event(i, "structure", {"scope": scope, "tag": tag, "bias": BEAR,
                                                     "level": pl.level, "pivot_idx": pl.idx, "ob": ob}))
                if ob:
                    _push(internal_obs if scope == "internal" else swing_obs, ob, max_obs)
                    events.append(Event(i, "ob_new", {"ob": ob}))

            prev_lvl[kh], prev_lvl[kl] = ph.level, pl.level

        # ---- order block mitigation (price trades through the block) -------
        bear_src = c if ob_mitigation == "close" else h
        bull_src = c if ob_mitigation == "close" else l
        for obs in (internal_obs, swing_obs):
            keep = []
            for ob in obs:
                if (ob.bias == BEAR and bear_src > ob.top) or (ob.bias == BULL and bull_src < ob.bottom):
                    events.append(Event(i, "ob_mitigated", {"ob": ob}))
                else:
                    keep.append(ob)
            obs[:] = keep

        # ---- fair value gaps ------------------------------------------------
        fvgs[:] = [g for g in fvgs
                   if not ((g.bias == BULL and l < g.bottom) or (g.bias == BEAR and h > g.top))]
        if i >= 2:
            last_c, last_o = C[i - 1], O[i - 1]
            delta = (last_c - last_o) / (last_o * 100) if last_o else 0.0
            fvg_cum += abs(delta)
            thr = (fvg_cum / i * 2) if fvg_auto else 0.0
            if l > H[i - 2] and last_c > H[i - 2] and delta > thr:
                g = FairValueGap(top=l, bottom=H[i - 2], bias=BULL, idx=i - 1)
                fvgs.insert(0, g)
                events.append(Event(i, "fvg_new", {"fvg": g}))
            if h < L[i - 2] and last_c < L[i - 2] and -delta > thr:
                g = FairValueGap(top=L[i - 2], bottom=h, bias=BEAR, idx=i - 1)
                fvgs.insert(0, g)
                events.append(Event(i, "fvg_new", {"fvg": g}))

        # ---- trailing swing extremes (premium / discount) ------------------
        trail_top = h if trail_top is None else max(trail_top, h)
        trail_bottom = l if trail_bottom is None else min(trail_bottom, l)

        snapshots.append((trail_top, trail_bottom, swing_trend.bias, internal_trend.bias))

        # ---- optional single-timeframe order-block tap signals --------------
        if cfg.get("ob_tap_signals", False):
            sig = _check_entry(i, bars[i], cfg, risk, swing_trend.bias, internal_trend.bias,
                               internal_obs, swing_obs, trail_top, trail_bottom)
            if sig:
                events.append(sig)

    return Result(events, swing_trend.bias, internal_trend.bias, trail_top, trail_bottom,
                  list(internal_obs), list(swing_obs), list(fvgs), atr, snapshots)


def _push(lst, ob, max_len):
    if len(lst) >= max_len:
        lst.pop()
    lst.insert(0, ob)


def _make_ob(pivot: Pivot, i: int, bias: int, scope: str, parsed_h, parsed_l, _other) -> Optional[OrderBlock]:
    """LuxAlgo storeOrderBlock(): bullish OB = candle with the lowest parsed low
    between the broken pivot and the break candle; bearish = highest parsed high."""
    start = pivot.idx
    if start is None or start >= i:
        return None
    if bias == BULL:
        seg = parsed_l[start:i]
        j = start + seg.index(min(seg))
    else:
        seg = parsed_h[start:i]
        j = start + seg.index(max(seg))
    top, bottom = parsed_h[j], parsed_l[j]
    if top < bottom:            # high-volatility candle -> values are swapped
        top, bottom = bottom, top
    return OrderBlock(top=top, bottom=bottom, idx=j, bias=bias, scope=scope, made_idx=i)


def _check_entry(i, bar: Bar, cfg, risk, swing_bias, internal_bias,
                 internal_obs, swing_obs, top, bottom) -> Optional[Event]:
    trend_src = cfg.get("trend_filter", "swing")      # swing | internal | both | none
    use_zone = cfg.get("premium_discount_filter", True)
    need_rejection = cfg.get("require_rejection_candle", True)
    scopes = cfg.get("entry_order_blocks", ["internal", "swing"])

    eq = (top + bottom) / 2 if (top is not None and bottom is not None) else None
    if use_zone and eq is None:
        return None

    def trend_ok(direction):
        if trend_src == "none":
            return True
        if trend_src == "swing":
            return swing_bias == direction
        if trend_src == "internal":
            return internal_bias == direction
        return swing_bias == direction and internal_bias == direction

    candidates = []
    if "internal" in scopes:
        candidates += internal_obs
    if "swing" in scopes:
        candidates += swing_obs
    candidates.sort(key=lambda ob: ob.made_idx, reverse=True)   # newest first

    for ob in candidates:
        if ob.used or ob.made_idx >= i:
            continue
        if ob.bias == BULL and trend_ok(BULL):
            tapped = bar.l <= ob.top and bar.c > ob.bottom
            in_zone = (not use_zone) or ob.mid <= eq
            rejected = (not need_rejection) or (bar.c > bar.o)
            if tapped and in_zone and rejected:
                levels = _levels(BULL, bar.c, ob, risk)
                if levels:
                    ob.used = True
                    return Event(i, "signal", {"side": "LONG", "ob": ob, **levels, "eq": eq})
        elif ob.bias == BEAR and trend_ok(BEAR):
            tapped = bar.h >= ob.bottom and bar.c < ob.top
            in_zone = (not use_zone) or ob.mid >= eq
            rejected = (not need_rejection) or (bar.c < bar.o)
            if tapped and in_zone and rejected:
                levels = _levels(BEAR, bar.c, ob, risk)
                if levels:
                    ob.used = True
                    return Event(i, "signal", {"side": "SHORT", "ob": ob, **levels, "eq": eq})
    return None


def _levels(direction, entry, ob: OrderBlock, risk) -> Optional[dict]:
    buf = risk.get("sl_buffer", 0.0)
    max_sl = risk.get("max_sl")
    too_wide = risk.get("sl_too_wide", "cap")         # cap | skip
    tp_mode = risk.get("tp_mode", "fixed")            # fixed | rr
    if direction == BULL:
        sl = ob.bottom - buf
        dist = entry - sl
    else:
        sl = ob.top + buf
        dist = sl - entry
    if dist <= 0:
        return None
    capped = False
    if max_sl is not None and dist > max_sl:
        if too_wide == "skip":
            return None
        dist, capped = max_sl, True
        sl = entry - dist if direction == BULL else entry + dist
    reward = risk.get("tp", 2 * dist) if tp_mode == "fixed" else dist * risk.get("rr", 3.0)
    tp = entry + reward if direction == BULL else entry - reward
    return {"entry": entry, "sl": sl, "tp": tp, "risk": dist, "reward": reward, "sl_capped": capped}
