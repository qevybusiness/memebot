"""Entry and exit rules.

Entry needs a high score AND several independent confirmations AND no blockers. The default
answer is "do nothing". Exits are checked in priority order, most urgent first.
"""
from __future__ import annotations

from typing import Any

from ..models import UNAVAILABLE, Decision, ExitAction, ScoreResult, SecurityReport, TokenSnapshot


def plan_stop_and_targets(cfg: Any, atr_pct: float | None) -> tuple[float, list[dict[str, float]]]:
    """Stop distance follows volatility (ATR) inside fixed bounds; targets are multiples of that risk."""
    e = cfg.exits
    raw = (atr_pct or 0) * e.stop_atr_mult if atr_pct else e.max_stop_pct
    stop = max(e.min_stop_pct, min(e.max_stop_pct, raw))
    return stop, [{"r": t.r, "fraction": t.fraction, "gain_pct": round(t.r * stop, 2), "done": False} for t in e.take_profit]


def evaluate_entry(cfg: Any, snap: TokenSnapshot, score: ScoreResult, sec: SecurityReport, ta: dict[str, Any],
                   sm: dict[str, Any], soc: dict[str, Any], *, held: bool, last_exit_ts: float | None,
                   now_ts: float, ml_prob: float | None = None) -> Decision:
    st = cfg.strategy
    conf: list[str] = []
    block: list[str] = []
    bull = list(ta.get("bullish") or [])[:6]
    bear = list(ta.get("bearish") or [])[:6] + list(sec.warnings[:4])

    b1, s1, b5, s5 = snap.buys("h1"), snap.sells("h1"), snap.buys("m5"), snap.sells("m5")
    v5, v1 = snap.volume.get("m5", 0.0), snap.volume.get("h1", 0.0)
    c5, c1 = snap.price_change.get("m5", 0.0), snap.price_change.get("h1", 0.0)

    if b1 > s1 * 1.15 and (b5 + s5 < 10 or b5 >= s5):
        conf.append(f"More buyers than sellers: {b1} buys vs {s1} sells in the last hour")
    if v1 > 0 and v5 * 12 / v1 >= 1.3:
        conf.append(f"Trading is speeding up ({v5 * 12 / v1:.1f}x the hourly pace)")
    if snap.liquidity_usd >= cfg.filters.min_liquidity_usd * 2 and (sec.facts.get("lp_locked_pct") or 0) >= cfg.security.lp_locked_warn_pct:
        conf.append(f"Plenty of money in the pool and it is locked (${snap.liquidity_usd:,.0f})")
    if c1 > 0 and c5 > 0:
        conf.append(f"Price is rising ({c5:+.1f}% in 5 min, {c1:+.1f}% in 1 hour)")
    t10 = sec.facts.get("top10_pct")
    if t10 is not None and t10 < cfg.security.top10_warn_pct:
        conf.append(f"Coins are spread across many holders (top 10 own {t10:.0f}%)")
    if sm.get("status") != UNAVAILABLE and sm.get("buyers", 0) >= 2 and sm.get("sellers", 0) == 0:
        conf.append(f"{sm['buyers']} proven top traders are buying")
    if soc.get("status") != UNAVAILABLE and (soc.get("ratio") or 0) >= 1.5 and not soc.get("suspicious"):
        conf.append("More people are talking about it on social media")
    if ta.get("breakout"):
        conf.append("Price broke above its recent high with heavy trading")
    if ta.get("available") and ta.get("aligned", 0) >= 2 and ta.get("agg", 0) > 0.2:
        conf.append(f"{ta['aligned']} price charts agree the trend is up")
    if sec.verdict == "PASS":
        conf.append("Passed every scam check")

    stop_pct, tps = plan_stop_and_targets(cfg, ta.get("atr_pct"))
    rr = None
    price, res = ta.get("ref_price"), ta.get("resistance")
    if price and res and res > price:
        rr = ((res - price) / price * 100) / stop_pct
        if ta.get("breakout"):
            rr = None            # price is clearing resistance: the old level no longer caps upside
    if rr is not None and rr >= st.min_reward_risk:
        conf.append(f"Room to rise is {rr:.1f}x bigger than the planned loss limit")

    # ---- blockers: any one stops the trade ----
    if sec.verdict == "REJECT":
        block.extend(sec.critical[:4])
    if score.classification != "strong" or score.total < st.entry_score:
        block.append(f"Score {score.total:.1f} is below the {st.entry_score} needed to buy")
    if score.coverage < cfg.scoring.min_coverage:
        block.append("Too little verified data to trust the score")
    if not ta.get("available") and st.get("require_price_history", True):
        block.append("No reliable price history: the trend can't be confirmed")
    if c1 > st.max_h1_pump_pct:
        block.append(f"Already up {c1:.0f}% in 1h: too late to chase")
    if c5 > st.max_m5_pump_pct:
        block.append(f"Up {c5:.0f}% in 5 minutes: vertical move, likely to snap back")
    if rr is not None and rr < st.min_reward_risk:
        block.append(f"Not enough room to rise: likely gain is only {rr:.1f}x the possible loss (need {st.min_reward_risk}x)")
    if sm.get("status") != UNAVAILABLE and sm.get("sellers", 0) > sm.get("buyers", 0):
        block.append("Proven top traders are selling")
    if held:
        block.append("Already holding this token")
    if last_exit_ts and now_ts - last_exit_ts < st.cooldown_min * 60:
        block.append(f"Cooldown: sold this token {int((now_ts - last_exit_ts) / 60)} min ago")
    if len(conf) < st.min_confirmations:
        block.append(f"Only {len(conf)} good signs agree (need {st.min_confirmations})")
    if ml_prob is not None and st.ml_min_probability > 0 and ml_prob < st.ml_min_probability:
        block.append(f"ML model gives {ml_prob * 100:.0f}% (need {st.ml_min_probability * 100:.0f}%)")

    if sec.verdict == "REJECT":
        action = "REJECT"
    elif not block:
        action = "ENTER"
    elif score.classification in ("strong", "potential"):
        action = "WATCH"
    else:
        action = "REJECT"
    why = (f"Buying: {len(conf)} good signs agree and nothing is against it" if action == "ENTER"
           else f"Not buying: {block[0]}" if block else "Nothing worth buying here")
    return Decision(action=action, confirmations=conf, blockers=block, bullish=bull + conf, bearish=bear,
                    stop_pct=stop_pct, take_profit=tps, reward_risk=rr, rationale=why)


