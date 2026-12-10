"""Plain data types shared by every module (the 'well-defined interfaces')."""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
LAMPORTS = 1_000_000_000

VERIFIED = "verified"        # read directly from a provider and validated
ESTIMATED = "estimated"      # heuristic / derived
UNAVAILABLE = "unavailable"  # no data: never silently treated as good


def now() -> float:
    return time.time()


@dataclass
class TokenSnapshot:
    mint: str
    symbol: str
    name: str
    pair_address: str
    dex_id: str
    price_usd: float
    price_sol: float | None
    liquidity_usd: float
    fdv: float | None
    market_cap: float | None
    pair_created_at: float | None            # unix seconds
    volume: dict[str, float] = field(default_factory=dict)        # m5,h1,h6,h24 (USD)
    txns: dict[str, dict[str, int]] = field(default_factory=dict)  # m5:{buys,sells}...
    price_change: dict[str, float] = field(default_factory=dict)  # percent
    unique: dict[str, dict[str, int]] = field(default_factory=dict)  # h1:{buyers,sellers} if known
    socials: list[dict[str, str]] = field(default_factory=list)
    websites: list[str] = field(default_factory=list)
    boosts_active: int = 0
    image_url: str = ""                      # the coin's profile picture, when the listing has one
    fetched_at: float = field(default_factory=now)
    source: str = "dexscreener"

    def age_min(self, at: float | None = None) -> float | None:
        if not self.pair_created_at:
            return None
        return ((at or now()) - self.pair_created_at) / 60.0

    def data_age_s(self, at: float | None = None) -> float:
        return (at or now()) - self.fetched_at

    def buys(self, w: str) -> int:
        return int(self.txns.get(w, {}).get("buys", 0))

    def sells(self, w: str) -> int:
        return int(self.txns.get(w, {}).get("sells", 0))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SecurityReport:
    mint: str
    verdict: str = "REJECT"                 # PASS | WARN | REJECT
    critical: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)   # check -> verified/estimated/unavailable
    decimals: int | None = None
    scanned_at: float = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CategoryScore:
    name: str
    points: float
    max_points: float
    status: str
    reasons: list[str] = field(default_factory=list)


@dataclass
class ScoreResult:
    total: float
    classification: str            # strong | potential | weak | reject
    coverage: float                # weight points backed by real data
    categories: list[CategoryScore] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def cat(self, name: str) -> CategoryScore | None:
        return next((c for c in self.categories if c.name == name), None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Decision:
    action: str                    # ENTER | WATCH | REJECT
    confirmations: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    bullish: list[str] = field(default_factory=list)
    bearish: list[str] = field(default_factory=list)
    stop_pct: float | None = None
    take_profit: list[dict[str, float]] = field(default_factory=list)
    reward_risk: float | None = None
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Fill:
    ok: bool
    side: str
    mint: str
    sol_amount: float = 0.0        # SOL spent (buy) or received (sell), before fees
    tokens_raw: int = 0
    price_sol: float = 0.0         # SOL per whole token actually achieved
    fee_sol: float = 0.0
    slippage_pct: float = 0.0      # vs reference price; positive = worse than reference
    tx_sig: str = ""
    error: str = ""
    mode: str = "paper"


@dataclass
class ExitAction:
    fraction: float                # share of the REMAINING position to sell
    reason: str
    kind: str                      # stop | trail | tp | momentum | liquidity | time | security | smart_money | emergency | manual
    tp_index: int | None = None
