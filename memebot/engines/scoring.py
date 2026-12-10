"""Token scoring out of 100, plus social and market context.

Every point awarded comes with a written reason tied to a number that was actually measured.
A category with no data is marked UNAVAILABLE and (by default) left out of the total rather
than being given made-up points; `coverage` says how much of the 100 was backed by real data.
"""
from __future__ import annotations

import math
from typing import Any

from ..http import ProviderError
from ..models import ESTIMATED, UNAVAILABLE, VERIFIED, CategoryScore, ScoreResult, SecurityReport, TokenSnapshot


def _scale(x: float, lo: float, hi: float) -> float:
    if hi == lo:
        return 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


class SocialEngine:
    """Mention counts from the X API when a token is configured. Hype is never proof: paid
    promotion is reported separately and earns nothing."""

    def __init__(self, x_api: Any | None):
        self.x = x_api

    def analyse(self, snap: TokenSnapshot) -> dict[str, Any]:
        info = {"status": UNAVAILABLE, "reasons": [], "notes": [], "ratio": None, "mentions_1h": None}
        kinds = sorted({s.get("type", "") for s in snap.socials if s.get("type")})
        info["notes"].append(f"Links on its page: {', '.join(kinds) if kinds else 'none'}"
                             + (" + website" if snap.websites else ""))
        if snap.boosts_active:
            info["notes"].append(f"{snap.boosts_active} paid adverts running (paid promotion, not real interest)")
        if not self.x:
            info["reasons"].append("Social media buzz is not being measured (needs an X API token)")
            return info
        sym = "".join(ch for ch in snap.symbol if ch.isalnum())
        if len(sym) < 2:
            info["reasons"].append("Ticker too short to search reliably")
            return info
        try:
            counts = self.x.hourly_counts(f'("${sym}" OR {snap.mint}) -is:retweet')
        except ProviderError as e:
            info["reasons"].append(f"X API unavailable ({str(e)[:60]})")
            return info
        if len(counts) < 8:
            info["reasons"].append("Not enough social history yet")
            return info
        last, base = counts[-2], sum(counts[-8:-2]) / 6        # last COMPLETE hour vs the 6 before it
        ratio = last / base if base > 0 else (float(last > 0) * 5.0)
        info.update(status=ESTIMATED, ratio=ratio, mentions_1h=last)
        info["reasons"].append(f"{last} posts in the last full hour vs {base:.0f}/h before ({ratio:.1f}x)")
        if last >= 30 and base < 2:
            info["notes"].append("Mentions appeared from nowhere: possible coordinated promotion")
            info["suspicious"] = True
        return info


