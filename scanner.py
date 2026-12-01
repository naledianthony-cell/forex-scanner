"""Forex setup scanner: liquidity sweeps and resistance breaks."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

PAIRS = {"Gold": "GC=F", "EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X"}
TIMEFRAMES = {"5m": ("5m", "5d", 5), "1h": ("1h", "1mo", 60)}

SWING = 3
LOOKBACK = 60
ALERT_WINDOW_MIN = 5
SWEEP_HIGHS = True
SWEEP_LOWS = True
BREAK_RESISTANCE = True
LOCAL_TZ_OFFSET_HOURS = 2
HISTORY_PER_PAIR = 3  # --history shows this many recent signals for each pair and timeframe

TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


def fetch(symbol, interval, rng):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    r = requests.get(
        url,
        params={"interval": interval, "range": rng},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20,
    )
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame(
        {
            "time": pd.to_datetime(res["timestamp"], unit="s", utc=True),
            "open": q["open"],
            "high": q["high"],
            "low": q["low"],
            "close": q["close"],
        }
    )
    return df.dropna().reset_index(drop=True)


def find_pivots(df, n):
    hi, lo = df["high"].values, df["low"].values
    ph, pl = [], []
    for p in range(n, len(df) - n):
        if hi[p] == hi[p - n : p + n + 1].max():
            ph.append(p)
        if lo[p] == lo[p - n : p + n + 1].min():
            pl.append(p)
    return ph, pl


def signals_at(df, i, ph, pl):
    hi, lo, cl = df["high"].values, df["low"].values, df["close"].values
    found = []
    start, end = i - LOOKBACK, i - 1 - SWING
    highs = sorted([p for p in ph if start <= p <= end], reverse=True)
    lows = sorted([p for p in pl if start <= p <= end], reverse=True)

    if SWEEP_HIGHS:
        for p in highs:
            lvl = hi[p]
            if hi[p + 1 : i].max() < lvl and hi[i] > lvl and cl[i] <= lvl:
                found.append(("Liquidity sweep of swing HIGH (wick above, closed back below)", lvl))
                break
    if SWEEP_LOWS:
        for p in lows:
            lvl = lo[p]
            if lo[p + 1 : i].min() > lvl and lo[i] < lvl and cl[i] >= lvl:
                found.append(("Liquidity sweep of swing LOW (wick below, closed back above)", lvl))
                break
    if BREAK_RESISTANCE:
        for p in highs:
            lvl = hi[p]
            if cl[p + 1 : i].max() <= lvl and cl[i] > lvl:
                found.append(("Break of RESISTANCE (closed above swing high)", lvl))
                break
    return found


def local_time(t):
    return (t + timedelta(hours=LOCAL_TZ_OFFSET_HOURS)).strftime("%a %d %b %H:%M")


def send(text):
    text = text[:4000]
    if not TOKEN or not CHAT_ID:
        print("(Telegram not set up, printing instead)\n" + text)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text},
        timeout=20,
    )
    print("Telegram:", r.status_code, r.text[:200])


def main():
    print("Scanner started. Arguments:", sys.argv[1:])
    if "--test" in sys.argv:
        send("Test message: your forex scanner can reach you.")
        return
    history = "--history" in sys.argv
    now = datetime.now(timezone.utc)
    lines = []
    per_pair = {}

    for name, symbol in PAIRS.items():
        dec = 2 if name == "Gold" else 5
        for tf, (interval, rng, mins) in TIMEFRAMES.items():
            try:
                df = fetch(symbol, interval, rng)
            except Exception as e:
                print(f"Could not get {name} {tf}: {e}")
                continue
            df = df[df["time"] + pd.Timedelta(minutes=mins) <= now].reset_index(drop=True)
            if len(df) < LOOKBACK + SWING + 5:
                print(f"Not enough data for {name} {tf}")
                continue
            print(f"Checked {name} {tf}: {len(df)} candles")
            ph, pl = find_pivots(df, SWING)
            if history:
                candles = range(max(LOOKBACK, len(df) - 150), len(df))
            else:
                candles = [len(df) - 1]
            for i in candles:
                closed_at = df["time"].iloc[i] + pd.Timedelta(minutes=mins)
                if not history and now - closed_at > pd.Timedelta(minutes=ALERT_WINDOW_MIN):
                    continue
                for text, lvl in signals_at(df, i, ph, pl):
                    entry = (
                        f"{name} {tf} | {local_time(closed_at)}\n{text}\n"
                        f"Level {lvl:.{dec}f} | Close {df['close'].iloc[i]:.{dec}f}"
                    )
                    lines.append(entry)
                    per_pair.setdefault((name, tf), []).append(entry)

    if history:
        picked = []
        for key, items in per_pair.items():
            picked.extend(items[-HISTORY_PER_PAIR:])
        if picked:
            send("Recent signals:\n\n" + "\n\n".join(picked))
        else:
            send("No signals in recent data.")
    elif lines:
        send("Setup alert\n\n" + "\n\n".join(lines))
    else:
        print("No new setups.")


if __name__ == "__main__":
    main()
