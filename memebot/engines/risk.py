"""Portfolio bookkeeping and risk limits. Capital protection comes before everything else:
the risk manager can veto any trade, and position sizes never grow after losses."""
from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any

from ..models import Fill


class Portfolio:
    def __init__(self, cfg: Any, db: Any, mode: str):
        self.cfg, self.db, self.mode = cfg, db, mode
        if db.get_setting(f"cash_sol_{mode}") is None:
            db.set_setting(f"cash_sol_{mode}", float(cfg.capital.starting_sol) if mode == "paper" else 0.0)
            db.set_setting(f"start_sol_{mode}", float(cfg.capital.starting_sol) if mode == "paper" else 0.0)

    # ---- cash ----
    @property
    def cash(self) -> float:
        return float(self.db.get_setting(f"cash_sol_{self.mode}", 0.0))

    def _add_cash(self, delta: float) -> None:
        self.db.set_setting(f"cash_sol_{self.mode}", self.cash + delta)

    def sync_cash(self, sol: float) -> None:
        """Live mode: the wallet balance is the truth."""
        self.db.set_setting(f"cash_sol_{self.mode}", float(sol))
        if not self.db.get_setting(f"start_sol_{self.mode}"):
            self.db.set_setting(f"start_sol_{self.mode}", float(sol))

    @property
    def starting(self) -> float:
        return float(self.db.get_setting(f"start_sol_{self.mode}", 0.0))

    def charge_fee(self, fee: float) -> None:
        self._add_cash(-fee)

    # ---- positions ----
    def open_positions(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM positions WHERE status IN ('open','stuck') AND mode=? ORDER BY opened_at", (self.mode,))
        for r in rows:
            r["tp"] = json.loads(r["tp_json"] or "[]")
            r["tokens_raw"] = int(r["tokens_raw"])
            r["tokens_remaining_raw"] = int(r["tokens_remaining_raw"])
        return rows

    def holds(self, mint: str) -> bool:
        return self.db.one("SELECT 1 x FROM positions WHERE mint=? AND status IN ('open','stuck') AND mode=?", (mint, self.mode)) is not None

    def last_exit(self, mint: str) -> float | None:
        r = self.db.one("SELECT MAX(closed_at) t FROM positions WHERE mint=? AND mode=?", (mint, self.mode))
        return r["t"] if r else None

    def open(self, fill: Fill, *, symbol: str, decimals: int, stop_pct: float, tps: list[dict], liquidity_usd: float,
             atr_pct: float | None, evaluation_id: int | None, strategy: str, reason: str, key: str) -> int:
        self._add_cash(-(fill.sol_amount + fill.fee_sol))
        pid = self.db.insert("positions", {
            "mint": fill.mint, "symbol": symbol, "status": "open", "mode": self.mode, "opened_at": time.time(),
            "entry_price_sol": fill.price_sol, "decimals": decimals, "tokens_raw": str(fill.tokens_raw),
            "tokens_remaining_raw": str(fill.tokens_raw), "cost_sol": fill.sol_amount, "fees_sol": fill.fee_sol,
            "stop_price": fill.price_sol * (1 - stop_pct / 100), "initial_stop_pct": stop_pct, "peak_price": fill.price_sol,
            "tp_json": json.dumps(tps), "entry_liquidity_usd": liquidity_usd, "last_price_sol": fill.price_sol,
            "last_seen": time.time(), "evaluation_id": evaluation_id, "strategy": strategy, "entry_reason": reason,
            "atr_pct": atr_pct})
        self._trade(pid, fill, symbol, reason, None, key)
        return pid

    def _trade(self, pid: int, fill: Fill, symbol: str, reason: str, pnl: float | None, key: str) -> None:
        self.db.insert("trades", {"position_id": pid, "mint": fill.mint, "symbol": symbol, "ts": time.time(),
                                  "side": fill.side, "sol_amount": fill.sol_amount, "tokens_raw": str(fill.tokens_raw),
                                  "price_sol": fill.price_sol, "fee_sol": fill.fee_sol, "slippage_pct": fill.slippage_pct,
                                  "tx_sig": fill.tx_sig, "reason": reason, "mode": fill.mode, "pnl_sol": pnl,
                                  "idempotency_key": key})

    def apply_sell(self, pos: dict[str, Any], fill: Fill, reason: str, key: str) -> tuple[bool, float]:
        """Record a sell. Returns (position_closed, pnl_of_this_sale_in_SOL)."""
        sold = min(fill.tokens_raw, pos["tokens_remaining_raw"])
        cost_share = pos["cost_sol"] * sold / pos["tokens_raw"]
        pnl = fill.sol_amount - fill.fee_sol - cost_share
        self._add_cash(fill.sol_amount - fill.fee_sol)
        remaining = pos["tokens_remaining_raw"] - sold
        closed = remaining <= 0
        upd = {"tokens_remaining_raw": str(max(remaining, 0)), "proceeds_sol": pos["proceeds_sol"] + fill.sol_amount,
               "fees_sol": pos["fees_sol"] + fill.fee_sol, "realised_pnl_sol": pos["realised_pnl_sol"] + pnl,
               "last_price_sol": fill.price_sol}
        if closed:
            upd.update(status="closed", closed_at=time.time(), exit_reason=reason)
            # entry fee belongs to the trade's final result
            upd["realised_pnl_sol"] = upd["realised_pnl_sol"] - self._entry_fee(pos["id"])
        self.db.update("positions", pos["id"], upd)
        self._trade(pos["id"], fill, pos["symbol"], reason, pnl, key)
        return closed, pnl

    def _entry_fee(self, pid: int) -> float:
        r = self.db.one("SELECT fee_sol FROM trades WHERE position_id=? AND side='buy' ORDER BY id LIMIT 1", (pid,))
        return float(r["fee_sol"]) if r else 0.0

    def write_off(self, pos: dict[str, Any], reason: str) -> None:
        """Token can't be sold (dead pool / rug). Value it at zero and keep trying in the background."""
        self.db.update("positions", pos["id"], {"status": "stuck", "last_price_sol": 0.0, "exit_reason": reason})

    def mark(self, pid: int, price: float, extra: dict[str, Any] | None = None) -> None:
        self.db.update("positions", pid, {"last_price_sol": price, "last_seen": time.time(), **(extra or {})})

    # ---- valuation ----
    def invested(self) -> float:
        return sum(p["tokens_remaining_raw"] / 10 ** p["decimals"] * (p["last_price_sol"] or 0.0) for p in self.open_positions())

    def equity(self) -> float:
        return self.cash + self.invested()

    def record_equity(self, sol_usd: float | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO equity(ts,equity_sol,cash_sol,sol_usd) VALUES(?,?,?,?)",
                        (time.time(), self.equity(), self.cash, sol_usd))

    def stats(self) -> dict[str, Any]:
        closed = self.db.query("SELECT realised_pnl_sol p FROM positions WHERE status='closed' AND mode=?", (self.mode,))
        wins = [c for c in closed if c["p"] > 0]
        realised = self.db.one("SELECT COALESCE(SUM(realised_pnl_sol),0) s FROM positions WHERE mode=?", (self.mode,))["s"]
        unreal = 0.0
        for p in self.open_positions():
            cost_left = p["cost_sol"] * p["tokens_remaining_raw"] / p["tokens_raw"]
            unreal += p["tokens_remaining_raw"] / 10 ** p["decimals"] * (p["last_price_sol"] or 0.0) - cost_left
        n_trades = self.db.one("SELECT COUNT(*) n FROM trades WHERE mode=?", (self.mode,))["n"]
        return {"closed_positions": len(closed), "win_rate": (len(wins) / len(closed)) if closed else None,
                "realised_pnl_sol": realised, "unrealised_pnl_sol": unreal, "total_trades": n_trades}


class RiskManager:
    def __init__(self, cfg: Any, db: Any, portfolio: Portfolio):
        self.cfg, self.db, self.pf = cfg, db, portfolio

    # ---- emergency stop (survives restarts) ----
    def kill(self, reason: str) -> None:
        self.db.set_setting("kill_switch", {"active": True, "reason": reason, "ts": time.time()})
        self.db.alert("critical", "kill_switch", f"EMERGENCY STOP: {reason}")

    def resume(self) -> None:
        self.db.set_setting("kill_switch", {"active": False, "reason": "", "ts": time.time()})
        self.db.set_setting("loss_pause_until", 0)
        self.db.set_setting("consecutive_losses", 0)

    @property
    def killed(self) -> bool:
        return bool((self.db.get_setting("kill_switch") or {}).get("active"))

    # ---- rolling reference points ----
    def _anchors(self, equity: float, now: float) -> tuple[float, float]:
        d = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        day_key, week_key = d.strftime("%Y-%m-%d"), "%d-W%02d" % d.isocalendar()[:2]
        day = self.db.get_setting(f"day_anchor_{self.pf.mode}")
        if not day or day["key"] != day_key:
            day = {"key": day_key, "equity": equity}
            self.db.set_setting(f"day_anchor_{self.pf.mode}", day)
        week = self.db.get_setting(f"week_anchor_{self.pf.mode}")
        if not week or week["key"] != week_key:
            week = {"key": week_key, "peak": equity}
        if equity > week["peak"]:
            week["peak"] = equity
        self.db.set_setting(f"week_anchor_{self.pf.mode}", week)
        return day["equity"], week["peak"]

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = now or time.time()
        eq = self.pf.equity()
        day_start, week_peak = self._anchors(eq, now)
        r = self.cfg.risk
        day_pct = (eq / day_start - 1) * 100 if day_start > 0 else 0.0
        week_dd = (eq / week_peak - 1) * 100 if week_peak > 0 else 0.0
        reasons: list[str] = []
        if self.killed:
            reasons.append("Buying has been stopped by you")
        if day_pct <= -r.max_daily_loss_pct:
            reasons.append(f"Daily loss limit hit ({day_pct:.1f}% today, limit -{r.max_daily_loss_pct}%)")
        if week_dd <= -r.max_weekly_drawdown_pct:
            reasons.append(f"Weekly drawdown limit hit ({week_dd:.1f}%, limit -{r.max_weekly_drawdown_pct}%)")
        pause = float(self.db.get_setting("loss_pause_until", 0) or 0)
        if now < pause:
            reasons.append(f"Paused after {r.max_consecutive_losses} losses in a row ({(pause - now) / 3600:.1f}h left)")
        open_pos = self.pf.open_positions()
        if len(open_pos) >= r.max_positions:
            reasons.append(f"Maximum of {r.max_positions} open positions reached")
        exposure = self.pf.invested()
        if eq > 0 and exposure / eq * 100 >= r.max_exposure_pct:
            reasons.append(f"Portfolio exposure limit reached ({exposure / eq * 100:.0f}%)")
        return {"can_open": not reasons, "reasons": reasons, "equity": eq, "day_pct": day_pct, "week_dd_pct": week_dd,
                "exposure_sol": exposure, "open_positions": len(open_pos),
                "consecutive_losses": int(self.db.get_setting("consecutive_losses", 0) or 0)}

    def size(self, stop_pct: float, liquidity_usd: float, sol_usd: float) -> tuple[float, list[str]]:
        """Risk-based size: lose at most risk_per_trade_pct of equity if the stop is hit, then apply
        every cap. Returns (SOL amount, notes). 0 means 'do not trade'."""
        r = self.cfg.risk
        eq, cash = self.pf.equity(), self.pf.cash
        notes: list[str] = []
        risk_pct = r.risk_per_trade_pct
        losses = int(self.db.get_setting("consecutive_losses", 0) or 0)
        if losses >= 2:
            risk_pct /= 2      # shrink after losses; never grow
            notes.append(f"Risk halved after {losses} consecutive losses")
        size = eq * (risk_pct / 100) / (stop_pct / 100)
        caps = {"max position size": eq * r.max_position_pct / 100,
                "exposure limit": max(eq * r.max_exposure_pct / 100 - self.pf.invested(), 0.0),
                "pool share limit": (liquidity_usd * r.max_pool_share_pct / 100) / sol_usd if sol_usd > 0 else 0.0,
                "available cash": max(cash - 0.02, 0.0)}   # keep a little SOL for fees
        for name, cap in caps.items():
            if size > cap:
                size = cap
                notes.append(f"Capped by {name}")
        if size < r.min_position_sol:
            return 0.0, notes + [f"Size {size:.3f} SOL is below the minimum of {r.min_position_sol}"]
        return round(size, 4), notes

    def on_close(self, pnl_sol: float, now: float | None = None) -> None:
        now = now or time.time()
        n = 0 if pnl_sol > 0 else int(self.db.get_setting("consecutive_losses", 0) or 0) + 1
        self.db.set_setting("consecutive_losses", n)
        if n >= self.cfg.risk.max_consecutive_losses:
            self.db.set_setting("loss_pause_until", now + self.cfg.risk.loss_pause_hours * 3600)
            self.db.set_setting("consecutive_losses", 0)
            self.db.alert("warning", "risk", f"{n} losses in a row: new entries paused for {self.cfg.risk.loss_pause_hours}h")