class ScoringEngine:
    def __init__(self, cfg: Any):
        self.cfg = cfg
        self.w = cfg.scoring.weights

    def _liquidity(self, s: TokenSnapshot, sec: SecurityReport) -> CategoryScore:
        mx = self.w.liquidity
        f = self.cfg.filters
        depth = _scale(math.log10(max(s.liquidity_usd, 1)), math.log10(f.min_liquidity_usd), math.log10(f.min_liquidity_usd * 15))
        reasons = [f"${s.liquidity_usd:,.0f} available to trade against"]
        mc = s.market_cap or s.fdv
        ratio_pts = 0.5
        if mc and mc > 0:
            r = s.liquidity_usd / mc
            ratio_pts = 1.0 if 0.05 <= r <= 0.6 else (0.5 if 0.02 <= r < 0.05 else 0.15)
            reasons.append(f"that is {r * 100:.1f}% of the coin's total value")
        lock = sec.facts.get("lp_locked_pct")
        lock_pts = 0.4 if lock is None else _scale(lock, 50, 100)
        reasons.append("unknown whether the creator can withdraw it" if lock is None else f"{lock:.0f}% of it is locked so the creator cannot withdraw it")
        return CategoryScore("liquidity", round(mx * (0.5 * depth + 0.25 * ratio_pts + 0.25 * lock_pts), 2), mx, VERIFIED, reasons)

    def _volume(self, s: TokenSnapshot) -> CategoryScore:
        mx = self.w.volume_momentum
        v5, v1 = s.volume.get("m5", 0.0), s.volume.get("h1", 0.0)
        reasons = []
        accel = (v5 * 12 / v1) if v1 > 0 else 0.0          # 1.0 = last 5 min matches the hourly pace
        reasons.append(f"Trading is {accel:.1f}x as busy as the last hour's average")
        b5, s5, b1, s1 = s.buys("m5"), s.sells("m5"), s.buys("h1"), s.sells("h1")
        r5 = b5 / max(s5, 1) if (b5 + s5) >= 10 else None
        r1 = b1 / max(s1, 1)
        reasons.append(f"Last hour: {b1} buys vs {s1} sells" + (f"; last 5 min: {b5} buys vs {s5} sells" if r5 is not None else ""))
        turnover = v1 / s.liquidity_usd if s.liquidity_usd > 0 else 0.0
        c5, c1 = s.price_change.get("m5", 0.0), s.price_change.get("h1", 0.0)
        reasons.append(f"Price {c5:+.1f}% in 5 min, {c1:+.1f}% in 1 hour")
        pts = (0.30 * _scale(accel, 0.8, 2.5) + 0.25 * _scale(r1, 0.9, 1.6)
               + 0.15 * (_scale(r5, 0.9, 1.8) if r5 is not None else 0.3)
               + 0.15 * _scale(turnover, 0.2, 2.0) + 0.15 * (1.0 if 0 < c5 <= 20 and c1 > 0 else 0.0))
        u = s.unique.get("h1")
        status = VERIFIED
        if u:
            reasons.append(f"{u['buyers']} different buyers and {u['sellers']} different sellers in the last hour")
            if u["buyers"] < u["sellers"]:
                pts *= 0.8
        return CategoryScore("volume_momentum", round(mx * min(pts, 1.0), 2), mx, status, reasons)

    def _holders(self, sec: SecurityReport) -> CategoryScore:
        mx = self.w.holders
        top10, top1 = sec.facts.get("top10_pct"), sec.facts.get("top1_pct")
        if top10 is None:
            return CategoryScore("holders", 0.0, mx, UNAVAILABLE, ["Holder data unavailable"])
        sc = self.cfg.security
        pts = 0.6 * (1 - _scale(top10, 15, sc.top10_reject_pct)) + 0.25 * (1 - _scale(top1 or 0, 3, sc.top1_reject_pct))
        reasons = [f"The 10 biggest holders own {top10:.0f}% of all coins; the biggest single one owns {top1 or 0:.1f}%"]
        n = sec.facts.get("holders")
        if n is not None:
            pts += 0.15 * _scale(math.log10(max(n, 1)), math.log10(sc.min_holders), math.log10(sc.min_holders * 20))
            reasons.append(f"{n:,} holders")
        else:
            pts += 0.05
        return CategoryScore("holders", round(mx * min(pts, 1.0), 2), mx, VERIFIED, reasons)

    def _smart(self, sm: dict[str, Any]) -> CategoryScore:
        mx = self.w.smart_money
        if sm.get("status") == UNAVAILABLE:
            return CategoryScore("smart_money", 0.0, mx, UNAVAILABLE, [sm.get("reason") or "Smart-money data unavailable"])
        b, sl = sm["buyers"], sm["sellers"]
        frac = {0: 0.0, 1: 0.4, 2: 0.75}.get(b, 1.0)
        frac = max(0.0, frac - 0.35 * sl)
        reasons = [f"{b} proven top traders are buying and {sl} are selling (out of {sm['tracked_total']} being followed)"]
        return CategoryScore("smart_money", round(mx * frac, 2), mx, VERIFIED, reasons)

    def _social(self, soc: dict[str, Any]) -> CategoryScore:
        mx = self.w.social
        if soc.get("status") == UNAVAILABLE:
            return CategoryScore("social", 0.0, mx, UNAVAILABLE, soc["reasons"] + soc["notes"])
        frac = 0.6 * _scale(soc["ratio"], 1.0, 4.0) + 0.4 * _scale(math.log10(max(soc["mentions_1h"], 1)), 1, 2.5)
        if soc.get("suspicious"):
            frac *= 0.3
        return CategoryScore("social", round(mx * frac, 2), mx, ESTIMATED, soc["reasons"] + soc["notes"])

    def _technical(self, ta: dict[str, Any]) -> CategoryScore:
        mx = self.w.technical
        if not ta.get("available"):
            return CategoryScore("technical", 0.0, mx, UNAVAILABLE, ["Not enough price history yet to read the charts"])
        frac = _scale(ta["agg"], -0.2, 0.6)
        reasons = [f"Of {len(ta['timeframes'])} price charts checked, {ta['aligned']} point up and {ta.get('against', 0)} point down"]
        reasons += ta["bullish"][:3] + ta["bearish"][:3]
        if ta.get("estimated"):
            # charts drawn from the bot's own price checks because the chart feed was unavailable
            return CategoryScore("technical", round(mx * frac, 2), mx, ESTIMATED,
                                 ["Charts built from the bot's own price checks (the chart feed was busy)"] + reasons)
        return CategoryScore("technical", round(mx * frac, 2), mx, VERIFIED, reasons)

    def _security(self, sec: SecurityReport) -> CategoryScore:
        mx = self.w.security
        if sec.verdict == "REJECT":
            return CategoryScore("security", 0.0, mx, VERIFIED, sec.critical[:4])
        pts = max(0.0, mx - 2.5 * len(sec.warnings))
        reasons = (sec.warnings[:4] or ["No warnings"]) + sec.passed[:3]
        return CategoryScore("security", round(pts, 2), mx, VERIFIED, reasons)

    def _market(self, market: dict[str, Any] | None) -> CategoryScore:
        mx = self.w.market
        if not market:
            return CategoryScore("market", 0.0, mx, UNAVAILABLE, ["SOL market data unavailable"])
        h1, h24 = market.get("chg_h1", 0.0), market.get("chg_h24", 0.0)
        frac = 0.5 * _scale(h1, -2.0, 0.5) + 0.5 * _scale(h24, -8.0, 2.0)
        return CategoryScore("market", round(mx * frac, 2), mx, VERIFIED, [f"SOL (the main coin) is {h1:+.1f}% in 1 hour and {h24:+.1f}% in 24 hours"])

    def score(self, snap: TokenSnapshot, sec: SecurityReport, ta: dict[str, Any], sm: dict[str, Any],
              soc: dict[str, Any], market: dict[str, Any] | None) -> ScoreResult:
        cats = [self._liquidity(snap, sec), self._volume(snap), self._holders(sec), self._smart(sm),
                self._social(soc), self._technical(ta), self._security(sec), self._market(market)]
        avail = [c for c in cats if c.status != UNAVAILABLE]
        coverage = sum(c.max_points for c in avail)
        notes: list[str] = []
        raw = sum(c.points for c in avail)
        if self.cfg.scoring.unavailable_policy == "renormalise" and coverage > 0:
            total = raw / coverage * 100
            nice = {"smart_money": "top traders", "social": "social media", "technical": "price charts", "holders": "holders",
                    "market": "overall market"}
            missing = [nice.get(c.name, c.name) for c in cats if c.status == UNAVAILABLE]
            if missing:
                notes.append(f"No data for: {', '.join(missing)}. Those parts were left out, so the score is "
                             f"{raw:.1f} out of a possible {coverage:.0f}, shown as a mark out of 100.")
        else:
            total = raw
        th = self.cfg.scoring.thresholds
        cls = "strong" if total >= th.strong else "potential" if total >= th.potential else "weak" if total >= th.weak else "reject"
        if coverage < self.cfg.scoring.min_coverage:
            notes.append(f"Too little real data to trust this score ({coverage:.0f} of 100 points covered, minimum {self.cfg.scoring.min_coverage}): not tradeable.")
            if cls in ("strong", "potential"):
                cls = "weak"
        if sec.verdict == "REJECT":
            cls = "reject"
            notes.append("Rejected by the security scan regardless of score.")
        return ScoreResult(total=round(total, 1), classification=cls, coverage=coverage, categories=cats, notes=notes)


