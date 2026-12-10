"""Forex setup scanner: liquidity sweeps, resistance breaks, break and retest, and trend + price action pullbacks."""
import os
import sys
from bisect import bisect_left, bisect_right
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
BREAK_SUPPORT = True
LOCAL_TZ_OFFSET_HOURS = 2
# ---- Trend + price action strategy (trend, pullback to support/resistance, pin bar / engulfing) ----
TREND_PULLBACK = True
TREND_TIMEFRAMES = ("1h", "4h", "1d")  # works best on higher time frames
EMA_PERIOD = 50
TREND_SWING = 6          # bigger swings used only to judge the trend
TOUCH_ATR = 0.30         # how close to a level counts as touching (x ATR)
PIN_WICK_RATIO = 2.0     # rejection wick must be at least 2x the body
PIN_WICK_SHARE = 0.55    # ...and at least 55% of the whole candle
TREND_RR = 2.0           # take profit = 2 x risk
# ---- Break and retest: price breaks a level, pulls back to it, and the level holds (buy on resistance, sell on support) ----
BREAK_RETEST = True
RETEST_MAX_BARS = 30     # retest must happen within this many candles after the break
RETEST_MOVE_ATR = 0.5    # price must first move this far (x ATR) above the level after the break
RETEST_RR = 2.0          # take profit = 2 x risk
RETEST_TOUCH_ATR = 0.15  # retest must come this close to the level (x ATR), tighter than TOUCH_ATR
RETEST_MAX_CLOSE_ATR = 1.0  # skip if the candle closes further than this (x ATR) from the level
MIN_RR = 1.0             # hide alerts whose reward is smaller than this x risk (set 0 to show everything)
# ---- Backtest settings (run with --backtest) ----
BT_RANGES = {"5m": "30d", "15m": "60d", "30m": "60d", "1h": "1y", "4h": "1y", "1d": "5y"}  # how much past data to test on
BT_MAX_BARS = 100     # if neither stop nor target is hit within this many candles, close the trade at market
BT_DEFAULT_RR = 2.0   # alerts with no target (breaks) are tested with a target at this x risk
BT_MIN_TRADES = 15    # only show rows with at least this many trades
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
        if reward_dist / stop_dist < MIN_RR:
            return None  # reward too small compared with risk: hide this alert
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
    if BREAK_SUPPORT:
        for p in lows:
            lvl = lo[p]
            if cl[p + 1 : i].min() >= lvl and cl[i] < lvl:
                found.append(("Break of SUPPORT (closed below swing low)", lvl, "sell", lvl, None))
                break
    return found


def trend_signals(df, i, name, tf, ema, ph, pl, ph6, pl6):
    """Trend + price action: pullback to a level in the trend, confirmed by a pin bar or engulfing candle."""
    if not TREND_PULLBACK or tf not in TREND_TIMEFRAMES or i < EMA_PERIOD + 10:
        return []
    hi, lo, cl, op = df["high"].values, df["low"].values, df["close"].values, df["open"].values

    # 1) trend from big swings + rising/falling EMA
    th = [p for p in ph6 if p <= i - TREND_SWING][-2:]
    tl = [p for p in pl6 if p <= i - TREND_SWING][-2:]
    if len(th) < 2 or len(tl) < 2:
        return []
    hh, hl = hi[th[1]] > hi[th[0]], lo[tl[1]] > lo[tl[0]]
    lh, ll = hi[th[1]] < hi[th[0]], lo[tl[1]] < lo[tl[0]]
    if hh and hl and ema[i] > ema[i - 10]:
        trend = "up"
    elif lh and ll and ema[i] < ema[i - 10]:
        trend = "down"
    else:
        return []

    # 2) ATR and support/resistance levels (same swing levels the scanner already uses)
    tr = [max(hi[j] - lo[j], abs(hi[j] - cl[j - 1]), abs(lo[j] - cl[j - 1])) for j in range(i - 13, i + 1)]
    atr = sum(tr) / len(tr)
    if atr <= 0:
        return []
    tol = atr * TOUCH_ATR
    start, end = i - LOOKBACK, i - 1 - SWING
    high_levels = [hi[p] for p in ph if start <= p <= end]
    low_levels = [lo[p] for p in pl if start <= p <= end]

    body = abs(cl[i] - op[i])
    rng = hi[i] - lo[i]
    if rng <= 0:
        return []
    sb, found = STOP_BUFFER[name], []

    if trend == "up":
        lower = min(op[i], cl[i]) - lo[i]
        pin = lower >= PIN_WICK_RATIO * max(body, rng * 0.05) and lower / rng >= PIN_WICK_SHARE
        engulf = cl[i - 1] < op[i - 1] and cl[i] > op[i] and cl[i] >= op[i - 1] and op[i] <= cl[i - 1]
        pattern = "pin bar" if pin else ("bullish engulfing" if engulf else None)
        if pattern:
            levels = low_levels + [v for v in high_levels if v < cl[i]]  # old resistance flipped to support
            for lvl in sorted(levels, reverse=True):
                if abs(lo[i] - lvl) <= tol or lo[i] <= lvl <= cl[i]:
                    risk = cl[i] - (lo[i] - sb)
                    if risk > 0:
                        target = cl[i] + TREND_RR * risk + TP_BUFFER[name]
                        found.append((f"Trend + price action: uptrend pullback to support, {pattern}", lvl, "buy", lo[i], target))
                    break
    else:
        upper = hi[i] - max(op[i], cl[i])
        pin = upper >= PIN_WICK_RATIO * max(body, rng * 0.05) and upper / rng >= PIN_WICK_SHARE
        engulf = cl[i - 1] > op[i - 1] and cl[i] < op[i] and cl[i] <= op[i - 1] and op[i] >= cl[i - 1]
        pattern = "pin bar" if pin else ("bearish engulfing" if engulf else None)
        if pattern:
            levels = high_levels + [v for v in low_levels if v > cl[i]]  # old support flipped to resistance
            for lvl in sorted(levels):
                if abs(hi[i] - lvl) <= tol or cl[i] <= lvl <= hi[i]:
                    risk = (hi[i] + sb) - cl[i]
                    if risk > 0:
                        target = cl[i] - TREND_RR * risk - TP_BUFFER[name]
                        found.append((f"Trend + price action: downtrend pullback to resistance, {pattern}", lvl, "sell", hi[i], target))
                    break
    return found


