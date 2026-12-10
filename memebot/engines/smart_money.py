"""Smart-money tracking.

A wallet is "smart" only if its own closed trades prove it: realised profit, win rate and a
minimum number of round trips. Holding a large balance counts for nothing.

Needs a Helius key (wallet history). Without one this module reports itself as unavailable
instead of guessing. Wallet activity is one input to the score, never a copy-trade trigger.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from ..http import ProviderError, fnum
from ..models import LAMPORTS, SOL_MINT, UNAVAILABLE, VERIFIED


POLL_INTERVAL_S = 300      # default gap between wallet look-ups (2 wallets each time)


@dataclass
class WalletTrade:
    sig: str
    wallet: str
    mint: str
    ts: float
    side: str      # buy | sell
    sol: float
    tokens: float


def parse_swaps(wallet: str, txs: list[dict[str, Any]]) -> list[WalletTrade]:
    """Turn Helius enhanced transactions into buys/sells for one wallet.
    A buy is: wallet's SOL went down and exactly one token went up. A sell is the reverse.
    Anything ambiguous (token-to-token swaps, failed transactions) is skipped, not guessed."""
    out: list[WalletTrade] = []
    for tx in txs:
        if tx.get("transactionError"):
            continue
        sig, ts = tx.get("signature"), fnum(tx.get("timestamp"))
        if not sig or not ts:
            continue
        wsol = 0.0
        tokens: dict[str, float] = {}
        for t in tx.get("tokenTransfers") or []:
            if not isinstance(t, dict):
                continue
            amt = fnum(t.get("tokenAmount"), 0.0) or 0.0
            mint = t.get("mint")
            delta = (amt if t.get("toUserAccount") == wallet else 0.0) - (amt if t.get("fromUserAccount") == wallet else 0.0)
            if not mint or delta == 0:
                continue
            if mint == SOL_MINT:
                wsol += delta
            else:
                tokens[mint] = tokens.get(mint, 0.0) + delta
        # The wallet's own SOL balance change is the most reliable figure. Wrapped-SOL transfers
        # usually describe the same money a second time, so they are only used when the native
        # balance barely moved (wallets that keep a permanent wrapped-SOL account).
        native = None
        for a in tx.get("accountData") or []:
            if isinstance(a, dict) and a.get("account") == wallet:
                native = (fnum(a.get("nativeBalanceChange"), 0.0) or 0.0) / LAMPORTS
        if native is None:
            native = 0.0
            for n in tx.get("nativeTransfers") or []:
                if isinstance(n, dict):
                    amt = (fnum(n.get("amount"), 0.0) or 0.0) / LAMPORTS
                    native += (amt if n.get("toUserAccount") == wallet else 0.0) - (amt if n.get("fromUserAccount") == wallet else 0.0)
        sol = native if abs(native) > 0.002 else wsol
        moved = {m: d for m, d in tokens.items() if abs(d) > 0}
        if len(moved) != 1 or abs(sol) < 1e-6:
            continue
        mint, delta = next(iter(moved.items()))
        if delta > 0 and sol < 0:
            out.append(WalletTrade(sig, wallet, mint, ts, "buy", -sol, delta))
        elif delta < 0 and sol > 0:
            out.append(WalletTrade(sig, wallet, mint, ts, "sell", sol, -delta))
    return sorted(out, key=lambda t: t.ts)


def wallet_stats(trades: list[WalletTrade]) -> dict[str, Any]:
    """Realised performance using average cost per token. Only fully or partly SOLD tokens count."""
    book: dict[str, dict[str, float]] = {}
    closed: list[dict[str, float]] = []
    for t in sorted(trades, key=lambda x: x.ts):
        b = book.setdefault(t.mint, {"tokens": 0.0, "cost": 0.0, "first_buy": t.ts, "pnl": 0.0, "sold_cost": 0.0, "last_sell": 0.0})
        if t.side == "buy":
            if b["tokens"] <= 0:
                b["first_buy"] = t.ts
            b["tokens"] += t.tokens
            b["cost"] += t.sol
        elif b["tokens"] > 0:
            frac = min(t.tokens / b["tokens"], 1.0)
            cost_part = b["cost"] * frac
            b["pnl"] += t.sol - cost_part
            b["sold_cost"] += cost_part
            b["tokens"] -= t.tokens * (1 if frac < 1 else b["tokens"] / t.tokens)
            b["cost"] -= cost_part
            b["last_sell"] = t.ts
        # sells with no recorded buy are ignored: we can't know the cost
    for mint, b in book.items():
        if b["sold_cost"] > 0:
            closed.append({"pnl": b["pnl"], "cost": b["sold_cost"], "hold_s": max(b["last_sell"] - b["first_buy"], 0.0)})
    n = len(closed)
    wins = [c for c in closed if c["pnl"] > 0]
    gross_win = sum(c["pnl"] for c in wins)
    gross_loss = -sum(c["pnl"] for c in closed if c["pnl"] <= 0)
    cost = sum(c["cost"] for c in closed)
    return {"closed": n, "win_rate": len(wins) / n if n else 0.0,
            "realised_pnl_sol": sum(c["pnl"] for c in closed), "roi": (sum(c["pnl"] for c in closed) / cost) if cost else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else (float(gross_win > 0) * 10.0),
            "avg_hold_min": (sum(c["hold_s"] for c in closed) / n / 60) if n else 0.0,
            "last_trade": max((t.ts for t in trades), default=0.0)}


def wallet_positions(trades: list[WalletTrade]) -> list[dict[str, Any]]:
    """One row per coin a wallet has traded: what went in, what came out, the result so far.
    Same average-cost bookkeeping as wallet_stats. A sale with no recorded purchase (bought before
    the bot started watching) is shown but given no profit figure: its cost is unknown."""
    book: dict[str, dict[str, Any]] = {}
    for t in sorted(trades, key=lambda x: x.ts):
        b = book.setdefault(t.mint, {"mint": t.mint, "tokens_left": 0.0, "cost_left": 0.0, "bought_sol": 0.0, "sold_sol": 0.0,
                                     "buys": 0, "sells": 0, "realised_sol": 0.0, "sold_cost": 0.0, "unknown_cost_sol": 0.0,
                                     "first_ts": t.ts, "last_ts": t.ts})
        b["last_ts"] = max(b["last_ts"], t.ts)
        if t.side == "buy":
            b["buys"] += 1
            b["bought_sol"] += t.sol
            b["tokens_left"] += t.tokens
            b["cost_left"] += t.sol
        else:
            b["sells"] += 1
            b["sold_sol"] += t.sol
            if b["tokens_left"] > 0:
                frac = min(t.tokens / b["tokens_left"], 1.0)
                part = b["cost_left"] * frac
                b["realised_sol"] += t.sol - part
                b["sold_cost"] += part
                b["cost_left"] -= part
                b["tokens_left"] = 0.0 if frac >= 1 else b["tokens_left"] - t.tokens
            else:
                b["unknown_cost_sol"] += t.sol
    out = []
    for b in book.values():
        dust = b["tokens_left"] <= 0 or b["cost_left"] < 1e-9
        b["status"] = ("unknown" if b["buys"] == 0 else "sold" if dust else "part sold" if b["sells"] else "holding")
        b["realised_pct"] = (b["realised_sol"] / b["sold_cost"] * 100) if b["sold_cost"] > 0 else None
        out.append(b)
    return sorted(out, key=lambda b: -b["last_ts"])


def wallet_score(stats: dict[str, Any], min_closed: int = 10) -> float:
    """0-100 from evidence. Below the minimum number of closed trades the score is 0: not enough proof."""
    n = stats["closed"]
    if n < min_closed or stats["realised_pnl_sol"] <= 0:
        return 0.0
    win = min(max((stats["win_rate"] - 0.35) / 0.35, 0), 1) * 35          # 35% -> 0, 70% -> full
    pf = min(max((min(stats["profit_factor"], 4) - 1) / 3, 0), 1) * 30     # 1.0 -> 0, 4.0 -> full
    roi = min(max(stats["roi"] / 1.0, 0), 1) * 20                         # +100% on closed cost -> full
    sample = min(n / 40, 1) * 15
    return round(win + pf + roi + sample, 1)


class SmartMoneyTracker:
    def __init__(self, cfg: Any, db: Any, helius: Any | None):
        self.cfg, self.db, self.helius = cfg, db, helius
        self._rr = 0
        self._last_poll = 0.0
        for addr in cfg.smart_money.watchlist or []:
            self.add_wallet(addr, "watchlist")

    @property
    def available(self) -> bool:
        return self.helius is not None

    def add_wallet(self, address: str, source: str) -> None:
        if isinstance(address, str) and 32 <= len(address) <= 44:
            self.db.execute("INSERT OR IGNORE INTO wallets(address,label,status,score,source) VALUES(?,?,?,?,?)",
                            (address, "", "candidate", 0.0, source))

    def remove_wallet(self, address: str) -> bool:
        gone = self.db.one("SELECT 1 x FROM wallets WHERE address=?", (address,)) is not None
        self.db.execute("DELETE FROM wallet_trades WHERE wallet=?", (address,))
        self.db.execute("DELETE FROM wallets WHERE address=?", (address,))
        return gone

    def refresh_wallet(self, address: str) -> float | None:
        """Pull recent swaps, store them, recompute the wallet's evidence-based score."""
        if not self.helius:
            return None
        txs = self.helius.transactions(address, limit=100, tx_type="SWAP")
        for t in parse_swaps(address, txs):
            self.db.execute("INSERT OR IGNORE INTO wallet_trades(sig,wallet,mint,ts,side,sol,tokens) VALUES(?,?,?,?,?,?,?)",
                            (t.sig, t.wallet, t.mint, t.ts, t.side, t.sol, t.tokens))
        rows = self.db.query("SELECT * FROM wallet_trades WHERE wallet=? ORDER BY ts", (address,))
        trades = [WalletTrade(r["sig"], r["wallet"], r["mint"], r["ts"], r["side"], r["sol"], r["tokens"]) for r in rows]
        stats = wallet_stats(trades)
        score = wallet_score(stats, self.cfg.smart_money.min_closed_trades)
        status = "tracked" if score >= self.cfg.smart_money.good_wallet_score else "candidate"
        self.db.execute("UPDATE wallets SET score=?, stats_json=?, updated_at=?, status=? WHERE address=?",
                        (score, json.dumps(stats), time.time(), status, address))
        return score

    def poll(self) -> list[str]:
        """Refresh a few wallets per cycle (round robin, oldest first). Returns error strings."""
        errors: list[str] = []
        if not self.helius:
            return errors
        # Each wallet look-up spends Helius allowance, so they are spaced out (smart_money.poll_interval_s).
        # Wallets you follow and proven ones go first once they are 30 minutes stale; then whoever is oldest.
        now = time.time()
        if now - self._last_poll < float(self.cfg.smart_money.get("poll_interval_s", POLL_INTERVAL_S)):
            return errors
        self._last_poll = now
        rows = self.db.query("SELECT address FROM wallets ORDER BY "
                             "CASE WHEN (source='you' OR status='tracked') AND updated_at<? THEN 0 ELSE 1 END, updated_at ASC LIMIT ?",
                             (now - 1800, int(self.cfg.smart_money.wallets_per_cycle)))
        for r in rows:
            try:
                self.refresh_wallet(r["address"])
            except ProviderError as e:
                errors.append(str(e))
                break
        return errors

    def discover_from_winner(self, pool_address: str, limit: int = 100) -> int:
        """Early buyers of a token that went on to perform become CANDIDATES. They only become
        'tracked' if their own trading history later earns the score."""
        if not self.helius:
            return 0
        txs = self.helius.transactions(pool_address, limit=limit, tx_type="SWAP", sort_asc=True)
        added = 0
        for tx in txs:
            payer = tx.get("feePayer")
            if isinstance(payer, str) and not self.db.one("SELECT 1 x FROM wallets WHERE address=?", (payer,)):
                self.add_wallet(payer, "early_buyer")
                added += 1
        return added

    def activity_for(self, mint: str, at: float | None = None) -> dict[str, Any]:
        """Which proven wallets bought or sold this token recently."""
        if not self.helius:
            return {"status": UNAVAILABLE, "reason": "Top-trader tracking is off (needs a free Helius key)",
                    "buyers": 0, "sellers": 0, "wallets": [], "tracked_total": 0}
        good = self.cfg.smart_money.good_wallet_score
        tracked = self.db.one("SELECT COUNT(*) n FROM wallets WHERE score>=?", (good,))["n"]
        if tracked == 0:
            return {"status": UNAVAILABLE, "reason": "No trader has proved themselves good enough to follow yet",
                    "buyers": 0, "sellers": 0, "wallets": [], "tracked_total": 0}
        t = at or time.time()
        since = t - self.cfg.smart_money.lookback_min * 60
        rows = self.db.query(
            "SELECT wt.wallet, wt.side, SUM(wt.sol) sol, MIN(wt.ts) first_ts, w.score FROM wallet_trades wt "
            "JOIN wallets w ON w.address=wt.wallet WHERE wt.mint=? AND wt.ts>=? AND wt.ts<=? AND w.score>=? "
            "GROUP BY wt.wallet, wt.side", (mint, since, t, good))
        net: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = net.setdefault(r["wallet"], {"wallet": r["wallet"], "score": r["score"], "bought": 0.0, "sold": 0.0})
            d["bought" if r["side"] == "buy" else "sold"] += r["sol"]
        buyers = [d for d in net.values() if d["bought"] > d["sold"]]
        sellers = [d for d in net.values() if d["sold"] > 0 and d["sold"] >= d["bought"]]
        return {"status": VERIFIED, "buyers": len(buyers), "sellers": len(sellers), "tracked_total": tracked,
                "wallets": sorted(net.values(), key=lambda d: -d["score"])[:10], "reason": ""}
