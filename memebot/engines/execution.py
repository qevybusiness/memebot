"""Trade execution. Two adapters with the same interface:

  PaperExecutor - no money moves. Uses REAL Jupiter quotes for the exact order size, then adds
                  extra slippage, network fees and random failures so results aren't flattering.
  LiveExecutor  - real swaps through Jupiter (order -> sign -> execute). Off unless explicitly enabled.

New chains or DEXes plug in by writing another class with buy()/sell().
"""
from __future__ import annotations

import random
import threading
from typing import Any

from ..http import ProviderError
from ..models import LAMPORTS, SOL_MINT, Fill
from .signer import SignerError


class Guard:
    """Stops the same order being sent twice at once (e.g. two threads, or a retry racing a slow send)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set[tuple[str, str]] = set()

    def acquire(self, mint: str, side: str) -> bool:
        with self._lock:
            if (mint, side) in self._busy:
                return False
            self._busy.add((mint, side))
            return True

    def release(self, mint: str, side: str) -> None:
        with self._lock:
            self._busy.discard((mint, side))


def _int(*candidates: Any) -> int:
    """First usable integer amount. Parsed as int (not float) so large raw token amounts stay exact."""
    for v in candidates:
        if v in (None, ""):
            continue
        try:
            return int(v)
        except (TypeError, ValueError):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                continue
    return 0


def _price(sol: float, tokens_raw: int, decimals: int) -> float:
    return sol / (tokens_raw / 10 ** decimals) if tokens_raw > 0 else 0.0


class BaseExecutor:
    mode = "base"

    def __init__(self, cfg: Any, jupiter: Any):
        self.cfg, self.jupiter, self.guard = cfg, jupiter, Guard()
        self.status = {"last_ok": None, "last_error": None, "orders": 0, "failures": 0}

    def _fees(self, first_buy: bool = False) -> float:
        ex = self.cfg.execution
        return ex.base_fee_sol + ex.priority_fee_sol + (ex.token_account_rent_sol if first_buy else 0.0)

    def _check_buy_price(self, price: float, ref: float) -> str | None:
        """Refuse to buy when the achievable price disagrees with the reference market price."""
        if ref <= 0 or price <= 0:
            return "no reference price"
        dev = (price / ref - 1) * 100
        if dev > self.cfg.risk.max_price_impact_pct:
            return f"price impact {dev:.1f}% exceeds the {self.cfg.risk.max_price_impact_pct}% limit"
        if abs(dev) > self.cfg.filters.max_price_divergence_pct:
            return f"quote differs from market price by {dev:+.1f}%: data sources disagree"
        return None

    def _fail(self, side: str, mint: str, msg: str, fee: float = 0.0) -> Fill:
        self.status["failures"] += 1
        self.status["last_error"] = msg[:160]
        return Fill(ok=False, side=side, mint=mint, error=msg[:200], fee_sol=fee, mode=self.mode)


class PaperExecutor(BaseExecutor):
    mode = "paper"

    def __init__(self, cfg: Any, jupiter: Any, seed: int | None = None):
        super().__init__(cfg, jupiter)
        self.rng = random.Random(seed)

    def buy(self, mint: str, sol_amount: float, ref_price_sol: float, decimals: int) -> Fill:
        if not self.guard.acquire(mint, "buy"):
            return self._fail("buy", mint, "duplicate order blocked")
        try:
            self.status["orders"] += 1
            try:
                q = self.jupiter.quote_buy(mint, sol_amount, self.cfg.risk.max_slippage_bps)
            except ProviderError as e:
                return self._fail("buy", mint, f"no quote: {e}")
            problem = self._check_buy_price(_price(sol_amount, q["out_amount"], decimals), ref_price_sol)
            if problem:
                return self._fail("buy", mint, problem)
            if self.rng.random() < self.cfg.execution.paper_fail_rate:
                return self._fail("buy", mint, "simulated failed transaction (fee still paid)", self._fees())
            tokens = int(q["out_amount"] * (1 - self.cfg.execution.paper_extra_slippage_bps / 10_000))
            price = _price(sol_amount, tokens, decimals)
            self.status["last_ok"] = "buy"
            return Fill(True, "buy", mint, sol_amount, tokens, price, self._fees(first_buy=True),
                        (price / ref_price_sol - 1) * 100, "", "", "paper")
        finally:
            self.guard.release(mint, "buy")

    def sell(self, mint: str, tokens_raw: int, ref_price_sol: float, decimals: int, urgent: bool = False) -> Fill:
        if tokens_raw <= 0:
            return self._fail("sell", mint, "nothing to sell")
        if not self.guard.acquire(mint, "sell"):
            return self._fail("sell", mint, "duplicate order blocked")
        try:
            self.status["orders"] += 1
            try:
                q = self.jupiter.quote_sell(mint, tokens_raw, self.cfg.risk.max_slippage_bps)
            except ProviderError as e:
                return self._fail("sell", mint, f"no quote: {e}")
            if self.rng.random() < self.cfg.execution.paper_fail_rate:
                return self._fail("sell", mint, "simulated failed transaction (fee still paid)", self._fees())
            sol = q["out_amount"] / LAMPORTS * (1 - self.cfg.execution.paper_extra_slippage_bps / 10_000)
            price = _price(sol, tokens_raw, decimals)
            slip = (1 - price / ref_price_sol) * 100 if ref_price_sol > 0 else 0.0
            self.status["last_ok"] = "sell"
            return Fill(True, "sell", mint, sol, tokens_raw, price, self._fees(), slip, "", "", "paper")
        finally:
            self.guard.release(mint, "sell")


class LiveExecutor(BaseExecutor):
    """Real swaps. Flow: balance check -> Jupiter order -> price guard -> sign -> simulate -> execute."""
    mode = "live"

    def __init__(self, cfg: Any, jupiter: Any, rpc: Any, wallet: Any):
        super().__init__(cfg, jupiter)
        self.rpc, self.wallet = rpc, wallet

    def _send(self, side: str, mint: str, order: dict[str, Any]) -> dict[str, Any] | str:
        tx = order.get("transaction")
        if not tx or not order.get("request_id"):
            return f"Jupiter could not build the transaction (code {order.get('error_code')}: {order.get('error_message')})"
        try:
            signed = self.wallet.sign_transaction(tx)
        except SignerError as e:
            return f"signing failed: {e}"
        try:
            ok, err = self.rpc.simulate(signed)
            if not ok:
                return f"simulation failed, not sent: {err}"
        except ProviderError:
            pass  # simulation is a bonus check; Jupiter's execute endpoint also validates
        try:
            res = self.jupiter.execute(signed, order["request_id"])
        except ProviderError as e:
            # Unknown outcome: do NOT blindly retry. The caller re-reads balances next cycle.
            return f"execute call failed, outcome unknown: {e}"
        if res.get("status") != "Success":
            return f"swap failed (code {res.get('code')}): {str(res.get('error'))[:100]}"
        return res

    def buy(self, mint: str, sol_amount: float, ref_price_sol: float, decimals: int) -> Fill:
        if not self.guard.acquire(mint, "buy"):
            return self._fail("buy", mint, "duplicate order blocked")
        try:
            self.status["orders"] += 1
            try:
                if self.rpc.sol_balance(self.wallet.address) < sol_amount + self._fees(True) + 0.01:
                    return self._fail("buy", mint, "not enough SOL in the wallet")
                order = self.jupiter.order(SOL_MINT, mint, int(sol_amount * LAMPORTS), self.cfg.risk.max_slippage_bps,
                                           taker=self.wallet.address)
            except ProviderError as e:
                return self._fail("buy", mint, str(e))
            problem = self._check_buy_price(_price(sol_amount, order["out_amount"], decimals), ref_price_sol)
            if problem:
                return self._fail("buy", mint, problem)
            res = self._send("buy", mint, order)
            if isinstance(res, str):
                return self._fail("buy", mint, res)
            tokens = _int(res.get("outputAmountResult"), res.get("totalOutputAmount"), order["out_amount"])
            spent = _int(res.get("inputAmountResult"), res.get("totalInputAmount"), order["in_amount"]) / LAMPORTS
            price = _price(spent, tokens, decimals)
            self.status["last_ok"] = "buy"
            return Fill(True, "buy", mint, spent, tokens, price, self._fees(True), (price / ref_price_sol - 1) * 100,
                        str(res.get("signature") or ""), "", "live")
        finally:
            self.guard.release(mint, "buy")

    def sell(self, mint: str, tokens_raw: int, ref_price_sol: float, decimals: int, urgent: bool = False) -> Fill:
        if not self.guard.acquire(mint, "sell"):
            return self._fail("sell", mint, "duplicate order blocked")
        try:
            self.status["orders"] += 1
            try:
                have = self.rpc.token_balance_raw(self.wallet.address, mint)   # never sell more than we hold
                amount = min(tokens_raw, have)
                if amount <= 0:
                    return self._fail("sell", mint, "wallet holds none of this token")
                bps = self.cfg.risk.max_slippage_bps
                order = self.jupiter.order(mint, SOL_MINT, amount, min(bps * 3, 1500) if urgent else bps,
                                           taker=self.wallet.address)
            except ProviderError as e:
                return self._fail("sell", mint, str(e))
            res = self._send("sell", mint, order)
            if isinstance(res, str):
                return self._fail("sell", mint, res)
            sol = _int(res.get("outputAmountResult"), res.get("totalOutputAmount"), order["out_amount"]) / LAMPORTS
            sold = _int(res.get("inputAmountResult"), res.get("totalInputAmount"), amount)
            price = _price(sol, sold, decimals)
            self.status["last_ok"] = "sell"
            return Fill(True, "sell", mint, sol, sold, price, self._fees(),
                        (1 - price / ref_price_sol) * 100 if ref_price_sol > 0 else 0.0,
                        str(res.get("signature") or ""), "", "live")
        finally:
            self.guard.release(mint, "sell")
