"""A small simulated market for tests.

IMPORTANT: everything in here is SYNTHETIC test data. It exists only so the tests can run offline
and repeatably. Responses are shaped like the real APIs' documented responses so the real provider
parsers are exercised, but none of the numbers are market data and none of this code ships in the
running bot.
"""
from __future__ import annotations

import math
import random
import zlib
import time
from typing import Any

from memebot.config import Cfg, Secrets, load
from memebot.db import Database
from memebot.http import HttpClient
from memebot.models import LAMPORTS, SOL_MINT, USDC_MINT
from memebot.notify import Notifier
from memebot.orchestrator import Engine
from memebot.providers.chain import Helius, Jupiter, RugCheck, SolanaRPC
from memebot.providers.dexscreener import DexScreener
from memebot.providers.geckoterminal import GeckoTerminal
from memebot.providers.launches import GraduationFeed

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def mint_name(i: int) -> str:
    return ("Mint%040d" % i)[:44]


class Token:
    def __init__(self, i: int, **kw: Any):
        self.mint = mint_name(i)
        self.pool = ("Pool%040d" % i)[:44]
        self.symbol = kw.get("symbol", f"TST{i}")
        self.price_usd = kw.get("price_usd", 0.002)
        self.liquidity = kw.get("liquidity", 150_000.0)
        self.mcap = kw.get("mcap", 1_200_000.0)
        self.age_min = kw.get("age_min", 180.0)
        self.vol = kw.get("vol", {"m5": 30_000.0, "h1": 200_000.0, "h6": 600_000.0, "h24": 900_000.0})
        self.txns = kw.get("txns", {"m5": (60, 35), "h1": (600, 400), "h6": (2000, 1500), "h24": (3000, 2400)})
        self.chg = kw.get("chg", {"m5": 4.0, "h1": 18.0, "h6": 40.0, "h24": 60.0})
        self.decimals = 6
        self.mint_authority = kw.get("mint_authority")
        self.freeze_authority = kw.get("freeze_authority")
        self.chain_mint_authority = kw.get("chain_mint_authority", self.mint_authority)
        self.top_pcts = kw.get("top_pcts", [4.0, 3.0, 2.5, 2.0, 1.5, 1.5, 1.0, 1.0, 1.0, 0.5])
        self.lp_locked = kw.get("lp_locked", 100.0)
        self.honeypot = kw.get("honeypot", False)
        self.sell_tax = kw.get("sell_tax", 0.0)
        self.risks = kw.get("risks", [])
        self.holders = kw.get("holders", 2500)
        self.trend = kw.get("trend", "up")
        self.trades = kw.get("trades")          # None = ordinary, varied trades
        self.no_report = kw.get("no_report", False)
        self.listed = True


