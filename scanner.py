"""Forex setup scanner: liquidity sweeps and resistance breaks."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

PAIRS = {
    "Gold": "GC=F",
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "Bitcoin": "BTC-USD",
    "AUD/USD": "AUDUSD=X",
    "NZD/USD": "NZDUSD=X",
    "USD/JPY": "USDJPY=X",
    "USD/CAD": "USDCAD=X",
    "USD/CHF": "USDCHF=X",
}
TIMEFRAMES = {
    "5m": ("5m", "5d", 5),
    "15m": ("15m", "5d", 15),
    "30m": ("30m", "5d", 30),
    "1h": ("1h", "1mo", 60),
    "4h": ("1h", "3mo", 240),    # Yahoo has no 4h data, so 1h candles are combined into 4h
    "1d": ("1d", "1y", 1440),
}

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

# ---- Position sizing settings (edit these) ----
ACCOUNT_BALANCE = 6000   # your account balance in USD
RISK_PCT = 1.0           # % of balance you risk per trade
# Units per 1 lot. Bitcoin: 1 lot = 1 BTC on most brokers, check yours.
UNITS_PER_LOT = {
    "Gold": 100, "EUR/USD": 100_000, "GBP/USD": 100_000, "Bitcoin": 1,
    "AUD/USD": 100_000, "NZD/USD": 100_000,
    "USD/JPY": 100_000, "USD/CAD": 100_000, "USD/CHF": 100_000,
}
# Pairs where USD is the first currency: profit is in the other currency, so convert back to USD
USD_BASE = {"USD/JPY", "USD/CAD", "USD/CHF"}
DECIMALS = {"Gold": 2, "Bitcoin": 2, "USD/JPY": 3}  # everything else uses 5
# Stop placed this far beyond the wick / target placed this far before resistance
STOP_BUFFER = {
    "Gold": 0.30, "EUR/USD": 0.0002, "GBP/USD": 0.0002, "Bitcoin": 20.0,
    "AUD/USD": 0.0002, "NZD/USD": 0.0002,
    "USD/JPY": 0.02, "USD/CAD": 0.0002, "USD/CHF": 0.0002,
}
TP_BUFFER = dict(STOP_BUFFER)


def sizing_text(name, side, entry, wick, target, dec):
    """Stop beyond the wick, lot size for RISK_PCT, and risk/reward."""
    sb = STOP_BUFFER[name]
    units = UNITS_PER_LOT[name] / (entry if name in USD_BASE else 1)
    if side == "buy":
        stop = wick - sb
        stop_dist = entry - stop
        tp = target - TP_BUFFER[name] if target is not None else None
        reward_dist = tp - entry if tp is not None else None
    else:
        stop = wick + sb
        stop_dist = stop - entry
        tp = target + TP_BUFFER[name] if target is not None else None
        reward_dist = entry - tp if tp is not None else None
    if stop_dist <= 0:
        return ""
    risk_usd = ACCOUNT_BALANCE * RISK_PCT / 100
    lots = max(0.01, int(risk_usd / (stop_dist * units) * 100) / 100)
    real_risk = lots * stop_dist * units
    out = (
        f"\n{side.upper()} idea | Size {lots} lots ({RISK_PCT}% risk)\n"
        f"SL {stop:.{dec}f}"
    )
    if reward_dist is not None and reward_dist > 0:
        out += (
            f" | TP {tp:.{dec}f}\n"
            f"Risk ${real_risk:.0f} | Reward ${lots * reward_dist * units:.0f} "
            f"| RR {reward_dist / stop_dist:.2f}"
        )
        if reward_dist < stop_dist:
            out += "\nWarning: reward is smaller than risk, consider skipping"
    else:
        out += f"\nRisk ${real_risk:.0f} | No target found"
    return out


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


def to_4h(df):
    """Combine 1h candles into 4h candles (00:00, 04:00, 08:00... UTC)."""
    out = (
        df.set_index("time")
        .resample("4h")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        .dropna()
        .reset_index()
    )
    return out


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
    high_levels = [hi[p] for p in highs]
    low_levels = [lo[p] for p in lows]
    above = [v for v in high_levels if v > cl[i]]
    below = [v for v in low_levels if v < cl[i]]
    up_target = min(above) if above else None
    down_target = max(below) if below else None

    if SWEEP_HIGHS:
        for p in highs:
            lvl = hi[p]
            if hi[p + 1 : i].max() < lvl and hi[i] > lvl and cl[i] <= lvl:
                found.append(("Liquidity sweep of swing HIGH (wick above, closed back below)", lvl, "sell", hi[i], down_target))
                break
    if SWEEP_LOWS:
        for p in lows:
            lvl = lo[p]
            if lo[p + 1 : i].min() > lvl and lo[i] < lvl and cl[i] >= lvl:
                found.append(("Liquidity sweep of swing LOW (wick below, closed back above)", lvl, "buy", lo[i], up_target))
                break
    if BREAK_RESISTANCE:
        for p in highs:
            lvl = hi[p]
            if cl[p + 1 : i].max() <= lvl and cl[i] > lvl:
                found.append(("Break of RESISTANCE (closed above swing high)", lvl, "buy", lvl, None))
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
        dec = DECIMALS.get(name, 5)
        for tf, (interval, rng, mins) in TIMEFRAMES.items():
            try:
                df = fetch(symbol, interval, rng)
            except Exception as e:
                print(f"Could not get {name} {tf}: {e}")
                continue
            if tf == "4h":
                df = to_4h(df)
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
                for text, lvl, side, wick, target in signals_at(df, i, ph, pl):
                    entry = (
                        f"{name} {tf} | {local_time(closed_at)}\n{text}\n"
                        f"Level {lvl:.{dec}f} | Close {df['close'].iloc[i]:.{dec}f}"
                        + sizing_text(name, side, df["close"].iloc[i], wick, target, dec)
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