"""Technical analysis on OHLCV candles. Pure functions: candles in, numbers and plain-English signals out.
No single indicator can trigger a trade; `analyse` combines them across timeframes into one vote."""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

TF_WEIGHTS = {"1m": 0.15, "5m": 0.30, "15m": 0.25, "1h": 0.20, "4h": 0.10}
MIN_BARS = 30
TF_NAMES = {"1m": "1-minute chart", "5m": "5-minute chart", "15m": "15-minute chart", "1h": "1-hour chart", "4h": "4-hour chart"}


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn != 0, 100.0).where(up.notna())


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[pd.Series, pd.Series, pd.Series]:
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return line, sig, line - sig


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = close.rolling(n).mean()
    sd = close.rolling(n).std(ddof=0)
    return mid - k * sd, mid, mid + k * sd


def true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift(1)
    return pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def vwap(df: pd.DataFrame, n: int | None = None) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3
    pv, v = tp * df["volume"], df["volume"]
    if n:
        return pv.rolling(n, min_periods=1).sum() / v.rolling(n, min_periods=1).sum().replace(0, np.nan)
    return pv.cumsum() / v.cumsum().replace(0, np.nan)


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up, dn = df["high"].diff(), -df["low"].diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    a = atr(df, n).replace(0, np.nan)
    pdi = 100 * plus.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / a
    mdi = 100 * minus.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def volume_profile_poc(df: pd.DataFrame, bins: int = 24) -> float | None:
    """Price level where the most volume traded (point of control)."""
    if len(df) < 5 or df["volume"].sum() <= 0:
        return None
    lo, hi = float(df["low"].min()), float(df["high"].max())
    if hi <= lo:
        return None
    tp = ((df["high"] + df["low"] + df["close"]) / 3).to_numpy()
    hist, edges = np.histogram(tp, bins=bins, range=(lo, hi), weights=df["volume"].to_numpy())
    i = int(hist.argmax())
    return float((edges[i] + edges[i + 1]) / 2)


