"""Wording for Telegram messages. Plain English, a few emojis, Telegram's HTML formatting.

Every value that comes from outside (coin names, reasons) goes through esc() so a coin called
"<b>" can't break a message. Nothing here promises profit: practice results are always labelled.
"""
from __future__ import annotations

from html import escape
from typing import Any, Sequence

from .cards import hold, pct, usd

HELP = ("<b>Use the buttons at the bottom of this chat</b>\n"
        "📊 <b>Status</b>  how the bot is doing right now, with a chart\n"
        "🧾 <b>Trades</b>  the last finished trades and their profit\n"
        "💼 <b>Coins held</b>  what the bot holds at the moment\n"
        "🛑 <b>Stop buying</b>  stop the bot buying anything new\n"
        "▶️ <b>Resume buying</b>  let it buy again\n"
        "🖥 <b>Dashboard</b>  a button that opens the full dashboard\n"
        "❓ <b>Help</b>  show this list and bring the buttons back\n\n"
        "<i>You can also type /status, /trades, /holding, /dashboard, /stop, /resume, /version or /help.</i>")


def esc(s: Any) -> str:
    return escape(str(s if s is not None else ""), quote=False)


def mode_line(practice: bool) -> str:
    return "🧪 <i>Practice mode: pretend money</i>" if practice else "💵 <b>REAL MONEY</b>"


def _usd(v: float | None, sign: bool = False) -> str:
    return f" ({usd(v, sign)})" if v is not None else ""


def started(practice: bool) -> str:
    return (f"🤖 <b>Memebot is online</b>\n{mode_line(practice)}\n\n"
            "I'll message you when I buy or sell, with a chart each time.\nSend /help to see what I can do.")


def dashboard(url: str) -> str:
    return (f"🖥 <b>Your dashboard</b>\nTap the button below, or open this address:\n{esc(url)}\n\n"
            "<i>It asks for your dashboard password. Don't share this address.</i>")


def alert(level: str, msg: str) -> str:
    icon = {"critical": "🚨", "warning": "⚠️", "trade": "🔁"}.get(level, "ℹ️")
    return f"{icon} {esc(msg)}"


def bought(*, symbol: str, spent_sol: float, spent_usd: float | None, score: float, stop_pct: float,
           targets: Sequence[float], reasons: Sequence[str], practice: bool) -> str:
    lines = [f"🟢 <b>BOUGHT ${esc(symbol)}</b>", mode_line(practice), "",
             f"💰 Spent: <b>{spent_sol:.3f} SOL</b>{_usd(spent_usd)}",
             f"⭐ Score: <b>{score:.0f}</b> / 100",
             f"🛡 Loss limit: sells by itself if the price drops <b>{stop_pct:.0f}%</b>"]
    if targets:
        lines.append("🎯 Profit targets: " + ", ".join(f"+{t:.0f}%" for t in targets))
    if reasons:
        lines += ["", "<b>Why it bought</b>"] + [f"✅ {esc(r)}" for r in reasons[:4]]
    return "\n".join(lines)


def sold(*, symbol: str, pnl_sol: float, pnl_pct: float, pnl_usd: float | None, held_s: float | None, reason: str,
         balance_sol: float, practice: bool) -> str:
    win = pnl_sol > 0
    head = f"{'🚀' if pnl_pct >= 25 else '✅' if win else '🔻'} <b>SOLD ${esc(symbol)}  {pct(pnl_pct)}</b>"
    return "\n".join([head, mode_line(practice), "",
                      f"{'💵' if win else '💸'} {'Profit' if win else 'Loss'}: <b>{pnl_sol:+.4f} SOL</b>{_usd(pnl_usd, True)}",
                      f"⏱ Held for: {hold(held_s)}", f"📝 Why it sold: {esc(reason)}", "",
                      f"💼 Total value now: <b>{balance_sol:.3f} SOL</b>"])


def sold_part(*, symbol: str, got_sol: float, pnl_sol: float, pnl_pct: float | None, pnl_usd: float | None, reason: str,
              practice: bool) -> str:
    win = pnl_sol > 0
    head = f"🎯 <b>TOOK PROFIT on ${esc(symbol)}</b>" if win else f"✂️ <b>SOLD PART of ${esc(symbol)}</b>"
    res = f"<b>{pnl_sol:+.4f} SOL</b>" + (f" ({pct(pnl_pct)})" if pnl_pct is not None else "") + _usd(pnl_usd, True)
    return "\n".join([head, mode_line(practice), "", f"💰 Sold for: <b>{got_sol:.3f} SOL</b>",
                      f"{'💵' if win else '💸'} On this part: {res}", f"📝 Why: {esc(reason)}", "",
                      "The rest is still held and protected by its loss limit."])