def retest_signals(df, i, name, ph, pl):
    """Break and retest. Buy: broke resistance, pulled back, held as support. Sell: broke support, pulled up, held as resistance."""
    if not BREAK_RETEST or i < 20:
        return []
    hi, lo, cl, op = df["high"].values, df["low"].values, df["close"].values, df["open"].values
    tr = [max(hi[j] - lo[j], abs(hi[j] - cl[j - 1]), abs(lo[j] - cl[j - 1])) for j in range(i - 13, i + 1)]
    atr = sum(tr) / len(tr)
    if atr <= 0:
        return []
    # ATR from the candles BEFORE this one, so a spike candle does not inflate it
    tr_prev = [max(hi[j] - lo[j], abs(hi[j] - cl[j - 1]), abs(lo[j] - cl[j - 1])) for j in range(i - 14, i)]
    atr_prev = sum(tr_prev) / len(tr_prev)
    tol = atr_prev * RETEST_TOUCH_ATR
    max_close = atr_prev * RETEST_MAX_CLOSE_ATR
    sb = STOP_BUFFER[name]
    start, end = i - LOOKBACK, i - 1 - SWING
    found = []

    if cl[i] > op[i]:  # BUY: retest of broken resistance, candle closes bullish
        for p in sorted([p for p in ph if start <= p <= end], reverse=True):
            lvl = hi[p]
            broke = [k for k in range(p + 1, i) if cl[k] > lvl]
            if not broke:
                continue
            k0 = broke[0]
            if i - k0 < 2 or i - k0 > RETEST_MAX_BARS:
                continue
            if min(cl[k0 + 1 : i]) <= lvl - tol:           # level failed
                continue
            if max(hi[k0:i]) < lvl + atr * RETEST_MOVE_ATR:  # never moved away
                continue
            if lo[i] <= lvl + tol and lo[i] > lvl - atr * 0.5 and lvl < cl[i] <= lvl + max_close:
                risk = cl[i] - (lo[i] - sb)
                if risk > 0:
                    target = cl[i] + RETEST_RR * risk + TP_BUFFER[name]
                    found.append(("Retest of broken RESISTANCE (pulled back to the level and held as support)", lvl, "buy", lo[i], target))
                    break

    if cl[i] < op[i]:  # SELL: retest of broken support, candle closes bearish
        for p in sorted([p for p in pl if start <= p <= end], reverse=True):
            lvl = lo[p]
            broke = [k for k in range(p + 1, i) if cl[k] < lvl]
            if not broke:
                continue
            k0 = broke[0]
            if i - k0 < 2 or i - k0 > RETEST_MAX_BARS:
                continue
            if max(cl[k0 + 1 : i]) >= lvl + tol:           # level failed
                continue
            if min(lo[k0:i]) > lvl - atr * RETEST_MOVE_ATR:  # never moved away
                continue
            if hi[i] >= lvl - tol and hi[i] < lvl + atr * 0.5 and lvl - max_close <= cl[i] < lvl:
                risk = (hi[i] + sb) - cl[i]
                if risk > 0:
                    target = cl[i] - RETEST_RR * risk - TP_BUFFER[name]
                    found.append(("Retest of broken SUPPORT (pulled up to the level and held as resistance)", lvl, "sell", hi[i], target))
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