def pivots(df: pd.DataFrame, k: int = 3) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Swing highs and lows: bars higher/lower than k bars on each side. The last k bars can't be
    confirmed yet, so they are never reported (no look-ahead)."""
    h, l = df["high"].to_numpy(), df["low"].to_numpy()
    highs, lows = [], []
    for i in range(k, len(df) - k):
        if h[i] == h[i - k:i + k + 1].max() and (h[i] > h[i - k:i]).all():
            highs.append((i, float(h[i])))
        if l[i] == l[i - k:i + k + 1].min() and (l[i] < l[i - k:i]).all():
            lows.append((i, float(l[i])))
    return highs, lows


def support_resistance(df: pd.DataFrame, k: int = 3) -> tuple[float | None, float | None]:
    """Nearest confirmed swing low below price and swing high above price."""
    if len(df) < 2 * k + 3:
        return None, None
    price = float(df["close"].iloc[-1])
    highs, lows = pivots(df, k)
    below = [p for _, p in lows if p < price]
    above = [p for _, p in highs if p > price]
    return (max(below) if below else None), (min(above) if above else None)


def divergence(df: pd.DataFrame, r: pd.Series, k: int = 3) -> str | None:
    highs, lows = pivots(df, k)
    if len(highs) >= 2:
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if p2 > p1 and pd.notna(r.iloc[i1]) and pd.notna(r.iloc[i2]) and r.iloc[i2] < r.iloc[i1] - 2:
            return "bearish"
    if len(lows) >= 2:
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if p2 < p1 and pd.notna(r.iloc[i1]) and pd.notna(r.iloc[i2]) and r.iloc[i2] > r.iloc[i1] + 2:
            return "bullish"
    return None


def analyse_tf(df: pd.DataFrame, tf: str) -> dict[str, Any] | None:
    """Indicators and a vote in [-1, +1] for one timeframe. None if too little data."""
    if df is None or len(df) < MIN_BARS:
        return None
    tf_key = tf
    c, v = df["close"], df["volume"]
    price = float(c.iloc[-1])
    e9, e21, e50 = ema(c, 9), ema(c, 21), ema(c, 50)
    r = rsi(c)
    m_line, m_sig, m_hist = macd(c)
    bl, bm, bu = bollinger(c)
    a = atr(df)
    vw = vwap(df, 60)
    ad = adx(df)
    bull: list[str] = []
    bear: list[str] = []
    vote = 0.0
    tf = TF_NAMES.get(tf, tf)      # plain-English name used in the explanations below

    def last(s: pd.Series) -> float | None:
        x = s.iloc[-1]
        return None if pd.isna(x) else float(x)

    le9, le21, le50 = last(e9), last(e21), last(e50)
    if le9 and le21:
        if le9 > le21 and price > le9:
            vote += 0.25
            bull.append(f"{tf}: price is above its recent averages (uptrend)")
        elif le9 < le21 and price < le9:
            vote -= 0.25
            bear.append(f"{tf}: price is below its recent averages (downtrend)")
        cross = (e9 > e21).astype(int).diff().iloc[-5:]
        if (cross == 1).any():
            vote += 0.1
            bull.append(f"{tf}: trend has just turned upward")
        elif (cross == -1).any():
            vote -= 0.1
            bear.append(f"{tf}: trend has just turned downward")
    if le50:
        vote += 0.1 if price > le50 else -0.1
    lr = last(r)
    if lr is not None:
        if lr >= 85:
            vote -= 0.2
            bear.append(f"{tf}: risen too far too fast, often followed by a drop (RSI {lr:.0f})")
        elif 50 <= lr < 75:
            vote += 0.15
            bull.append(f"{tf}: steady buying strength (RSI {lr:.0f})")
        elif lr < 40:
            vote -= 0.15
            bear.append(f"{tf}: weak buying strength (RSI {lr:.0f})")
    lh = last(m_hist)
    if lh is not None and len(m_hist.dropna()) >= 2:
        prev = float(m_hist.dropna().iloc[-2])
        if lh > 0 and lh > prev:
            vote += 0.15
            bull.append(f"{tf}: upward momentum is growing")
        elif lh < 0 and lh < prev:
            vote -= 0.15
            bear.append(f"{tf}: downward momentum is growing")
    lvw = last(vw)
    if lvw:
        if price > lvw:
            vote += 0.1
            bull.append(f"{tf}: price is above the average price paid recently")
        else:
            vote -= 0.1
            bear.append(f"{tf}: price is below the average price paid recently")
    lbu, lbl = last(bu), last(bl)
    if lbu and price > lbu * 1.02:
        vote -= 0.1
        bear.append(f"{tf}: price is unusually far above its normal range")
    vol_avg = float(v.iloc[-21:-1].mean()) if len(v) > 21 else 0.0
    vol_spike = bool(vol_avg > 0 and float(v.iloc[-1]) > 2.5 * vol_avg)
    prior_high = float(df["high"].iloc[-21:-1].max())
    breakout = bool(price > prior_high and vol_avg > 0 and float(v.iloc[-3:].mean()) > 1.5 * vol_avg)
    if breakout:
        vote += 0.2
        bull.append(f"{tf}: broke above its recent high with more trading than usual")
    elif vol_spike and float(c.iloc[-1]) < float(df["open"].iloc[-1]):
        vote -= 0.15
        bear.append(f"{tf}: sudden heavy trading while the price fell")
    lad = last(ad)
    if lad is not None and lad >= 25:
        if vote > 0:
            vote += 0.05
            bull.append(f"{tf}: the trend is strong")
        elif vote < 0:
            vote -= 0.05
    div = divergence(df, r)
    if div == "bearish":
        vote -= 0.15
        bear.append(f"{tf}: price made a new high but buying strength is fading")
    elif div == "bullish":
        vote += 0.1
        bull.append(f"{tf}: price made a new low but selling strength is fading")
    sup, res = support_resistance(df)
    la = last(a)
    return {"tf": tf_key, "bars": len(df), "price": price, "vote": float(np.clip(vote, -1, 1)),
            "rsi": lr, "macd_hist": lh, "ema9": le9, "ema21": le21, "ema50": le50, "vwap": lvw,
            "bb_upper": lbu, "bb_lower": lbl, "atr": la, "atr_pct": (la / price * 100) if la else None,
            "adx": lad, "breakout": breakout, "volume_spike": vol_spike, "divergence": div,
            "support": sup, "resistance": res, "poc": volume_profile_poc(df.iloc[-120:]),
            "bullish": bull, "bearish": bear}


def analyse(frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Combine all available timeframes. `available` is False when no timeframe had enough candles."""
    per = {tf: res for tf in TF_WEIGHTS if (res := analyse_tf(frames.get(tf), tf))}
    if not per:
        return {"available": False, "agg": 0.0, "timeframes": {}, "bullish": [], "bearish": [],
                "aligned": 0, "atr_pct": None, "resistance": None, "support": None, "breakout": False}
    wsum = sum(TF_WEIGHTS[tf] for tf in per)
    agg = sum(TF_WEIGHTS[tf] * r["vote"] for tf, r in per.items()) / wsum
    ref = per.get("5m") or per.get("15m") or per.get("1m") or next(iter(per.values()))
    return {"available": True, "agg": float(agg), "timeframes": per,
            "bullish": [s for r in per.values() for s in r["bullish"]],
            "bearish": [s for r in per.values() for s in r["bearish"]],
            "aligned": sum(1 for r in per.values() if r["vote"] > 0.15),
            "against": sum(1 for r in per.values() if r["vote"] < -0.15),
            "atr_pct": ref["atr_pct"], "resistance": ref["resistance"], "support": ref["support"],
            "breakout": any(r["breakout"] for tf, r in per.items() if tf in ("5m", "15m")),
            "rsi_5m": (per.get("5m") or ref)["rsi"], "ref_price": ref["price"]}
