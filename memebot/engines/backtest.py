"""Backtester: replays what the bot itself recorded.

Why recorded data rather than downloaded charts: public price history only exists for tokens that
survived, which makes every strategy look better than it is. The bot instead records every token it
scores, including the ones that later die, and this replays that record in time order.

Safeguards:
  * no look-ahead   - a decision at time T fills at the NEXT recorded price after T
  * costs           - network fees, extra slippage, and price impact that grows with order size
  * failed trades   - a share of orders randomly fail, as they do on-chain
  * missed trades   - if no price arrives soon after the signal, the trade is skipped
  * dead tokens     - a held token whose data disappears is written off at zero

Run:  python -m memebot.engines.backtest            (current settings)
      python -m memebot.engines.backtest --compare  (several entry-score thresholds side by side)
"""
from __future__ import annotations

import argparse
import copy
import json
import random
from typing import Any

from .strategy import evaluate_exit, plan_stop_and_targets

VANISH_S = 45 * 60       # held token with no data for this long is treated as dead
MAX_FILL_DELAY_S = 300


def _impact(size_usd: float, liquidity_usd: float) -> float:
    """Constant-product pool: buying `size` moves the price by about size / (half the pool + size)."""
    return size_usd / (liquidity_usd / 2 + size_usd) if liquidity_usd > 0 else 1.0


