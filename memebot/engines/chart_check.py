"""Spots charts that were drawn by a robot rather than by real traders.

A common rug pull looks like a staircase: one program buys a tiny, equal amount again and again so
the price climbs in neat even steps, then the insiders sell into anyone who was attracted by the
"rising" chart. Real trading is messy: moves come in all sizes, up and down. So the tests here look
for moves that are too regular to be people.

These are estimates from price data only. They can block a buy; they never prove anything.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Sequence

MIN_MOVES = 20            # price moves needed before judging a chart
LOOKBACK = 90             # judge the most recent candles only
TINY_TRADE_USD = 5.0      # average trade this small, across many trades, is a program trading with itself


def _spread(v: Sequence[float]) -> float:
    """How varied the sizes are: 0 = all identical, about 0.75 or more = natural."""
    m = sum(v) / len(v)
    return (sum((x - m) ** 2 for x in v) / len(v)) ** 0.5 / m if m > 0 else 0.0


def staircase(closes: Sequence[float]) -> str | None:
    """A plain-English reason if the price moves look machine-made, else None."""
    c = [float(x) for x in closes if x and x > 0][-LOOKBACK:]
    moves = [b / a - 1 for a, b in zip(c, c[1:]) if b != a]
    if len(moves) < MIN_MOVES:
        return None
    ups, downs = [m for m in moves if m > 0], [-m for m in moves if m < 0]
    sizes = [abs(m) for m in moves]

    # 1. Every move is nearly the same size, whichever way it goes.
    if _spread(sizes) <= 0.35:
        return "Fake-looking chart: every price move is almost exactly the same size, which real trading never is"

    # 2. Sawtooth: lots of small, equal steps up, then a few big drops.
    if len(ups) >= 12 and len(ups) >= 0.68 * len(moves) and _spread(ups) <= 0.5 \
            and (not downs or median(downs) >= 2.2 * median(ups)):
        return ("Fake-looking chart: the price climbs in small equal steps and then drops sharply "
                "(a staircase pattern, typical of a robot pushing the price up before a rug pull)")

    # 3. Long runs in one direction made of equal steps.
    in_runs, runs, i = 0, 0, 0
    while i < len(moves):
        j = i
        while j < len(moves) and (moves[j] > 0) == (moves[i] > 0):
            j += 1
        if j - i >= 6 and _spread(sizes[i:j]) <= 0.4:
            in_runs, runs = in_runs + (j - i), runs + 1
        i = j
    if runs >= 2 and in_runs >= 0.45 * len(moves):
        return ("Fake-looking chart: the price moves in long runs of equal steps "
                "(a staircase pattern, typical of a robot controlling the price)")
    return None


def tiny_trades(volume_usd: float, trades: int) -> str | None:
    if trades >= 80 and volume_usd > 0 and volume_usd / trades < TINY_TRADE_USD:
        return (f"Fake-looking trading: {trades} trades in the last hour averaging only ${volume_usd / trades:.2f} each "
                "(a robot making tiny trades to look busy)")
    return None


def lopsided(buys: int, sells: int, change_h1: float) -> str | None:
    """Far more buys than sells, yet the price did not rise: the buys must be tiny and the sells big."""
    if buys + sells >= 300 and buys >= 2.5 * max(sells, 1) and change_h1 <= 5:
        return (f"Fake-looking trading: {buys} buys vs {sells} sells in the last hour, but the price did not rise "
                "(lots of tiny robot buys while bigger holders sell into them)")
    return None


def robot_trades(trades: Sequence[dict[str, Any]]) -> str | None:
    """Looks at the coin's latest individual trades for signs that a program, not people, is trading."""
    sizes = [t["usd"] for t in trades]
    if len(sizes) < 100:
        return None
    mid = median(sizes)
    if mid < TINY_TRADE_USD:
        return (f"Fake-looking trading: most of the latest {len(sizes)} trades are tiny (typically ${mid:.2f} each), "
                "which is a robot making the chart look busy, not real buyers")
    big = [round(x) for x in sizes if x >= 50]
    if len(big) >= 6:
        top = max(set(big), key=big.count)
        same = sum(1 for x in big if abs(x - top) <= max(1, top * 0.01))
        if same >= 5 and same >= 0.6 * len(big):
            return (f"Fake-looking trading: the same ${top} trade was repeated {same} times in the latest trades "
                    "(one program doing most of the real trading)")
    return None


def check(snap: Any, frames: dict[str, Any]) -> list[str]:
    """Reasons this coin's chart or trading looks manufactured ([] when it looks normal or can't be judged)."""
    out: list[str] = []
    m1 = frames.get("1m")
    if m1 is not None and len(m1):
        r = staircase(list(m1["close"]))
        if r:
            out.append(r)
    r = tiny_trades(snap.volume.get("h1", 0.0), snap.buys("h1") + snap.sells("h1"))
    if r:
        out.append(r)
    r = lopsided(snap.buys("h1"), snap.sells("h1"), snap.price_change.get("h1", 0.0))
    if r:
        out.append(r)
    return out
