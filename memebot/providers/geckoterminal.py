"""GeckoTerminal public API: newly created pools, trending pools, and OHLCV candles. Free, no key,
but tightly rate limited, so candles are fetched sparingly and cached.
Schema reference: https://docs.coingecko.com/reference/latest-pools-network (same shapes)."""
from __future__ import annotations

import time
from typing import Any

import pandas as pd

from ..http import HttpClient, ProviderError, fnum

BASE = "https://api.geckoterminal.com/api/v2"


def _mint_from_rel(pool: dict[str, Any], which: str) -> str | None:
    rid = (((pool.get("relationships") or {}).get(which) or {}).get("data") or {}).get("id")
    if isinstance(rid, str) and rid.startswith("solana_"):
        return rid[len("solana_"):]
    return None


def parse_pool(pool: dict[str, Any]) -> dict[str, Any] | None:
    a = pool.get("attributes") or {}
    mint = _mint_from_rel(pool, "base_token")
    if not mint or not a.get("address"):
        return None
    tx = a.get("transactions") or {}
    uniq = {}
    for w in ("m5", "h1", "h6", "h24"):
        t = tx.get(w) or {}
        if t.get("buyers") is not None and t.get("sellers") is not None:
            uniq[w] = {"buyers": int(fnum(t.get("buyers"), 0) or 0), "sellers": int(fnum(t.get("sellers"), 0) or 0)}
    return {"mint": mint, "pool": a["address"], "quote_mint": _mint_from_rel(pool, "quote_token"),
            "reserve_usd": fnum(a.get("reserve_in_usd"), 0.0), "created_at": a.get("pool_created_at"),
            "unique": uniq}


class GeckoTerminal:
    def __init__(self, client: HttpClient | None = None, cache_s: float = 240, hour_cache_s: float = 1800,
                 pools_cache_s: float = 40):
        # The free API allows far fewer calls from shared hosting addresses than its documented
        # limit, so stay well under it and back off for everyone as soon as it says "too many".
        self.http = client or HttpClient("geckoterminal", BASE, rate_per_min=10, retries=2, cooldown_429=30, fail_fast=True,
                                         headers={"Accept": "application/json;version=20230302"})
        self.cache_s = cache_s
        self.hour_cache_s = hour_cache_s      # hourly candles barely change: reuse them for longer
        self.pools_cache_s = pools_cache_s
        self._pool_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._cache: dict[tuple, tuple[float, pd.DataFrame]] = {}

    def _pools(self, path: str) -> list[dict[str, Any]]:
        hit = self._pool_cache.get(path)
        if hit and time.time() - hit[0] < self.pools_cache_s:
            return list(hit[1])
        data = self.http.get(path, params={"page": 1})
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("geckoterminal", "unexpected response shape")
        out = [p for p in (parse_pool(r) for r in rows if isinstance(r, dict)) if p]
        self._pool_cache[path] = (time.time(), out)
        return list(out)

    def new_pools(self) -> list[dict[str, Any]]:
        return self._pools("/networks/solana/new_pools")

    def trending_pools(self) -> list[dict[str, Any]]:
        return self._pools("/networks/solana/trending_pools")

    def cached_closes(self, pool: str, last: int = 180) -> list[float]:
        """Recent 1-minute closing prices already in memory. Never makes a request (used for charts)."""
        best: tuple[float, pd.DataFrame] | None = None
        for (p, timeframe, _agg, _limit), hit in self._cache.items():
            if p == pool and timeframe == "minute" and (best is None or hit[0] > best[0]):
                best = hit
        return [] if best is None or best[1].empty else [float(v) for v in best[1]["close"].tail(last)]

    def trades(self, pool: str) -> list[dict[str, Any]]:
        """The pool's most recent trades (up to 300), newest first: kind buy/sell, size in dollars, wallet."""
        return clean_trades(self.http.get(f"/networks/solana/pools/{pool}/trades"))

    def ohlcv(self, pool: str, timeframe: str = "minute", aggregate: int = 1, limit: int = 500) -> pd.DataFrame:
        """Candles oldest-first: columns ts, open, high, low, close, volume (USD)."""
        key = (pool, timeframe, aggregate, limit)
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < (self.hour_cache_s if timeframe == "hour" else self.cache_s):
            return hit[1].copy()
        data = self.http.get(f"/networks/solana/pools/{pool}/ohlcv/{timeframe}",
                             params={"aggregate": aggregate, "limit": min(limit, 1000), "currency": "usd"})
        try:
            rows = data["data"]["attributes"]["ohlcv_list"]
        except (KeyError, TypeError):
            raise ProviderError("geckoterminal", "no ohlcv_list in response")
        df = clean_candles(rows)
        self._cache[key] = (time.time(), df)
        if len(self._cache) > 400:
            for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:200]:
                self._cache.pop(k, None)
        return df.copy()


def clean_trades(data: Any) -> list[dict[str, Any]]:
    out = []
    for t in (data.get("data") if isinstance(data, dict) else None) or []:
        a = t.get("attributes") if isinstance(t, dict) else None
        usd = fnum(a.get("volume_in_usd")) if isinstance(a, dict) else None
        if usd is not None and usd >= 0 and a.get("kind") in ("buy", "sell"):
            out.append({"kind": a["kind"], "usd": usd, "wallet": str(a.get("tx_from_address") or "")})
    return out


def clean_candles(rows: Any) -> pd.DataFrame:
    """Validate raw [ts, o, h, l, c, v] rows: drop malformed and duplicate candles, sort by time."""
    good = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        vals = [fnum(x) for x in r[:6]]
        if any(v is None for v in vals):
            continue
        ts, o, h, l, c, v = vals
        if min(o, h, l, c) <= 0 or v < 0 or h < max(o, c) * 0.999999 or l > min(o, c) * 1.000001:
            continue
        good.append((int(ts), o, h, l, c, v))
    df = pd.DataFrame(good, columns=["ts", "open", "high", "low", "close", "volume"])
    if df.empty:
        return df
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Build bigger candles from smaller ones (e.g. 1m -> 5m) so one API call serves several timeframes."""
    if df.empty:
        return df
    g = df.assign(bucket=(df["ts"] // (minutes * 60)) * (minutes * 60)).groupby("bucket")
    out = pd.DataFrame({"ts": g["ts"].first().index, "open": g["open"].first().values,
                        "high": g["high"].max().values, "low": g["low"].min().values,
                        "close": g["close"].last().values, "volume": g["volume"].sum().values})
    return out.reset_index(drop=True)