def evaluate_exit(cfg: Any, pos: dict[str, Any], *, price: float, liquidity_usd: float | None, chg_m5: float | None,
                  buys_m5: int, sells_m5: int, now_ts: float, smart_sellers: int = 0,
                  security_critical: list[str] | None = None) -> tuple[list[ExitAction], dict[str, Any]]:
    """Decide what to sell right now. Returns (actions, position field updates).
    `pos` needs: entry_price_sol, stop_price, initial_stop_pct, peak_price, trail_active, tp (list),
    opened_at, entry_liquidity_usd, atr_pct."""
    e = cfg.exits
    upd: dict[str, Any] = {}
    entry = pos["entry_price_sol"]
    gain = (price / entry - 1) * 100
    peak = max(pos.get("peak_price") or entry, price)
    if peak != pos.get("peak_price"):
        upd["peak_price"] = peak
    risk = pos["initial_stop_pct"]

    if security_critical:
        return [ExitAction(1.0, f"Security alert: {security_critical[0]}", "security")], upd
    entry_liq = pos.get("entry_liquidity_usd")
    if liquidity_usd is not None and entry_liq and liquidity_usd < entry_liq * (1 - e.liquidity_drop_exit_pct / 100):
        drop = (1 - liquidity_usd / entry_liq) * 100
        return [ExitAction(1.0, f"Liquidity fell {drop:.0f}% since entry (possible rug in progress)", "liquidity")], upd
    if price <= pos["stop_price"]:
        kind = "trail" if pos.get("trail_active") else "stop"
        label = "Trailing stop" if kind == "trail" else "Stop loss"
        return [ExitAction(1.0, f"{label} hit at {gain:+.1f}%", kind)], upd

    actions: list[ExitAction] = []
    # trailing stop: switch on after +1R, then follow the peak at a volatility-based distance
    if not pos.get("trail_active") and gain >= e.trail_activate_r * risk:
        upd["trail_active"] = 1
    if pos.get("trail_active") or upd.get("trail_active"):
        dist = max(e.trail_min_pct, min(e.trail_max_pct, (pos.get("atr_pct") or 0) * e.trail_atr_mult or e.trail_max_pct))
        new_stop = peak * (1 - dist / 100)
        new_stop = max(new_stop, entry) if gain >= 2 * risk else new_stop   # lock in break-even after +2R
        if new_stop > pos["stop_price"]:
            upd["stop_price"] = new_stop

    tps = [dict(t) for t in pos.get("tp") or []]
    remaining = 1.0
    for i, t in enumerate(tps):
        if not t.get("done") and gain >= t["gain_pct"]:
            # t.fraction is a share of the ORIGINAL position: convert to a share of what's left
            original_left = 1.0 - sum(x["fraction"] for x in tps if x.get("done"))
            frac = min(t["fraction"] / original_left, 1.0) if original_left > 0 else 1.0
            actions.append(ExitAction(frac * remaining, f"Take profit {i + 1}: sold some at {gain:+.1f}%", "tp", i))
            t["done"] = True
            break   # one level per check; the next check handles the next level
    if actions:
        upd["tp"] = tps
        return actions, upd

    if smart_sellers > 0:
        return [ExitAction(1.0, f"{smart_sellers} proven top traders are selling", "smart_money")], upd
    if chg_m5 is not None and chg_m5 <= -e.momentum_m5_drop_pct and sells_m5 >= max(buys_m5, 1) * e.momentum_sell_buy_ratio and (buys_m5 + sells_m5) >= 10:
        return [ExitAction(1.0, f"Momentum reversed: {chg_m5:.0f}% in 5m with {sells_m5} sells vs {buys_m5} buys", "momentum")], upd
    held_min = (now_ts - pos["opened_at"]) / 60
    if held_min >= e.max_hold_min:
        return [ExitAction(1.0, f"Maximum holding time reached ({held_min:.0f} min)", "time")], upd
    return actions, upd