def approval(*, symbol: str, score: float, size_sol: float, stop_pct: float, reasons: Sequence[str]) -> str:
    return "\n".join([f"🙋 <b>Buy ${esc(symbol)}?</b>", "", f"⭐ Score: <b>{score:.0f}</b> / 100",
                      f"💰 It would spend: <b>{size_sol:.3f} SOL</b>", f"🛡 Loss limit: -{stop_pct:.0f}%", ""]
                     + [f"✅ {esc(r)}" for r in reasons[:5]] + ["", "Tap a button below. The offer runs out in a few minutes."])


def status(*, practice: bool, equity_sol: float, equity_usd: float | None, day_pct: float, total_pct: float | None,
           open_positions: int, realised_sol: float, win_rate: float | None, closed: int, can_open: bool, reason: str,
           killed: bool) -> str:
    state = "🛑 Buying stopped" if killed else "🟢 Running" if can_open else f"⏸ Buying paused: {esc(reason)}"
    wr = f"{win_rate * 100:.0f}% of {closed}" if win_rate is not None else "none finished yet"
    return "\n".join(["📊 <b>Memebot status</b>", mode_line(practice), "", state, "",
                      f"💼 Total value: <b>{equity_sol:.3f} SOL</b>{_usd(equity_usd)}",
                      f"📅 Today: <b>{pct(day_pct, 2)}</b>", f"📈 Since the start: <b>{pct(total_pct, 2)}</b>",
                      f"💵 Profit banked: <b>{realised_sol:+.4f} SOL</b>", f"🏆 Winning trades: {wr}",
                      f"🪙 Coins held now: {open_positions}"])


def daily(*, practice: bool, equity_sol: float, equity_usd: float | None, day_pct: float, realised_sol: float,
          win_rate: float | None, closed: int, open_positions: int, trades: int) -> str:
    mood = "📈" if day_pct > 0 else "📉" if day_pct < 0 else "➖"
    wr = f"{win_rate * 100:.0f}% of {closed}" if win_rate is not None else "none finished yet"
    return "\n".join(["🗓 <b>Daily summary</b>", mode_line(practice), "",
                      f"{mood} Last 24 hours: <b>{pct(day_pct, 2)}</b>",
                      f"💼 Total value: <b>{equity_sol:.3f} SOL</b>{_usd(equity_usd)}",
                      f"💵 Profit banked so far: <b>{realised_sol:+.4f} SOL</b>", f"🏆 Winning trades: {wr}",
                      f"🪙 Coins held now: {open_positions}", f"🔁 Buys and sells so far: {trades}"])


def trades(rows: Sequence[dict[str, Any]], sol_usd: float | None, practice: bool) -> str:
    if not rows:
        return f"🧾 <b>Finished trades</b>\n{mode_line(practice)}\n\nNone yet. I only buy when several checks all agree."
    out = ["🧾 <b>Last finished trades</b>", mode_line(practice), ""]
    for r in rows:
        p, c = r["realised_pnl_sol"], r["cost_sol"] or 0
        out.append(f"{'✅' if p > 0 else '❌'} <b>${esc(r['symbol'])}</b>  {pct(p / c * 100 if c else None)}  "
                   f"({p:+.4f} SOL{', ' + usd(p * sol_usd, True) if sol_usd else ''})  ·  {hold((r['closed_at'] or 0) - (r['opened_at'] or 0))}")
    return "\n".join(out)


def holding(rows: Sequence[dict[str, Any]], practice: bool) -> str:
    if not rows:
        return f"💼 <b>Coins held now</b>\n{mode_line(practice)}\n\nNone at the moment."
    out = ["💼 <b>Coins held now</b>", mode_line(practice), ""]
    for r in rows:
        out.append(f"{'🟢' if r['pnl_sol'] > 0 else '🔴' if r['pnl_sol'] < 0 else '⚪'} <b>${esc(r['symbol'])}</b>  {pct(r['pnl_pct'])}  "
                   f"({r['pnl_sol']:+.4f} SOL)  ·  in {r['size_sol']:.3f} SOL  ·  {hold(r['held_s'])}")
    return "\n".join(out)
