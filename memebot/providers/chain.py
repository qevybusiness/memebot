"""On-chain and security providers: RugCheck, Solana RPC, Jupiter, Helius, X.
Each class is a thin, validated wrapper. None of them invent data: a failed call raises ProviderError."""
from __future__ import annotations

from typing import Any

from ..http import HttpClient, ProviderError, fnum
from ..models import LAMPORTS, SOL_MINT


class RugCheck:
    """Free token risk reports. https://api.rugcheck.xyz/swagger/index.html"""

    def __init__(self, client: HttpClient | None = None):
        self.http = client or HttpClient("rugcheck", "https://api.rugcheck.xyz", rate_per_min=30, timeout=20)

    def report(self, mint: str) -> dict[str, Any]:
        data = self.http.get(f"/v1/tokens/{mint}/report")
        if not isinstance(data, dict) or data.get("mint") not in (mint, None) or "risks" not in data:
            raise ProviderError("rugcheck", "report missing expected fields")
        return data


class SolanaRPC:
    """Direct blockchain reads, used to double-check what RugCheck says and for live trading."""

    def __init__(self, url: str = "", client: HttpClient | None = None):
        url = url or "https://api.mainnet-beta.solana.com"
        self.http = client or HttpClient("solana-rpc", url, rate_per_min=60)
        self._id = 0

    def call(self, method: str, params: list[Any]) -> Any:
        self._id += 1
        data = self.http.post("", {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        if not isinstance(data, dict) or "error" in data or "result" not in data:
            msg = (data.get("error") or {}).get("message", "bad response") if isinstance(data, dict) else "bad response"
            self.http.status.update(ok=False, last_error=str(msg)[:200])
            raise ProviderError("solana-rpc", f"{method}: {msg}")
        return data["result"]

    def mint_info(self, mint: str) -> dict[str, Any]:
        res = self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        try:
            v = res["value"]
            info = v["data"]["parsed"]["info"]
            if v["data"]["parsed"]["type"] != "mint":
                raise KeyError("not a mint")
            return {"mint_authority": info.get("mintAuthority"), "freeze_authority": info.get("freezeAuthority"),
                    "supply": int(info["supply"]), "decimals": int(info["decimals"]), "program": v.get("owner"),
                    "extensions": [e.get("extension") for e in info.get("extensions", []) if isinstance(e, dict)]}
        except (KeyError, TypeError, ValueError) as e:
            raise ProviderError("solana-rpc", f"could not parse mint account ({e})")

    def token_balance_raw(self, owner: str, mint: str) -> int:
        res = self.call("getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed"}])
        total = 0
        try:
            for acc in res["value"]:
                total += int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
        except (KeyError, TypeError, ValueError) as e:
            raise ProviderError("solana-rpc", f"could not parse token accounts ({e})")
        return total

    def sol_balance(self, owner: str) -> float:
        res = self.call("getBalance", [owner])
        return int(res["value"]) / LAMPORTS

    def simulate(self, signed_tx_b64: str) -> tuple[bool, str]:
        res = self.call("simulateTransaction", [signed_tx_b64, {"encoding": "base64", "sigVerify": False,
                                                              "replaceRecentBlockhash": True}])
        err = (res.get("value") or {}).get("err")
        return err is None, "" if err is None else str(err)[:200]

    def health(self) -> int:
        return int(self.call("getSlot", []))