def features(snap: TokenSnapshot, sec: SecurityReport, ta: dict[str, Any], sm: dict[str, Any],
             score: ScoreResult, market: dict[str, Any] | None, confirmations: int) -> dict[str, float]:
    """Flat numeric record of everything known at decision time. Stored with every evaluation so
    the ML module and backtester can study it later without any look-ahead."""
    v1 = snap.volume.get("h1", 0.0)
    f = {
        "score": score.total, "coverage": score.coverage, "confirmations": float(confirmations),
        "liquidity_log": math.log10(max(snap.liquidity_usd, 1)), "mcap_log": math.log10(max(snap.market_cap or snap.fdv or 1, 1)),
        "age_min": snap.age_min() or 0.0, "vol_h1_log": math.log10(max(v1, 1)),
        "vol_accel": (snap.volume.get("m5", 0.0) * 12 / v1) if v1 > 0 else 0.0,
        "turnover_h1": v1 / snap.liquidity_usd if snap.liquidity_usd > 0 else 0.0,
        "buy_sell_h1": snap.buys("h1") / max(snap.sells("h1"), 1), "buy_sell_m5": snap.buys("m5") / max(snap.sells("m5"), 1),
        "chg_m5": snap.price_change.get("m5", 0.0), "chg_h1": snap.price_change.get("h1", 0.0),
        "chg_h6": snap.price_change.get("h6", 0.0),
        "top10_pct": float(sec.facts.get("top10_pct") or -1), "top1_pct": float(sec.facts.get("top1_pct") or -1),
        "lp_locked_pct": float(sec.facts.get("lp_locked_pct") if sec.facts.get("lp_locked_pct") is not None else -1),
        "roundtrip_loss_pct": float(sec.facts.get("roundtrip_loss_pct") or -1), "warnings": float(len(sec.warnings)),
        "ta_agg": float(ta.get("agg") or 0.0), "ta_aligned": float(ta.get("aligned") or 0),
        "rsi_5m": float(ta.get("rsi_5m") or -1), "atr_pct": float(ta.get("atr_pct") or -1),
        "breakout": float(bool(ta.get("breakout"))), "smart_buyers": float(sm.get("buyers") or 0),
        "smart_sellers": float(sm.get("sellers") or 0), "boosts": float(snap.boosts_active),
        "sol_chg_h1": float((market or {}).get("chg_h1") or 0.0), "sol_chg_h24": float((market or {}).get("chg_h24") or 0.0),
    }
    for c in score.categories:
        f[f"cat_{c.name}"] = c.points / c.max_points if c.max_points and c.status != UNAVAILABLE else -1.0
    return f