def run_backtest(cfg: Any, db: Any, start: float | None = None, end: float | None = None, seed: int = 0) -> dict[str, Any]:
    rng = random.Random(seed)
    st, rk, ex = cfg.strategy, cfg.risk, cfg.execution
    q = "SELECT id, mint, symbol, ts, total_score, classification, decision_json, features_json, security_json FROM evaluations WHERE 1=1"
    args: list[Any] = []
    if start:
        q += " AND ts>=?"
        args.append(start)
    if end:
        q += " AND ts<=?"
        args.append(end)
    evals = db.query(q + " ORDER BY ts", args)
    mints = sorted({e["mint"] for e in evals})
    events: list[tuple[float, int, dict[str, Any]]] = [(e["ts"], 0, e) for e in evals]
    for i in range(0, len(mints), 400):
        chunk = mints[i:i + 400]
        rows = db.query(f"SELECT * FROM snapshots WHERE mint IN ({','.join('?' * len(chunk))}) ORDER BY ts", chunk)
        events.extend((r["ts"], 1, r) for r in rows if r["price_sol"] and r["price_usd"])
    events.sort(key=lambda t: (t[0], t[1]))

    cash = start_cash = float(cfg.capital.starting_sol)
    positions: dict[str, dict[str, Any]] = {}
    pending: dict[str, dict[str, Any]] = {}
    last_exit: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    skipped = {"no_price_after_signal": 0, "failed_tx": 0, "risk_limits": 0, "price_impact": 0}
    curve: list[tuple[float, float]] = []
    day_anchor: tuple[int, float] | None = None
    fee = ex.base_fee_sol + ex.priority_fee_sol
    slip = ex.paper_extra_slippage_bps / 10_000

    def equity() -> float:
        return cash + sum(p["tokens"] * p["last"] for p in positions.values())

    def close(p: dict[str, Any], frac: float, price: float, liq: float, sol_usd: float, reason: str, ts: float) -> None:
        nonlocal cash
        tokens = p["tokens"] * frac
        gross = tokens * price
        if price > 0:
            gross *= (1 - _impact(gross * sol_usd, liq)) * (1 - slip)
        cash += gross - fee
        p["tokens"] -= tokens
        p["proceeds"] += gross - fee
        if p["tokens"] <= p["tokens0"] * 1e-9:
            pnl = p["proceeds"] - p["cost"]
            trades.append({"mint": p["mint"], "symbol": p["symbol"], "opened": p["opened_at"], "closed": ts,
                           "pnl_sol": pnl, "ret_pct": pnl / p["cost"] * 100, "reason": reason, "score": p["score"]})
            last_exit[p["mint"]] = ts
            positions.pop(p["mint"], None)

    for ts, kind, row in events:
        # write off held tokens whose data stream died
        for p in [p for p in positions.values() if ts - p["seen"] > VANISH_S]:
            close(p, 1.0, 0.0, 0.0, 1.0, "token data vanished: assumed worthless", p["seen"] + VANISH_S)
        for m in [m for m, pe in pending.items() if ts - pe["ts"] > MAX_FILL_DELAY_S]:
            pending.pop(m)
            skipped["no_price_after_signal"] += 1

        if kind == 0:  # ---- a scoring decision ----
            f = json.loads(row["features_json"] or "{}")
            sec = json.loads(row["security_json"] or "{}")
            m = row["mint"]
            if (sec.get("verdict") == "REJECT" or row["classification"] != "strong" or row["total_score"] < st.entry_score
                    or f.get("confirmations", 0) < st.min_confirmations or f.get("atr_pct", -1) <= 0
                    or f.get("chg_h1", 0) > st.max_h1_pump_pct or f.get("chg_m5", 0) > st.max_m5_pump_pct
                    or m in positions or m in pending
                    or (m in last_exit and ts - last_exit[m] < st.cooldown_min * 60)):
                continue
            pending[m] = {"ts": ts, "atr_pct": f.get("atr_pct"), "score": row["total_score"], "symbol": row["symbol"]}
            continue

        m, price, liq = row["mint"], row["price_sol"], row["liquidity_usd"] or 0.0
        sol_usd = row["price_usd"] / price
        if m in pending:  # ---- fill the entry at the first price AFTER the signal ----
            pe = pending.pop(m)
            eq = equity()
            day = int(ts // 86400)
            if day_anchor is None or day_anchor[0] != day:
                day_anchor = (day, eq)
            stop_pct, tps = plan_stop_and_targets(cfg, pe["atr_pct"])
            size = min(eq * (rk.risk_per_trade_pct / 100) / (stop_pct / 100), eq * rk.max_position_pct / 100,
                       max(eq * rk.max_exposure_pct / 100 - sum(p["tokens"] * p["last"] for p in positions.values()), 0),
                       (liq * rk.max_pool_share_pct / 100) / sol_usd, max(cash - 0.02, 0))
            if (len(positions) >= rk.max_positions or size < rk.min_position_sol
                    or (eq / day_anchor[1] - 1) * 100 <= -rk.max_daily_loss_pct):
                skipped["risk_limits"] += 1
            elif _impact(size * sol_usd, liq) * 100 > rk.max_price_impact_pct:
                skipped["price_impact"] += 1
            elif rng.random() < ex.paper_fail_rate:
                cash -= fee
                skipped["failed_tx"] += 1
            else:
                fill = price * (1 + _impact(size * sol_usd, liq)) * (1 + slip)
                cash -= size + fee + ex.token_account_rent_sol
                positions[m] = {"mint": m, "symbol": pe["symbol"], "tokens": size / fill, "tokens0": size / fill,
                                "cost": size + fee + ex.token_account_rent_sol, "proceeds": 0.0, "last": price, "seen": ts,
                                "score": pe["score"], "entry_price_sol": fill, "stop_price": fill * (1 - stop_pct / 100),
                                "initial_stop_pct": stop_pct, "peak_price": fill, "trail_active": 0, "tp": tps,
                                "opened_at": ts, "entry_liquidity_usd": liq, "atr_pct": pe["atr_pct"]}
        elif m in positions:  # ---- manage an open position ----
            p = positions[m]
            p["last"], p["seen"] = price, ts
            actions, upd = evaluate_exit(cfg, p, price=price, liquidity_usd=liq, chg_m5=row["chg_m5"],
                                         buys_m5=row["buys_m5"] or 0, sells_m5=row["sells_m5"] or 0, now_ts=ts)
            p.update(upd)
            for a in actions:
                if rng.random() < ex.paper_fail_rate:
                    cash -= fee             # failed sell: pay the fee, try again at the next price
                    if a.kind == "tp" and a.tp_index is not None:
                        p["tp"][a.tp_index]["done"] = False
                    continue
                close(p, a.fraction, price, liq, sol_usd, a.reason, ts)
        if not curve or ts - curve[-1][0] >= 300:
            curve.append((ts, equity()))

    # The recording as a whole may run on after a held token's own data stops: that token is dead too.
    data_end = (db.one("SELECT MAX(ts) t FROM snapshots") or {}).get("t") or (events[-1][0] if events else 0.0)
    if end:
        data_end = min(data_end, end)
    for p in [p for p in positions.values() if data_end - p["seen"] > VANISH_S]:
        close(p, 1.0, 0.0, 0.0, 1.0, "token data vanished: assumed worthless", p["seen"] + VANISH_S)
    open_at_end = len(positions)
    for p in list(positions.values()):   # mark what is left at its last seen price
        close(p, 1.0, p["last"], p["entry_liquidity_usd"], 1.0, "still open at end of data", p["seen"])
    curve.append((events[-1][0] if events else 0.0, cash))

    wins = [t for t in trades if t["pnl_sol"] > 0]
    losses = [t for t in trades if t["pnl_sol"] <= 0]
    peak, max_dd = start_cash, 0.0
    for _, v in curve:
        peak = max(peak, v)
        max_dd = min(max_dd, (v / peak - 1) * 100)
    gw, gl = sum(t["pnl_sol"] for t in wins), -sum(t["pnl_sol"] for t in losses)
    return {"evaluations": len(evals), "trades": len(trades), "wins": len(wins), "losses": len(losses),
            "win_rate": len(wins) / len(trades) if trades else None,
            "total_return_pct": (cash / start_cash - 1) * 100, "final_sol": cash, "max_drawdown_pct": max_dd,
            "profit_factor": (gw / gl) if gl > 0 else None,
            "avg_win_pct": sum(t["ret_pct"] for t in wins) / len(wins) if wins else None,
            "avg_loss_pct": sum(t["ret_pct"] for t in losses) / len(losses) if losses else None,
            "worthless": sum(1 for t in trades if "worthless" in t["reason"]), "open_at_end": open_at_end,
            "skipped": skipped, "curve": curve[-500:], "trade_list": trades[-200:],
            "period": [events[0][0], events[-1][0]] if events else None,
            "warning": None if len(trades) >= 30 else "Fewer than 30 trades: far too few to draw conclusions."}


def compare(cfg: Any, db: Any, scores: list[float]) -> list[dict[str, Any]]:
    out = []
    for s in scores:
        c = copy.deepcopy(cfg)
        c["strategy"]["entry_score"] = s
        r = run_backtest(c, db)
        out.append({"entry_score": s, **{k: r[k] for k in ("trades", "win_rate", "total_return_pct", "max_drawdown_pct", "profit_factor", "worthless")}})
    return out


def main() -> None:
    from ..config import load
    from ..db import Database

    ap = argparse.ArgumentParser(description="Replay recorded market data through the strategy.")
    ap.add_argument("--compare", action="store_true", help="compare several entry-score thresholds")
    a = ap.parse_args()
    cfg, _ = load()
    db = Database(cfg.database)
    if a.compare:
        print(f"{'score':>6} {'trades':>7} {'win%':>6} {'return%':>9} {'maxDD%':>8} {'PF':>6} {'dead':>5}")
        for r in compare(cfg, db, [70, 75, 80, 85, 90]):
            wr = f"{r['win_rate'] * 100:.0f}" if r["win_rate"] is not None else "-"
            pf = f"{r['profit_factor']:.2f}" if r["profit_factor"] else "-"
            print(f"{r['entry_score']:>6} {r['trades']:>7} {wr:>6} {r['total_return_pct']:>9.2f} {r['max_drawdown_pct']:>8.2f} {pf:>6} {r['worthless']:>5}")
        return
    r = run_backtest(cfg, db)
    for k in ("evaluations", "trades", "wins", "losses", "win_rate", "total_return_pct", "max_drawdown_pct",
              "profit_factor", "avg_win_pct", "avg_loss_pct", "worthless", "open_at_end", "skipped", "warning"):
        print(f"{k:>20}: {r[k]}")


if __name__ == "__main__":
    main()