class Jupiter:
    """Jupiter Swap V2: quotes and swaps across Solana DEXes.
    https://developers.jup.ag/docs/swap  -  works without a key at 0.5 requests/second."""

    def __init__(self, api_key: str = "", client: HttpClient | None = None, exec_client: HttpClient | None = None):
        hdr = {"x-api-key": api_key} if api_key else {}
        rate = 55 if api_key else 25
        self.http = client or HttpClient("jupiter", "https://api.jup.ag/swap/v2", rate_per_min=rate, headers=hdr)
        self.exec_http = exec_client or HttpClient("jupiter-execute", "https://api.jup.ag/swap/v2",
                                                   rate_per_min=120, headers=hdr, retries=0, timeout=45)

    def order(self, input_mint: str, output_mint: str, amount_raw: int, slippage_bps: int | None = None,
              taker: str | None = None) -> dict[str, Any]:
        """Without `taker` this is a quote only. With it, the response includes a transaction to sign."""
        if amount_raw <= 0:
            raise ProviderError("jupiter", "amount must be positive")
        params: dict[str, Any] = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount_raw))}
        if slippage_bps is not None:
            params["slippageBps"] = int(slippage_bps)
        if taker:
            params["taker"] = taker
        data = self.http.get("/order", params=params)
        if not isinstance(data, dict):
            raise ProviderError("jupiter", "unexpected response shape")
        try:   # raw amounts are integer strings; keep them exact (floats lose precision on big numbers)
            in_amt, out_amt = int(str(data.get("inAmount"))), int(str(data.get("outAmount")))
        except (TypeError, ValueError):
            in_amt = out_amt = 0
        if in_amt <= 0 or out_amt <= 0:
            msg = data.get("errorMessage") or data.get("error") or "no route"
            raise ProviderError("jupiter", f"no usable quote ({str(msg)[:120]})")
        return {"in_amount": in_amt, "out_amount": out_amt, "transaction": data.get("transaction"),
                "request_id": data.get("requestId"), "router": data.get("router"),
                "last_valid_block_height": data.get("lastValidBlockHeight"),
                "error_code": data.get("errorCode"), "error_message": data.get("errorMessage"),
                "price_impact": fnum(data.get("priceImpact"), fnum(data.get("priceImpactPct")))}

    def quote_buy(self, mint: str, sol_amount: float, slippage_bps: int | None = None) -> dict[str, Any]:
        return self.order(SOL_MINT, mint, int(sol_amount * LAMPORTS), slippage_bps)

    def quote_sell(self, mint: str, tokens_raw: int, slippage_bps: int | None = None) -> dict[str, Any]:
        return self.order(mint, SOL_MINT, tokens_raw, slippage_bps)

    def execute(self, signed_tx_b64: str, request_id: str) -> dict[str, Any]:
        data = self.exec_http.post("/execute", {"signedTransaction": signed_tx_b64, "requestId": request_id})
        if not isinstance(data, dict) or "status" not in data:
            raise ProviderError("jupiter", "unexpected execute response")
        return data


class Helius:
    """Parsed wallet history for smart-money tracking. Needs a free key from dashboard.helius.dev.
    Uses the Enhanced Transactions API (Helius lists it as a legacy product in maintenance mode)."""

    def __init__(self, api_key: str, client: HttpClient | None = None):
        self.api_key = api_key
        self.http = client or HttpClient("helius", "https://api.helius.xyz", rate_per_min=60, timeout=20)

    def transactions(self, address: str, limit: int = 100, tx_type: str | None = "SWAP",
                     sort_asc: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"api-key": self.api_key, "limit": max(1, min(limit, 100))}
        if tx_type:
            params["type"] = tx_type
        if sort_asc:
            params["sort-order"] = "asc"
        data = self.http.get(f"/v0/addresses/{address}/transactions", params=params)
        if not isinstance(data, list):
            raise ProviderError("helius", "unexpected response shape")
        return [d for d in data if isinstance(d, dict)]


class XApi:
    """Post counts from the official X API v2 (paid plan needed). Optional."""

    def __init__(self, bearer: str, client: HttpClient | None = None):
        self.http = client or HttpClient("x-api", "https://api.x.com/2", rate_per_min=10,
                                         headers={"Authorization": f"Bearer {bearer}"})

    def hourly_counts(self, query: str) -> list[int]:
        data = self.http.get("/tweets/counts/recent", params={"query": query, "granularity": "hour"})
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("x-api", "unexpected response shape")
        return [int(fnum(r.get("tweet_count"), 0) or 0) for r in rows if isinstance(r, dict)]
