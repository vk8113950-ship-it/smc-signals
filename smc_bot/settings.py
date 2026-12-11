"""
All settings for the SMC Telegram bot. Edit this file, commit, done.
Prices are in the instrument's own price units (USD per oz for gold,
USD per coin for BTC).

Timeframes (top-down):
  1H  -> liquidity pools + premium/discount bias
  15m -> liquidity sweep
  5m  -> CHoCH / BOS confirmation, entry, SL, TP, and trade tracking
"""

# Entry timeframe = the candles downloaded. 15m and 1H are built from these.
ENTRY_TF = "5min"
HISTORY_BARS = 5000            # ~17 days of 5m candles (Twelve Data max per call)

# --------------------------------------------------------------------------- #
# Instruments
#   risk_mode     : "setup" -> SL/TP from the setup (below), "fixed" -> tp / max_sl
#   ATR here = the normal size of a 5m candle (5m ATR 200), so the stop adapts
#   when gold or BTC gets more or less volatile.
#   sl_buffer_atr : room beyond the sweep wick, in ATR
#   min_sl_atr    : stop never tighter than this (avoids being stopped by noise)
#   max_sl_atr    : setups needing a wider stop are skipped
#   max_sl_abs    : optional hard cap in price units (e.g. 5.0 for $5 on gold)
#   tp_front_run_atr : TP is placed this far in front of the target liquidity
#   sessions_utc  : only take sweeps inside these UTC hours, None = 24h
# --------------------------------------------------------------------------- #
SYMBOLS = {
    "XAUUSD": {
        "data_symbol": "XAU/USD",
        "decimals": 2,
        "risk_mode": "setup",
        "sl_buffer_atr": 0.2,
        "min_sl_atr": 0.6,
        "max_sl_atr": 2.5,
        "max_sl_abs": None,
        "tp_front_run_atr": 0.1,
        # London + New York: 07:00-17:00 UTC = 12:30 pm - 10:30 pm IST
        "sessions_utc": [(7, 17)],
        "news_filter": True,
        # used only when risk_mode = "fixed" ($8 target / $2 stop)
        "tp": 8.0, "max_sl": 2.0, "sl_buffer": 0.20,
    },
    "BTCUSD": {
        "data_symbol": "BTC/USD",
        "decimals": 1,
        "risk_mode": "setup",
        "sl_buffer_atr": 0.2,
        "min_sl_atr": 0.6,
        "max_sl_atr": 2.5,
        "max_sl_abs": None,
        "tp_front_run_atr": 0.1,
        "sessions_utc": None,
        "news_filter": True,
        "tp": 400.0, "max_sl": 100.0, "sl_buffer": 10.0,
    },
}

# --------------------------------------------------------------------------- #
# Multi-timeframe model
# --------------------------------------------------------------------------- #
STRATEGY = {
    "liquidity_tf_minutes": 60,      # 1H liquidity + bias
    "sweep_tf_minutes": 15,          # 15m sweep candle
    # liquidity pools to watch
    "liquidity": ["1h_pivots", "equal_hl", "pdh_pdl", "asian"],
    "level_max_age_hours": 72,       # ignore liquidity older than 3 days
    "zone_filter": True,             # buy only after a sweep in 1H discount, sell only in premium
    "htf_trend_filter": "none",      # "none" | "swing" | "internal" (1H trend must agree)
    "choch_window_minutes": 120,     # 5m CHoCH/BOS must come within 2h of the sweep
    "require_choch": False,          # True = only CHoCH counts, False = CHoCH or BOS
    "structure_scopes": ["internal", "swing"],
    "entry_model": "fvg_then_ob",    # limit at the 5m FVG left by the move, else the 5m order block ("ob" = order block only)
    "fill_window_minutes": 60,       # limit order cancelled if not filled within 1h

    # ---- targets (risk_mode = "setup") ----
    "min_rr": 2.0,                   # next liquidity must be at least 2R away, else skip (range too tight)
    "max_rr": 5.0,                   # TP capped at 5R when the liquidity is very far
    "fallback_rr": 3.0,              # TP when no liquidity is marked on the other side
    "breakeven_r": 1.5,              # move SL to entry once price is 1.5R in profit (0 = off)

    # ---- sideways-market filters ----
    "max_losses_per_day": 2,         # after 2 stop-outs in a day, no new setups until tomorrow
    "day_timezone": "Asia/Kolkata",  # the "day" for the loss limit
    "dead_market_ratio": 0.5,        # skip sweeps when the last hour moved < 50% of normal
    "dead_market_lookback_minutes": 60,
    "atr_length": 200,               # "normal" 5m candle size
}

# --------------------------------------------------------------------------- #
# News filter — high-impact events from the free ForexFactory weekly calendar
# --------------------------------------------------------------------------- #
NEWS = {
    "enabled": True,
    "use_calendar_feed": True,
    "countries": ["USD"],            # gold and BTC both react to US data
    "impact": ["High"],
    "before_minutes": 30,            # stand aside 30 min before ...
    "after_minutes": 60,             # ... until 60 min after a normal high-impact release
    # Fed days and the biggest releases get a longer window
    "major_keywords": ["FOMC", "Federal Funds Rate", "Fed Chair", "Non-Farm", "CPI"],
    "major_before_minutes": 60,
    "major_after_minutes": 120,
    "heads_up_minutes": 60,          # Telegram reminder this long before each event
    "cache_hours": 6,
    # Add events by hand if the feed is down: ("YYYY-MM-DDTHH:MM:SS+05:30", "title")
    "extra_events": [],
}

# --------------------------------------------------------------------------- #
# LuxAlgo SMC settings (defaults match the TradingView indicator)
# --------------------------------------------------------------------------- #
ENGINE = {
    "swing_length": 50,
    "internal_length": 5,
    "equal_hl_length": 3,
    "equal_hl_threshold": 0.1,
    "atr_length": 200,
    "ob_filter": "atr",
    "ob_mitigation": "highlow",
    "fvg_auto_threshold": True,
}

# --------------------------------------------------------------------------- #
# Telegram messages
# --------------------------------------------------------------------------- #
ALERTS = {
    "sweep": True,             # "liquidity swept, watching 5m" heads-up
    "setup": True,             # BUY/SELL limit with entry, SL, TP
    "filled": True,
    "exit": True,              # TP / SL hit
    "cancelled": True,         # limit not filled / price ran away
    "breakeven": True,         # "move SL to entry"
    "skipped": True,           # setup found but skipped (range too tight / stop too wide)
    "paused": True,            # daily loss limit reached
    "news_heads_up": True,     # "FOMC in 60 min — bot stands aside 11:30 pm – 2:30 am"
    "news_cancel": True,       # pending limit cancelled because news is close
    "news_warning": True,      # open trade + news coming
    "sweep_no_entry": False,   # sweep that never got a 5m CHoCH
    "sweep_filtered": False,   # sweep ignored by session / zone filter
}

TIMEZONE = "Asia/Kolkata"

# Don't send events older than this (e.g. after the bot was off for a while)
MAX_CATCHUP_MINUTES = 30