def win(lst, a, b):
    """Items of a sorted list between a and b (inclusive)."""
    return lst[bisect_left(lst, a) : bisect_right(lst, b)]


def setup_label(text, side):
    if text.startswith("Liquidity sweep of swing HIGH"):
        return "Sweep of HIGH (sell)"
    if text.startswith("Liquidity sweep of swing LOW"):
        return "Sweep of LOW (buy)"
    if text.startswith("Break of RESISTANCE"):
        return "Break of RESISTANCE (buy)"
    if text.startswith("Break of SUPPORT"):
        return "Break of SUPPORT (sell)"
    if text.startswith("Retest of broken RESISTANCE"):
        return "Retest of resistance (buy)"
    if text.startswith("Retest of broken SUPPORT"):
        return "Retest of support (sell)"
    return f"Trend + price action ({side})"


def trade_levels(name, side, entry, wick, target):
    """Stop and take profit exactly like the alert shows. Returns None if the alert would be hidden."""
    sb = STOP_BUFFER[name]
    if side == "buy":
        stop = wick - sb
        risk = entry - stop
        tp = target - TP_BUFFER[name] if target is not None else None
        reward = tp - entry if tp is not None else None
    else:
        stop = wick + sb
        risk = stop - entry
        tp = target + TP_BUFFER[name] if target is not None else None
        reward = entry - tp if tp is not None else None
    if risk <= 0:
        return None
    if reward is not None and reward > 0:
        if reward / risk < MIN_RR:
            return None          # live scanner hides these too
    else:
        tp = entry + BT_DEFAULT_RR * risk if side == "buy" else entry - BT_DEFAULT_RR * risk
    return stop, tp, risk


def simulate(side, entry, stop, tp, risk, hi, lo, cl, i):
    """Walk forward from candle i. Returns (R result, exit index) or None if there is not enough data."""
    n = len(cl)
    last = min(n - 1, i + BT_MAX_BARS)
    for j in range(i + 1, last + 1):
        if side == "buy":
            hit_sl, hit_tp = lo[j] <= stop, hi[j] >= tp
        else:
            hit_sl, hit_tp = hi[j] >= stop, lo[j] <= tp
        if hit_sl:                                   # if both happen in one candle, count the loss
            return -1.0, j
        if hit_tp:
            return abs(tp - entry) / risk, j
    if last - i < BT_MAX_BARS:                       # ran out of data before the trade finished
        return None
    r = (cl[last] - entry) / risk if side == "buy" else (entry - cl[last]) / risk
    return r, last


def summarize(rs):
    n = len(rs)
    wins = sum(1 for r in rs if r > 0)
    gain = sum(r for r in rs if r > 0)
    loss = -sum(r for r in rs if r < 0)
    pf = gain / loss if loss > 0 else float("inf")
    return n, 100 * wins / n, sum(rs) / n, sum(rs), pf


def fmt_row(label, rs):
    n, wr, avg, tot, pf = summarize(rs)
    pf_txt = "inf" if pf == float("inf") else f"{pf:.2f}"
    return f"{label}\n   {n} trades | win {wr:.0f}% | avg {avg:+.2f}R | total {tot:+.1f}R | PF {pf_txt}"


def send_chunks(lines):
    msg = ""
    for ln in lines:
        if len(msg) + len(ln) + 1 > 3800:
            send(msg)
            msg = ""
        msg += ln + "\n"
    if msg.strip():
        send(msg)


