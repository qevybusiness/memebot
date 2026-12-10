"""New coins straight from the blockchain: pump.fun "graduations".

A pump.fun coin starts on a bonding curve with almost no money behind it (about one new coin a
second, nearly all worthless). When enough people have bought, it "graduates": its money is moved
into a normal trading pool. That moment is public on the Solana blockchain, and it is the first
point at which the coin is worth a look.

Every graduation transaction involves one fixed pump.fun account, so two ordinary RPC calls find
them: list that account's recent transactions, then read each new one to see which coin it was.
This works on any Solana RPC. With a Helius key the bot uses its own private allowance, so it no
longer matters that a shared hosting address gets refused by the public coin lists.

Shapes checked against live mainnet data (getSignaturesForAddress + getTransaction, jsonParsed).
"""
from __future__ import annotations

from collections import deque
from typing import Any

from ..http import HttpClient, ProviderError
from .chain import SolanaRPC

PUMP_MIGRATION_ACCOUNT = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"
WSOL = "So11111111111111111111111111111111111111112"
PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
MAX_TX_VERSION = 1


def parse_graduation(tx: Any) -> dict[str, Any] | None:
    """The coin that graduated in this transaction, or None if it is not a successful graduation."""
    try:
        meta = tx["meta"]
        if meta.get("err") is not None:
            return None
        logs = meta.get("logMessages") or []
        if not any(isinstance(l, str) and "Instruction: Migrate" in l for l in logs):
            return None
        mints = {b["mint"] for b in (meta.get("postTokenBalances") or []) if isinstance(b, dict) and isinstance(b.get("mint"), str)}
        mints.discard(WSOL)
        if len(mints) != 1:           # a graduation moves exactly one coin (plus SOL): anything else is not one
            return None
        mint = mints.pop()
        if not 32 <= len(mint) <= 44:
            return None
        return {"mint": mint, "ts": float(tx.get("blockTime") or 0) or None}
    except (KeyError, TypeError, AttributeError):
        return None


class GraduationFeed:
    def __init__(self, url: str = "", client: HttpClient | None = None, first_look: int = 10, per_poll: int = 10):
        url = url or PUBLIC_RPC
        self.dedicated = url != PUBLIC_RPC              # False = public RPC: fine at home, often refused on shared hosting
        self.http = client or HttpClient("launches", url, rate_per_min=40, retries=1, cooldown_429=20, fail_fast=True)
        self.rpc = SolanaRPC(url, self.http)
        self.first_look, self.per_poll = first_look, per_poll
        self._last_sig: str | None = None
        self._stuck: tuple[str | None, int] = (None, 0)
        self._recent: deque[str] = deque(maxlen=500)    # a coin can show up in two transactions: count it once
        self.found = 0

    def poll(self) -> list[dict[str, Any]]:
        """Coins that graduated since the last call (oldest first). Never raises for a bad response;
        raises ProviderError only when the RPC itself cannot be reached."""
        opts: dict[str, Any] = {"limit": 25}
        if self._last_sig:
            opts["until"] = self._last_sig
        sigs = self.rpc.call("getSignaturesForAddress", [PUMP_MIGRATION_ACCOUNT, opts])
        if not isinstance(sigs, list) or not sigs:
            return []
        good = [s["signature"] for s in sigs if isinstance(s, dict) and isinstance(s.get("signature"), str) and not s.get("err")]
        todo = good[: self.per_poll if self._last_sig else self.first_look]      # newest first; in a burst keep the newest
        newest = sigs[0].get("signature") if isinstance(sigs[0], dict) else None
        out: list[dict[str, Any]] = []
        done_all = True
        for sig in reversed(todo):
            try:
                # Graduations come in more than one transaction format ("version"). Seen live: 0 and 1.
                tx = self.rpc.call("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": MAX_TX_VERSION}])
            except ProviderError:
                # Could be a passing network problem, so try this one again next time, but never
                # let one unreadable transaction block the feed for good.
                self._stuck = (sig, self._stuck[1] + 1) if self._stuck[0] == sig else (sig, 1)
                if self._stuck[1] < 3:
                    done_all = False
                    break
                self._last_sig = sig
                continue
            g = parse_graduation(tx)
            if g and g["mint"] not in self._recent:
                self._recent.append(g["mint"])
                out.append(g)
            self._last_sig = sig
        if done_all and isinstance(newest, str):
            self._last_sig = newest
        self.found += len(out)
        return out