class World:
    """Routes fake HTTP calls to deterministic answers computed from the token table."""

    def __init__(self) -> None:
        self.sol_usd = 150.0
        self.tokens: dict[str, Token] = {}
        self.calls: list[str] = []
        self.fail_hosts: set[str] = set()
        self.telegram: list[dict[str, Any]] = []
        self.helius_txs: dict[str, list[dict[str, Any]]] = {}

    def add(self, i: int, **kw: Any) -> Token:
        t = Token(i, **kw)
        self.tokens[t.mint] = t
        return t

    # ---- response builders ----
    def _pair(self, t: Token) -> dict[str, Any]:
        return {"chainId": "solana", "dexId": "raydium", "pairAddress": t.pool,
                "baseToken": {"address": t.mint, "name": f"Test {t.symbol}", "symbol": t.symbol},
                "quoteToken": {"address": SOL_MINT, "name": "Wrapped SOL", "symbol": "SOL"},
                "priceNative": f"{t.price_usd / self.sol_usd:.12f}", "priceUsd": f"{t.price_usd:.10f}",
                "txns": {w: {"buys": b, "sells": s} for w, (b, s) in t.txns.items()}, "volume": dict(t.vol),
                "priceChange": dict(t.chg), "liquidity": {"usd": t.liquidity, "base": 1, "quote": 1},
                "fdv": t.mcap, "marketCap": t.mcap, "pairCreatedAt": int((time.time() - t.age_min * 60) * 1000),
                "info": {"socials": [{"type": "twitter", "url": "https://x.com/test"}], "websites": [{"url": "https://t.est"}]}}

    def _sol_pair(self) -> dict[str, Any]:
        return {"chainId": "solana", "dexId": "orca", "pairAddress": "SolUsdcPool",
                "baseToken": {"address": SOL_MINT, "name": "Wrapped SOL", "symbol": "SOL"},
                "quoteToken": {"address": USDC_MINT, "name": "USD Coin", "symbol": "USDC"},
                "priceNative": str(self.sol_usd), "priceUsd": str(self.sol_usd), "txns": {}, "volume": {},
                "priceChange": {"m5": 0.1, "h1": 0.5, "h6": 1.0, "h24": 2.0}, "liquidity": {"usd": 5e7}}

    def _candles(self, t: Token, n: int, step: int) -> list[list[float]]:
        rng = random.Random(zlib.crc32(t.mint.encode()) % 1000)   # fixed seed: same candles every run
        drift = {"up": 0.0013, "down": -0.0013, "flat": 0.0}[t.trend] * (step / 60)
        closes = [1.0]
        for _ in range(n - 1):
            closes.append(closes[-1] * (1 + drift + rng.gauss(0, 0.0035 * math.sqrt(step / 60))))
        k = t.price_usd / closes[-1]
        now = int(time.time() // step * step)
        rows = []
        for i, c in enumerate(closes):
            c *= k
            o = closes[i - 1] * k if i else c
            vol = 800 + (2500 * i / n if t.trend == "up" else 300) + rng.random() * 300
            rows.append([now - (n - 1 - i) * step, o, max(o, c) * 1.002, min(o, c) * 0.998, c, vol])
        return rows[::-1]    # the real API returns newest first

    def _report(self, t: Token) -> dict[str, Any]:
        holders = [{"address": f"Hold{i}{t.mint[:20]}", "owner": f"Own{i}{t.mint[:20]}", "pct": p, "insider": False}
                   for i, p in enumerate(t.top_pcts)]
        holders.append({"address": t.pool + "A", "owner": "poolowner", "pct": 35.0, "insider": False})   # the pool itself
        return {"mint": t.mint, "tokenProgram": TOKEN_PROGRAM, "creator": "Creator1",
                "token": {"mintAuthority": t.mint_authority, "freezeAuthority": t.freeze_authority, "decimals": t.decimals,
                          "supply": 10 ** 15},
                "mintAuthority": t.mint_authority, "freezeAuthority": t.freeze_authority, "topHolders": holders,
                "risks": t.risks, "score": 100, "score_normalised": 5, "rugged": False, "totalHolders": t.holders,
                "transferFee": {"pct": 0}, "markets": [{"pubkey": t.pool, "liquidityA": t.pool + "A", "liquidityB": t.pool + "B",
                                                         "lp": {"lpLockedPct": t.lp_locked, "baseUSD": t.liquidity / 2,
                                                                "quoteUSD": t.liquidity / 2}}]}

    def _order(self, params: dict[str, Any]) -> tuple[int, Any]:
        amount = int(params["amount"])
        fee = 0.0025
        if params["inputMint"] == SOL_MINT:
            t = self.tokens.get(params["outputMint"])
            if not t or not t.listed:
                return 400, {"error": "no route"}
            sol = amount / LAMPORTS
            reserve = t.liquidity / 2 / self.sol_usd
            out = sol * (1 - fee) / (t.price_usd / self.sol_usd) * reserve / (reserve + sol)
            return 200, {"inAmount": str(amount), "outAmount": str(int(out * 10 ** t.decimals)), "transaction": None, "requestId": "r1"}
        t = self.tokens.get(params["inputMint"])
        if not t or not t.listed or t.honeypot:
            return 400, {"error": "no route"}
        value = amount / 10 ** t.decimals * (t.price_usd / self.sol_usd)
        reserve = t.liquidity / 2 / self.sol_usd
        out = value * (1 - fee) * (1 - t.sell_tax) * reserve / (reserve + value)
        return 200, {"inAmount": str(amount), "outAmount": str(int(out * LAMPORTS)), "transaction": None, "requestId": "r2"}

    # ---- the fake transport ----
    def transport(self, method: str, url: str, params: dict | None, body: Any, headers: dict, timeout: float):
        self.calls.append(url)
        params = params or {}
        host = url.split("/")[2]
        if host in self.fail_hosts:
            return 503, None, {}
        if "dexscreener" in host:
            if "/tokens/v1/solana/" in url:
                out = []
                for m in url.rsplit("/", 1)[1].split(","):
                    if m == SOL_MINT:
                        out.append(self._sol_pair())
                    elif m in self.tokens and self.tokens[m].listed:
                        out.append(self._pair(self.tokens[m]))
                return 200, out, {}
            return 200, [], {}
        if "geckoterminal" in host:
            if url.endswith("/new_pools") or url.endswith("/trending_pools"):
                data = [{"id": f"solana_{t.pool}", "type": "pool", "attributes": {"address": t.pool, "reserve_in_usd": str(t.liquidity),
                         "transactions": {"h1": {"buys": t.txns["h1"][0], "sells": t.txns["h1"][1], "buyers": 380, "sellers": 260}}},
                         "relationships": {"base_token": {"data": {"id": f"solana_{t.mint}"}}, "quote_token": {"data": {"id": f"solana_{SOL_MINT}"}}}}
                        for t in self.tokens.values() if t.listed and getattr(t, "in_new_pools", True)] if url.endswith("/new_pools") else []
                return 200, {"data": data}, {}
            if url.endswith("/trades"):
                t = next((t for t in self.tokens.values() if t.pool == url.split("/pools/")[1].split("/")[0]), None)
                rows = (t.trades if t and t.trades is not None else
                        [("buy" if i % 3 else "sell", 20.0 + (i * 37) % 180) for i in range(200)])
                return 200, {"data": [{"attributes": {"kind": k, "volume_in_usd": str(u), "tx_from_address": f"W{i % 70}"}}
                                      for i, (k, u) in enumerate(rows)]}, {}
            if "/ohlcv/" in url:
                pool = url.split("/pools/")[1].split("/")[0]
                t = next((t for t in self.tokens.values() if t.pool == pool), None)
                if not t:
                    return 404, {"errors": []}, {}
                step = 60 if url.endswith("/minute") else 3600
                return 200, {"data": {"attributes": {"ohlcv_list": self._candles(t, int(params.get("limit", 100)), step)}}}, {}
        if "rugcheck" in host:
            t = self.tokens.get(url.split("/tokens/")[1].split("/")[0])
            if not t or t.no_report:
                return 404, {"error": "not found"}, {}
            return 200, self._report(t), {}
        if "jup.ag" in host:
            code, data = self._order(params)
            return code, data, {}
        if "solana" in host or "rpc" in host:
            if body["method"] == "getAccountInfo":
                t = self.tokens.get(body["params"][0])
                if not t:
                    return 200, {"result": {"value": None}}, {}
                return 200, {"result": {"value": {"owner": TOKEN_PROGRAM, "data": {"parsed": {"type": "mint", "info": {
                    "mintAuthority": t.chain_mint_authority, "freezeAuthority": t.freeze_authority, "supply": str(10 ** 15),
                    "decimals": t.decimals}}}}}}, {}
            # pump.fun graduations: self.graduations is a list of (signature, mint) pairs, oldest first
            grads = getattr(self, "graduations", [])
            if body["method"] == "getSignaturesForAddress":
                opts = body["params"][1]
                sigs = [s for s, _ in grads][::-1]                    # the real API returns newest first
                if opts.get("until") in sigs:
                    sigs = sigs[: sigs.index(opts["until"])]
                return 200, {"result": [{"signature": s, "err": None, "blockTime": int(time.time())} for s in sigs[: opts.get("limit", 1000)]]}, {}
            if body["method"] == "getTransaction":
                mint = dict(grads).get(body["params"][0])
                if mint is None:
                    return 200, {"result": None}, {}
                return 200, {"result": {"blockTime": int(time.time()), "meta": {"err": None,
                             "logMessages": ["Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]", "Program log: Instruction: MigrateV2",
                                             "Program log: Instruction: CreatePool"],
                             "postTokenBalances": [{"mint": mint}, {"mint": SOL_MINT}, {"mint": mint}]}}}, {}
            return 200, {"result": 1}, {}
        if "helius" in host:
            return 200, self.helius_txs.get(url.split("/addresses/")[1].split("/")[0], []), {}
        if "telegram" in host:
            self.telegram.append({"url": url.rsplit("/", 1)[1], "body": body})
            return 200, {"ok": True, "result": []}, {}
        return 404, None, {}

    def client(self, name: str, base: str) -> HttpClient:
        return HttpClient(name, base, rate_per_min=0, transport=self.transport, sleep=lambda s: None, retries=1)


def make_cfg(**overrides: Any) -> Cfg:
    cfg, _ = load()
    cfg["database"] = ":memory:"
    cfg["execution"]["paper_fail_rate"] = 0.0     # deterministic tests; failure handling is tested separately
    for path, value in overrides.items():
        node = cfg
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return cfg


def blank_secrets() -> Secrets:
    secrets = Secrets()
    for k in list(secrets.__dict__):
        setattr(secrets, k, "")
    return secrets


def make_engine(world: World, cfg: Cfg | None = None, helius: bool = False, telegram: bool = False,
                secrets: Secrets | None = None, db: Database | None = None) -> Engine:
    cfg = cfg or make_cfg()
    secrets = secrets or blank_secrets()
    providers = {
        "dex": DexScreener(world.client("dexscreener", "https://api.dexscreener.com"), world.client("dexscreener-meta", "https://api.dexscreener.com")),
        "gecko": GeckoTerminal(world.client("geckoterminal", "https://api.geckoterminal.com/api/v2"), cache_s=0, hour_cache_s=0, pools_cache_s=0),
        "rugcheck": RugCheck(world.client("rugcheck", "https://api.rugcheck.xyz")),
        "rpc": SolanaRPC(client=world.client("solana-rpc", "https://rpc.solana.test")),
        "jupiter": Jupiter(client=world.client("jupiter", "https://api.jup.ag/swap/v2")),
        "launches": GraduationFeed(client=world.client("launches", "https://rpc.solana.test")),
        "restart": lambda: world.calls.append("RESTART"),        # never really restart the test process
    }
    if helius:
        providers["helius"] = Helius("k", world.client("helius", "https://api.helius.xyz"))
    if telegram:
        providers["notifier"] = Notifier("tok", "42", world.client("telegram", "https://api.telegram.org/botX"))
    db = db or Database(":memory:")
    if db.get_setting("style") is None:
        db.set_setting("style", "careful")       # tests describe config.yaml as written; styles have their own tests
    return Engine(cfg, secrets, db, providers)
