"""Forex setup scanner: liquidity sweeps and resistance breaks.

Usage:
  python scanner.py            scan now and send alerts to Telegram
  python scanner.py --test     send a test message to Telegram
  python scanner.py --history  list recent signals (also sent to Telegram), so you can
                               compare them with your own charts
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

# ---------------- SETTINGS (change these if you want) ----------------
# Name shown in alerts -> Yahoo Finance symbol.
# Gold uses GC=F (gold futures); its price is a little different from spot XAU/USD.
PAIRS = {"Gold": "GC=F", "EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X"}

# Timeframe -> (Yahoo interval, how much history to download, minutes per candle)
TIMEFRAMES = {"5m": ("5m", "5d", 5), "1h": ("1h", "1mo", 60)}

SWING = 3            # a swing high/low is the highest/lowest candle among 3 candles on each side
LOOKBACK = 60        # only look at swing levels from the last 60 candles
ALERT_WINDOW_MIN = 5  # only alert for a candle that closed in the last 5 minutes
SWEEP_HIGHS = True   # wick above a swing high, then close back below it
SWEEP_LOWS = True    # wick below a swing low, then close back above it
BREAK_RESISTANCE = True  # first candle that closes above a swing high
LOCAL_TZ_OFFSET_HOURS = 2  # South Africa time shown in alerts
# ---------------------------------------------------------------------

TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


def fetch(symbol, interval, rng):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
