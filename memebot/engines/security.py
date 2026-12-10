"""Scam and rug-pull scanner.

Rule: a token is REJECTED on any critical finding, and also when safety simply cannot be
verified. "No data" is never treated as "safe".

Sources, cross-checked where possible:
  * RugCheck report  - authorities, holders, insiders, LP lock, known risk flags
  * Solana RPC       - mint/freeze authority read straight from the chain
  * Jupiter          - buy-then-sell quote round trip (catches honeypots and hidden sell taxes)
  * Market snapshot  - wash-trading heuristics (clearly marked as estimates)
"""
from __future__ import annotations

from typing import Any

from ..http import ProviderError, fnum
from ..models import ESTIMATED, LAMPORTS, UNAVAILABLE, VERIFIED, SecurityReport, TokenSnapshot

# Accounts that hold pool liquidity rather than belonging to an investor.
KNOWN_POOL_OWNERS = {
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",  # Raydium AMM authority
    "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",  # Raydium CPMM authority
}
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
# RugCheck puts the system program here when a pool has no LP token at all.
NO_LP_MINTS = {"11111111111111111111111111111111"}


class SecurityScanner:
    def __init__(self, cfg: Any, rugcheck: Any, rpc: Any, jupiter: Any):
        self.cfg = cfg
        self.rugcheck, self.rpc, self.jupiter = rugcheck, rpc, jupiter

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _pool_accounts(report: dict[str, Any]) -> set[str]:
        accs: set[str] = set()
        for m in report.get("markets") or []:
            if isinstance(m, dict):
                for k in ("liquidityA", "liquidityB", "pubkey"):
                    if isinstance(m.get(k), str):
                        accs.add(m[k])
        return accs

    def _holders(self, report: dict[str, Any], rep: SecurityReport) -> None:
        sc = self.cfg.security
        holders = report.get("topHolders")
        if not isinstance(holders, list) or not holders:
            rep.sources["holders"] = UNAVAILABLE
            rep.warnings.append("Holder distribution could not be read")
            return
        pools = self._pool_accounts(report)
        real = [h for h in holders if isinstance(h, dict) and h.get("address") not in pools
                and h.get("owner") not in pools and h.get("owner") not in KNOWN_POOL_OWNERS]
        pcts = sorted((fnum(h.get("pct"), 0.0) or 0.0 for h in real), reverse=True)
        top1 = pcts[0] if pcts else 0.0
        top10 = sum(pcts[:10])
        insider_pct = sum(fnum(h.get("pct"), 0.0) or 0.0 for h in real if h.get("insider") is True)
        rep.facts.update(top1_pct=round(top1, 2), top10_pct=round(top10, 2), insider_pct=round(insider_pct, 2))
        rep.sources["holders"] = VERIFIED
        if top10 >= sc.top10_reject_pct:
            rep.critical.append(f"Top 10 holders own {top10:.0f}% of supply (limit {sc.top10_reject_pct}%)")
        elif top10 >= sc.top10_warn_pct:
            rep.warnings.append(f"Top 10 holders own {top10:.0f}% of supply")
        else:
            rep.passed.append(f"Top 10 holders own {top10:.0f}%")
        if top1 >= sc.top1_reject_pct:
            rep.critical.append(f"One wallet owns {top1:.0f}% of supply")
        elif top1 >= sc.top1_warn_pct:
            rep.warnings.append(f"Largest wallet owns {top1:.0f}% of supply")
        if insider_pct >= sc.insider_reject_pct:
            rep.critical.append(f"Wallets flagged as insiders hold {insider_pct:.0f}% of supply")
        elif insider_pct > 0:
            rep.warnings.append(f"Insider-flagged wallets hold {insider_pct:.1f}%")
        total = fnum(report.get("totalHolders"))
        if total is not None:
            rep.facts["holders"] = int(total)
            if total < sc.min_holders:
                rep.warnings.append(f"Only {int(total)} holders")
        gi = fnum(report.get("graphInsidersDetected"))
        if gi:
            rep.facts["graph_insiders"] = int(gi)
            if gi >= 20:
                rep.warnings.append(f"{int(gi)} linked insider wallets detected (possible bundled buys)")

    def _liquidity_lock(self, report: dict[str, Any], rep: SecurityReport) -> None:
        sc = self.cfg.security
        best = None
        lockable_usd = unlockable_usd = 0.0
        for m in report.get("markets") or []:
            lp = m.get("lp") if isinstance(m, dict) else None
            v = fnum(lp.get("lpLockedPct")) if isinstance(lp, dict) else None
            if v is not None:
                usd = (fnum(lp.get("baseUSD"), 0) or 0) + (fnum(lp.get("quoteUSD"), 0) or 0)
                # Concentrated-liquidity pools (Meteora DLMM, Orca Whirlpool, Raydium CLMM) have no LP
                # token: RugCheck reports the system program as lpMint, zero supply and always 0% locked.
                # "Locked %" means nothing there, so they must not decide the verdict.
                lp_mint = str(lp.get("lpMint") or m.get("mintLP") or "")
                if lp_mint in NO_LP_MINTS and not (fnum(lp.get("lpTotalSupply"), 0) or 0):
                    unlockable_usd += usd
                    continue
                lockable_usd += usd
                # weight by pool size so a tiny locked pool can't hide a big unlocked one
                if best is None or usd > best[1]:
                    best = (v, usd)
        total_usd = lockable_usd + unlockable_usd
        if unlockable_usd > 0 and total_usd > 0:
            share = unlockable_usd / total_usd * 100
            rep.facts["lp_unlockable_pct"] = round(share, 1)
            if best is not None and share >= 50:
                rep.warnings.append(f"{share:.0f}% of pool money sits in pools that cannot be locked (providers can withdraw it)")
        if best is None:
            rep.sources["lp_lock"] = UNAVAILABLE
            rep.warnings.append("Liquidity lock status unknown" if not unlockable_usd else
                                "Liquidity lock cannot be checked: all pool money is in pools that cannot be locked")
            return
        pct = best[0]
        rep.facts["lp_locked_pct"] = round(pct, 1)
        rep.sources["lp_lock"] = VERIFIED
        if pct < sc.lp_locked_reject_pct:
            rep.critical.append(f"Only {pct:.0f}% of liquidity is locked/burned: it can be withdrawn (rug risk)")
        elif pct < sc.lp_locked_warn_pct:
            rep.warnings.append(f"{pct:.0f}% of liquidity locked")
        else:
            rep.passed.append(f"{pct:.0f}% of liquidity locked/burned")

    def _authorities(self, report: dict[str, Any] | None, chain: dict[str, Any] | None, rep: SecurityReport) -> None:
        sc = self.cfg.security
        tok = (report or {}).get("token") if isinstance((report or {}).get("token"), dict) else {}
        vals = {}
        for name, rk, ck in (("mint", "mintAuthority", "mint_authority"), ("freeze", "freezeAuthority", "freeze_authority")):
            from_report = (report.get(rk) or tok.get(rk)) if report is not None else None
            from_chain = chain.get(ck) if chain is not None else None
            # the chain is the source of truth; an authority seen by EITHER source counts
            vals[name] = from_chain or from_report
        rep.sources["authorities"] = VERIFIED if chain is not None else (ESTIMATED if report is not None else UNAVAILABLE)
        rep.facts["mint_authority"] = vals["mint"]
        rep.facts["freeze_authority"] = vals["freeze"]
        if vals["mint"]:
            (rep.critical if sc.reject_mint_authority else rep.warnings).append(
                "Mint authority is active: the creator can print unlimited new tokens")
        else:
            rep.passed.append("Mint authority revoked")
        if vals["freeze"]:
            (rep.critical if sc.reject_freeze_authority else rep.warnings).append(
                "Freeze authority is active: the creator can freeze your tokens so you cannot sell")
        else:
            rep.passed.append("Freeze authority revoked")

    def _sell_test(self, snap: TokenSnapshot, rep: SecurityReport) -> None:
        """Quote a small buy, then quote selling exactly what we'd receive. If we can't get back
        out, or lose far more than fees explain, treat it as a honeypot / hidden tax."""
        ex = self.cfg.execution
        try:
            buy = self.jupiter.quote_buy(snap.mint, ex.honeypot_test_sol)
            sell = self.jupiter.quote_sell(snap.mint, buy["out_amount"])
        except ProviderError as e:
            rep.sources["sell_test"] = UNAVAILABLE
            rep.critical.append(f"Could not confirm the token can be sold ({str(e)[:80]})")
            return
        back = sell["out_amount"] / LAMPORTS
        loss = (1 - back / ex.honeypot_test_sol) * 100
        rep.facts["roundtrip_loss_pct"] = round(loss, 2)
        rep.facts["test_buy_tokens_raw"] = buy["out_amount"]
        rep.sources["sell_test"] = VERIFIED
        if loss >= ex.max_roundtrip_loss_pct:
            rep.critical.append(f"Buying then selling loses {loss:.1f}%: hidden sell tax or honeypot behaviour")
        elif loss >= ex.warn_roundtrip_loss_pct:
            rep.warnings.append(f"Buy+sell round trip costs {loss:.1f}%")
        else:
            rep.passed.append(f"Sell route confirmed (round trip costs {loss:.1f}%)")

    @staticmethod
    def _wash_trading(snap: TokenSnapshot, rep: SecurityReport) -> None:
        """Heuristics only: real wash-trade detection needs trade-by-trade data."""
        rep.sources["wash_trading"] = ESTIMATED
        tx_h1 = snap.buys("h1") + snap.sells("h1")
        vol_h1 = snap.volume.get("h1", 0.0)
        if snap.liquidity_usd > 0 and vol_h1 / snap.liquidity_usd > 25:
            rep.warnings.append(f"1h volume is {vol_h1 / snap.liquidity_usd:.0f}x pool liquidity (possible artificial volume)")
        u = snap.unique.get("h1")
        if u and tx_h1 >= 100:
            traders = max(u["buyers"] + u["sellers"], 1)
            if tx_h1 / traders > 6:
                rep.warnings.append(f"{tx_h1} trades from only {traders} wallets in 1h (possible wash trading)")
        if tx_h1 >= 200 and snap.buys("h1") and abs(snap.buys("h1") - snap.sells("h1")) <= 1:
            rep.warnings.append("Buys and sells are suspiciously identical in number")

    # ------------------------------------------------------------------ main
    def scan(self, snap: TokenSnapshot, sell_test: bool = True) -> SecurityReport:
        sc = self.cfg.security
        rep = SecurityReport(mint=snap.mint)
        report: dict[str, Any] | None = None
        chain: dict[str, Any] | None = None
        try:
            report = self.rugcheck.report(snap.mint)
            rep.sources["rugcheck"] = VERIFIED
        except ProviderError as e:
            rep.sources["rugcheck"] = UNAVAILABLE
            rep.warnings.append(f"RugCheck report unavailable ({str(e)[:60]})")
        try:
            chain = self.rpc.mint_info(snap.mint)
            rep.sources["chain"] = VERIFIED
            rep.decimals = chain["decimals"]
        except ProviderError as e:
            rep.sources["chain"] = UNAVAILABLE
            rep.warnings.append(f"On-chain mint check unavailable ({str(e)[:60]})")

        if report is None:
            rep.critical.append("Contract safety could not be verified (no risk report available)")
            rep.verdict = "REJECT"
            return rep
        if rep.decimals is None:
            d = fnum((report.get("token") or {}).get("decimals")) if isinstance(report.get("token"), dict) else None
            rep.decimals = int(d) if d is not None else None
        if rep.decimals is None:
            rep.critical.append("Token decimals unknown: amounts cannot be calculated safely")

        if report.get("rugged") is True:
            rep.critical.append("RugCheck marks this token as already rugged")
        self._authorities(report, chain, rep)

        fee = report.get("transferFee") if isinstance(report.get("transferFee"), dict) else {}
        fee_pct = fnum(fee.get("pct"), 0.0) or 0.0
        rep.facts["transfer_fee_pct"] = fee_pct
        if fee_pct > sc.max_transfer_fee_pct:
            rep.critical.append(f"Token charges a {fee_pct:.1f}% transfer tax")
        program = (chain or {}).get("program") or report.get("tokenProgram")
        if program == TOKEN_2022:
            ext = (chain or {}).get("extensions") or []
            dangerous = [e for e in ext if e in ("permanentDelegate", "transferHook", "nonTransferable", "defaultAccountState")]
            if dangerous:
                rep.critical.append(f"Dangerous token permissions: {', '.join(dangerous)}")
            else:
                rep.warnings.append("Token-2022 program token (extra permissions possible)")

        for r in report.get("risks") or []:
            if not isinstance(r, dict):
                continue
            label = str(r.get("name") or "risk")[:60]
            desc = str(r.get("description") or "")[:120]
            text = f"{label}: {desc}" if desc else label
            if r.get("level") == "danger":
                rep.critical.append(f"RugCheck danger flag - {text}")
            elif r.get("level") == "warn":
                rep.warnings.append(f"RugCheck warning - {text}")
        rs = fnum(report.get("score_normalised"))
        if rs is not None:
            rep.facts["rugcheck_score"] = rs  # lower is safer

        creator_tokens = report.get("creatorTokens")
        if isinstance(creator_tokens, list) and len(creator_tokens) >= 5:
            rep.warnings.append(f"Deployer wallet has launched {len(creator_tokens)} other tokens")

        self._holders(report, rep)
        self._liquidity_lock(report, rep)
        self._wash_trading(snap, rep)
        if sell_test and not rep.critical:   # no point spending rate limit on an already-rejected token
            self._sell_test(snap, rep)

        # de-duplicate while keeping order
        rep.critical = list(dict.fromkeys(rep.critical))
        rep.warnings = list(dict.fromkeys(rep.warnings))
        rep.verdict = "REJECT" if rep.critical else ("WARN" if rep.warnings else "PASS")
        return rep