def run_backtest():
    now = datetime.now(timezone.utc)
    records = []   # (setup, timeframe, pair, R)
    for name, symbol in PAIRS.items():
        for tf, (interval, rng, mins) in TIMEFRAMES.items():
            try:
                df = fetch(symbol, interval, BT_RANGES.get(tf, rng))
            except Exception as e:
                print(f"Could not get long data for {name} {tf} ({e}), using short range")
                try:
                    df = fetch(symbol, interval, rng)
                except Exception as e2:
                    print(f"Could not get {name} {tf}: {e2}")
                    continue
            if tf == "4h":
                df = to_4h(df)
            df = df[df["time"] + pd.Timedelta(minutes=mins) <= now].reset_index(drop=True)
            if len(df) < LOOKBACK + SWING + 5:
                continue
            hi, lo, cl = df["high"].values, df["low"].values, df["close"].values
            ph, pl = find_pivots(df, SWING)
            ph6, pl6 = find_pivots(df, TREND_SWING)
            ema = df["close"].ewm(span=EMA_PERIOD, adjust=False).mean().values
            busy = {}
            before = len(records)
            for i in range(LOOKBACK, len(df) - 1):
                phw, plw = win(ph, i - LOOKBACK - 1, i), win(pl, i - LOOKBACK - 1, i)
                ph6w, pl6w = win(ph6, i - 400, i), win(pl6, i - 400, i)
                sigs = (
                    signals_at(df, i, phw, plw)
                    + trend_signals(df, i, name, tf, ema, phw, plw, ph6w, pl6w)
                    + retest_signals(df, i, name, phw, plw)
                )
                for text, lvl, side, wick, target in sigs:
                    lv = trade_levels(name, side, cl[i], wick, target)
                    if lv is None:
                        continue
                    stop, tp, risk = lv
                    label = setup_label(text, side)
                    key = (label,)
                    if i <= busy.get(key, -1):      # one open trade per setup at a time
                        continue
                    res = simulate(side, cl[i], stop, tp, risk, hi, lo, cl, i)
                    if res is None:
                        continue
                    r, exit_i = res
                    busy[key] = exit_i
                    records.append((label, tf, name, r))
            print(f"Backtested {name} {tf}: {len(df)} candles, {len(records) - before} trades")

    if not records:
        send("Backtest finished but found no trades (could not get data?).")
        return

    ranges = ", ".join(f"{k} {v}" for k, v in BT_RANGES.items())
    lines = [
        "BACKTEST RESULTS",
        "Past data only. 1R = your stop distance. Stops and targets as in the alerts.",
        "No spread or fees included. If stop and target are hit in one candle, it counts as a loss.",
        f"Data: {ranges}",
        "",
        "BY SETUP (all pairs, all timeframes)",
    ]
    by_setup = {}
    for label, tf, pair, r in records:
        by_setup.setdefault(label, []).append(r)
    for label, rs in sorted(by_setup.items(), key=lambda kv: summarize(kv[1])[2], reverse=True):
        lines.append(fmt_row(label, rs))
    send_chunks(lines)

    lines = [f"BY SETUP AND TIMEFRAME (at least {BT_MIN_TRADES} trades, best first)"]
    combo = {}
    for label, tf, pair, r in records:
        combo.setdefault((label, tf), []).append(r)
    rows = [(k, v) for k, v in combo.items() if len(v) >= BT_MIN_TRADES]
    rows.sort(key=lambda kv: summarize(kv[1])[2], reverse=True)
    for (label, tf), rs in rows:
        lines.append(fmt_row(f"{label} | {tf}", rs))
    if not rows:
        lines.append("Not enough trades in any row.")
    send_chunks(lines)

    lines = ["BY PAIR (all setups)"]
    by_pair = {}
    for label, tf, pair, r in records:
        by_pair.setdefault(pair, []).append(r)
    for pair, rs in sorted(by_pair.items(), key=lambda kv: summarize(kv[1])[2], reverse=True):
        lines.append(fmt_row(pair, rs))
    lines.append("")
    lines.append("avg = average result per trade in R. PF = profit factor (above 1 means winners outweigh losers).")
    send_chunks(lines)


def main():
    print("Scanner started. Arguments:", sys.argv[1:])
    if "--test" in sys.argv:
        send("Test message: your forex scanner can reach you.")
        return
    if "--backtest" in sys.argv:
        run_backtest()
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
            ph6, pl6 = find_pivots(df, TREND_SWING)
            ema = df["close"].ewm(span=EMA_PERIOD, adjust=False).mean().values
            if history:
                candles = range(max(LOOKBACK, len(df) - 150), len(df))
            else:
                candles = [len(df) - 1]
            for i in candles:
                closed_at = df["time"].iloc[i] + pd.Timedelta(minutes=mins)
                if not history and now - closed_at > pd.Timedelta(minutes=ALERT_WINDOW_MIN):
                    continue
                for text, lvl, side, wick, target in signals_at(df, i, ph, pl) + trend_signals(df, i, name, tf, ema, ph, pl, ph6, pl6) + retest_signals(df, i, name, ph, pl):
                    sizing = sizing_text(name, side, df["close"].iloc[i], wick, target, dec)
                    if sizing is None:  # RR below MIN_RR
                        continue
                    entry = (
                        f"{name} {tf} | {local_time(closed_at)}\n{text}\n"
                        f"Level {lvl:.{dec}f} | Close {df['close'].iloc[i]:.{dec}f}"
                        + sizing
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