"""Wording for Telegram messages. Plain English, a few emojis, Telegram's HTML formatting.

Every value that comes from outside (coin names, reasons) goes through esc() so a coin called
"<b>" can't break a message. Nothing here promises profit: practice results are always labelled.
"""
from __future__ import annotations

from html import escape
from typing import Any, Sequence

from .cards import hold, mc, mc_move, pct, usd

HELP = ("<b>Use the buttons at the bottom of this chat</b>\n"
        "📊 <b>Status</b>  how the bot is doing right now, with a chart\n"
        "🧾 <b>Trades</b>  the last finished trades and their profit\n"
        "💼 <b>Coins held</b>  what the bot holds at the moment\n"
        "🛑 <b>Stop buying</b>  stop the bot buying anything new\n"
        "▶️ <b>Resume buying</b>  let it buy again\n"
        "🖥 <b>Dashboard</b>  a button that opens the full dashboard\n"
        "🎚 <b>Trading style</b>  choose Careful, Balanced or Aggressive\n"
        "💵 <b>Real money</b> / 🧪 <b>Practice</b>  switch between real and pretend money (real money asks you to confirm)\n"
        "❓ <b>Help</b>  show this list and bring the buttons back\n\n"
        "<i>You can also type /status, /trades, /holding, /dashboard, /style, /live, /practice, /stop, /resume, /version or /help.</i>")


def esc(s: Any) -> str:
    return escape(str(s if s is not None else ""), quote=False)


def mode_line(practice: bool) -> str:
    return "🧪 <i>Practice mode: pretend money</i>" if practice else "💵 <b>REAL MONEY</b>"


def _usd(v: float | None, sign: bool = False) -> str:
    return f" ({usd(v, sign)})" if v is not None else ""


def started(practice: bool) -> str:
    return (f"🤖 <b>Memebot is online</b>\n{mode_line(practice)}\n\n"
            "I'll message you when I buy or sell, with a chart each time.\nSend /help to see what I can do.")


def style_menu(current: str) -> str:
    from .styles import STYLES
    lines = ["🎚 <b>Trading style</b>  how picky the bot is about what it buys", ""]
    for k, s in STYLES.items():
        lines.append(f"{s['icon']} <b>{s['label']}</b>{'  ← now' if k == current else ''}\n{esc(s['blurb'])}\n")
    lines.append("<i>Every style keeps the same scam checks and loss limits. More trades does not mean more profit.</i>")
    return "\n".join(lines)


def live_not_ready(missing: Sequence[str]) -> str:
    return ("🔒 <b>Real money can't be switched on yet.</b>\nThese have to be set once, by you, in the .env file on the server:\n"
            + "\n".join(f"• {esc(m)}" for m in missing) + "\n\nStill using pretend money.")


def live_confirm(wallet: str, balance_sol: float | None, asks_first: bool, style: str = "") -> str:
    bal = f"{balance_sol:.4f} SOL" if balance_sol is not None else "could not be read just now"
    return ("⚠️ <b>Switch to REAL MONEY?</b>\n\n"
            f"👛 Wallet: <code>{esc(wallet)}</code>\n💰 In it now: <b>{bal}</b>\n"
            + ("✋ It will ask you before every buy.\n" if asks_first else "🤖 It will buy <b>by itself</b>, without asking you first.\n")
            + (f"🎚 Trading style: <b>{esc(style)}</b> (send /style to change it)\n" if style else "")
            + "\nYou can lose everything in that wallet. The real-money code is new and has had little real use.\n"
              "<i>This button works for 2 minutes.</i>")


def dashboard(url: str) -> str:
    return (f"🖥 <b>Your dashboard</b>\nTap the button below, or open this address:\n{esc(url)}\n\n"
            "<i>It asks for your dashboard password. Don't share this address.</i>")


def alert(level: str, msg: str) -> str:
    icon = {"critical": "🚨", "warning": "⚠️", "trade": "🔁"}.get(level, "ℹ️")
    return f"{icon} {esc(msg)}"


def _mc_line(start: float | None, end: float | None = None, note: str = "") -> list[str]:
    """['📊 MC: $1.20M'] or ['📊 MC: $1.20M → $1.65M (bought → sold)'], or [] when it is not known."""
    t = mc_move(start, end) if end is not None else mc(start)
    return [f"📊 MC: <b>{t}</b>" + (f" <i>({note})</i>" if note and "→" in t else "")] if t else []


def bought(*, symbol: str, spent_sol: float, spent_usd: float | None, score: float, stop_pct: float,
           targets: Sequence[float], reasons: Sequence[str], practice: bool, mc_usd: float | None = None) -> str:
    lines = [f"🟢 <b>BOUGHT ${esc(symbol)}</b>", mode_line(practice), "",
             f"💰 Spent: <b>{spent_sol:.3f} SOL</b>{_usd(spent_usd)}", *_mc_line(mc_usd),
             f"⭐ Score: <b>{score:.0f}</b> / 100",
             f"🛡 Loss limit: sells by itself if the price drops <b>{stop_pct:.0f}%</b>"]
    if targets:
        lines.append("🎯 Profit targets: " + ", ".join(f"+{t:.0f}%" for t in targets))
    if reasons:
        lines += ["", "<b>Why it bought</b>"] + [f"✅ {esc(r)}" for r in reasons[:4]]
    return "\n".join(lines)


def sold(*, symbol: str, pnl_sol: float, pnl_pct: float, pnl_usd: float | None, held_s: float | None, reason: str,
         balance_sol: float, practice: bool, mc_buy: float | None = None, mc_sell: float | None = None) -> str:
    win = pnl_sol > 0
    head = f"{'🚀' if pnl_pct >= 25 else '✅' if win else '🔻'} <b>SOLD ${esc(symbol)}  {pct(pnl_pct)}</b>"
    return "\n".join([head, mode_line(practice), "",
                      f"{'💵' if win else '💸'} {'Profit' if win else 'Loss'}: <b>{pnl_sol:+.4f} SOL</b>{_usd(pnl_usd, True)}",
                      *_mc_line(mc_buy, mc_sell or 0, "bought → sold"),
                      f"⏱ Held for: {hold(held_s)}", f"📝 Why it sold: {esc(reason)}", "",
                      f"💼 Total value now: <b>{balance_sol:.3f} SOL</b>"])


def sold_part(*, symbol: str, got_sol: float, pnl_sol: float, pnl_pct: float | None, pnl_usd: float | None, reason: str,
              practice: bool, mc_buy: float | None = None, mc_sell: float | None = None) -> str:
    win = pnl_sol > 0
    head = f"🎯 <b>TOOK PROFIT on ${esc(symbol)}</b>" if win else f"✂️ <b>SOLD PART of ${esc(symbol)}</b>"
    res = f"<b>{pnl_sol:+.4f} SOL</b>" + (f" ({pct(pnl_pct)})" if pnl_pct is not None else "") + _usd(pnl_usd, True)
    return "\n".join([head, mode_line(practice), "", f"💰 Sold for: <b>{got_sol:.3f} SOL</b>",
                      f"{'💵' if win else '💸'} On this part: {res}", *_mc_line(mc_buy, mc_sell or 0, "bought → sold"),
                      f"📝 Why: {esc(reason)}", "",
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
        t = mc_move(r.get("mc_buy"), r.get("mc_now"))
        if t:
            out.append(f"      MC: {t}" + (" <i>(bought → now)</i>" if "→" in t else ""))
    return "\n".join(out)
