"""DexScreener: live price, liquidity, volume and buy/sell counts. Free, no key.
Docs: https://docs.dexscreener.com/api/reference  (tokens endpoint: up to 30 addresses per call)"""
from __future__ import annotations

import time
from typing import Any

from ..http import HttpClient, ProviderError, fnum
from ..models import SOL_MINT, USDC_MINT, TokenSnapshot

BASE = "https://api.dexscreener.com"
WINDOWS = ("m5", "h1", "h6", "h24")
STABLES = {USDC_MINT, "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}


def parse_pair(p: dict[str, Any], fetched_at: float | None = None) -> TokenSnapshot | None:
    """Validate one pair object. Returns None if the essentials are missing or nonsensical."""
    try:
        if p.get("chainId") != "solana":
            return None
        base, quote = p.get("baseToken") or {}, p.get("quoteToken") or {}
        mint = base.get("address")
        price_usd = fnum(p.get("priceUsd"))
        liq = fnum((p.get("liquidity") or {}).get("usd"))
        if not mint or not p.get("pairAddress") or not price_usd or price_usd <= 0 or liq is None or liq < 0:
            return None
        price_native = fnum(p.get("priceNative"))
        price_sol = price_native if quote.get("address") == SOL_MINT and price_native and price_native > 0 else None
        created = fnum(p.get("pairCreatedAt"))
        info = p.get("info") or {}
        txns = {}
        for w in WINDOWS:
            t = (p.get("txns") or {}).get(w) or {}
            txns[w] = {"buys": int(fnum(t.get("buys"), 0) or 0), "sells": int(fnum(t.get("sells"), 0) or 0)}
        return TokenSnapshot(
            mint=mint, symbol=str(base.get("symbol") or "?")[:20], name=str(base.get("name") or "?")[:60],
            pair_address=p["pairAddress"], dex_id=str(p.get("dexId") or ""),
            price_usd=price_usd, price_sol=price_sol, liquidity_usd=liq,
            fdv=fnum(p.get("fdv")), market_cap=fnum(p.get("marketCap")),
            pair_created_at=created / 1000.0 if created else None,
            volume={w: fnum((p.get("volume") or {}).get(w), 0.0) or 0.0 for w in WINDOWS},
            txns=txns,
            price_change={w: fnum((p.get("priceChange") or {}).get(w), 0.0) or 0.0 for w in WINDOWS},
            socials=[{"type": str(s.get("type", "")), "url": str(s.get("url", ""))[:200]}
                     for s in (info.get("socials") or []) if isinstance(s, dict)][:6],
            websites=[str(w.get("url", ""))[:200] for w in (info.get("websites") or []) if isinstance(w, dict)][:3],
            boosts_active=int(fnum((p.get("boosts") or {}).get("active"), 0) or 0),
            image_url=img if isinstance(img := info.get("imageUrl"), str) and img.startswith("https://") and len(img) < 400 else "",
            fetched_at=fetched_at or time.time(), source="dexscreener")
    except (AttributeError, TypeError, KeyError):
        return None


class DexScreener:
    def __init__(self, client: HttpClient | None = None, meta_client: HttpClient | None = None):
        # token/pair endpoints allow 300/min, profile/boost endpoints 60/min: stay well under both
        self.http = client or HttpClient("dexscreener", BASE, rate_per_min=120)
        self.meta = meta_client or HttpClient("dexscreener-meta", BASE, rate_per_min=20)

    def pairs_for(self, mints: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        uniq = list(dict.fromkeys(mints))
        for i in range(0, len(uniq), 30):
            data = self.http.get(f"/tokens/v1/solana/{','.join(uniq[i:i + 30])}")
            if not isinstance(data, list):
                raise ProviderError("dexscreener", "unexpected response shape")
            out.extend(d for d in data if isinstance(d, dict))
        return out

    def snapshots(self, mints: list[str], sol_usd: float | None = None) -> dict[str, TokenSnapshot]:
        """Best (deepest-liquidity) pair per mint. price_sol is filled from sol_usd when the
        pair isn't quoted in SOL."""
        t = time.time()
        best: dict[str, TokenSnapshot] = {}
        for p in self.pairs_for(mints):
            s = parse_pair(p, t)
            if s is None or s.mint not in mints:
                continue
            quote = (p.get("quoteToken") or {}).get("address")
            if quote != SOL_MINT and quote not in STABLES:
                continue
            if s.price_sol is None and sol_usd:
                s.price_sol = s.price_usd / sol_usd
            cur = best.get(s.mint)
            if cur is None or s.liquidity_usd > cur.liquidity_usd:
                best[s.mint] = s
        return best

    def sol_market(self) -> dict[str, float]:
        """SOL/USD price and its recent change, from the deepest SOL/stablecoin pool."""
        best: dict[str, Any] | None = None
        for p in self.pairs_for([SOL_MINT]):
            if (p.get("baseToken") or {}).get("address") != SOL_MINT:
                continue
            if (p.get("quoteToken") or {}).get("address") not in STABLES:
                continue
            liq = fnum((p.get("liquidity") or {}).get("usd"), 0) or 0
            if best is None or liq > (fnum((best.get("liquidity") or {}).get("usd"), 0) or 0):
                best = p
        price = fnum(best.get("priceUsd")) if best else None
        if not price or not (1 < price < 100000):
            raise ProviderError("dexscreener", "no usable SOL/USD price")
        pc = best.get("priceChange") or {}
        return {"price": price, "chg_h1": fnum(pc.get("h1"), 0.0) or 0.0, "chg_h6": fnum(pc.get("h6"), 0.0) or 0.0,
                "chg_h24": fnum(pc.get("h24"), 0.0) or 0.0, "ts": time.time()}

    def _mint_list(self, path: str) -> list[str]:
        data = self.meta.get(path)
        if not isinstance(data, list):
            return []
        return [d["tokenAddress"] for d in data
                if isinstance(d, dict) and d.get("chainId") == "solana" and isinstance(d.get("tokenAddress"), str)]

    def boosted(self) -> list[str]:
        """Tokens whose owners PAID for promotion. A discovery source, never a quality signal."""
        return self._mint_list("/token-boosts/latest/v1")

    def profiles(self) -> list[str]:
        return self._mint_list("/token-profiles/latest/v1")
