"""The engine: wires every module together and runs the loops.

  scanner  - finds tokens, runs the full analysis pipeline, decides, (maybe) enters
  monitor  - watches open positions and executes exits; processes trade approvals
  tracker  - keeps recording prices of scored tokens (for backtests and ML), housekeeping
  telegram - commands and approval buttons

Pipeline for one token:
  snapshot -> cheap filters -> security scan -> candles + technicals -> smart money -> social
           -> score -> strategy decision -> risk check -> (approval) -> execution
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from .config import LIVE_CONFIRM_PHRASE, Cfg, Secrets, live_allowed
from .db import Database
from .engines import strategy
from .engines.execution import LiveExecutor, PaperExecutor
from .engines import chart_check
from .engines.ml import MLEngine, label_evaluations
from .engines.risk import Portfolio, RiskManager
from .engines.scoring import ScoringEngine, SocialEngine, features
from .engines.security import SecurityScanner
from .engines.signer import SignerError, Wallet
from .engines.smart_money import SmartMoneyTracker
from .engines.technical import analyse
from .http import ProviderError
from .models import LAMPORTS, UNAVAILABLE, ExitAction, TokenSnapshot
from . import cards, messages, styles
from .notify import Notifier
from .providers.chain import Helius, Jupiter, RugCheck, SolanaRPC, XApi
from .providers.dexscreener import DexScreener
from .providers.geckoterminal import GeckoTerminal, resample
from .providers.launches import GraduationFeed
from .updater import UpdateError, Updater, current_version


NURSERY_MAX = 1500           # most brand-new coins remembered at once
NURSERY_PER_CYCLE = 60       # most of them re-checked in one search (two cheap price requests)
NURSERY_EXTRA_MIN = 45       # keep re-checking a quiet coin until it is this much older than the minimum age
NURSERY_RETRY_S = 180        # how soon to look again at a coin that is old enough but still quiet
SAMPLE_EVERY_S = 45          # how often the bot records a promising new coin's price for its own charts
NURSERY_NO_DATA_MIN = 30    # how long to keep asking for a new coin's price before giving up on it
YOUNG_COIN_MIN = 540        # under 9 hours old: 600 one-minute candles already cover its whole life
LAUNCH_POLL_S = 45           # default gap between blockchain checks for newly graduated coins (about 2 per minute appear)
LIVE_CONFIRM_WINDOW_S = 120  # how long the Telegram "Yes, use real money" button stays valid
MODE_RESTART_DELAY_S = 5     # pause before restarting into the other mode, so the reply gets out first
UPDATE_CHECK_S = 600         # how often the bot looks for a newer version of itself
SEARCH_INTERVAL_S = 15      # default gap between searches for new coins (scan.search_interval_s overrides)


def _public_ip() -> str | None:
    """This server's public address, asked from a plain "what is my IP" service (nothing is sent to it)."""
    try:
        import requests
        r = requests.get("https://api.ipify.org", timeout=8)
        return r.text.strip() if r.status_code == 200 and len(r.text) < 64 else None
    except Exception:
        return None


class Engine:
    def __init__(self, cfg: Cfg, secrets: Secrets, db: Database | None = None, providers: dict[str, Any] | None = None):
        self.cfg, self.secrets = cfg, secrets
        self.db = db or Database(cfg.database)
        # Trading style (how picky the bot is): chosen on the dashboard / in Telegram, laid over config.yaml.
        self.style = styles.apply(cfg, self.db.get_setting("style"))
        self._restyling: str | None = None
        p = providers or {}
        rpc_url = secrets.solana_rpc_url or (f"https://mainnet.helius-rpc.com/?api-key={secrets.helius_api_key}"
                                             if secrets.helius_api_key else "")
        self.dex = p.get("dex") or DexScreener()
        self.gecko = p.get("gecko") or GeckoTerminal()
        self.rugcheck = p.get("rugcheck") or RugCheck()
        self.rpc = p.get("rpc") or SolanaRPC(rpc_url)
        self.jupiter = p.get("jupiter") or Jupiter(secrets.jupiter_api_key)
        # new coins read straight from the blockchain (uses the Helius key's private allowance when there is one)
        self.launches = p.get("launches") or GraduationFeed(rpc_url)
        self._launch_polled = 0.0
        self._launch_via: dict[str, str] = {}
        self.helius = p.get("helius") or (Helius(secrets.helius_api_key) if secrets.helius_api_key else None)
        self.x = p.get("x") or (XApi(secrets.x_bearer_token) if secrets.x_bearer_token else None)
        self.notifier = p.get("notifier") or Notifier(secrets.telegram_bot_token, secrets.telegram_chat_id)
        # Self-update from GitHub. Tests pass their own providers, so they never get a real one.
        self.updater: Updater | None = p.get("updater") or (Updater() if providers is None else None)
        self.version = current_version()
        self._update_told: str | None = None
        self._threads: list[threading.Thread] = []
        self._public_host: str | None = None
        self._lookup_ip = p.get("ip_lookup") or _public_ip

        # ---- mode: live only when every safeguard is satisfied, otherwise paper ----
        # What was asked for: the switch (dashboard / Telegram) if it has ever been used, else config.yaml.
        switch = self.db.get_setting("mode_switch")
        self.requested_mode = switch if switch in ("paper", "live") else cfg.mode
        self._restart = p.get("restart") or Updater.restart
        self._live_asked = 0.0
        self._switching: str | None = None
        self.mode, self.wallet, self.mode_notes = "paper", None, []
        if self.requested_mode == "live":
            ok, missing = live_allowed(cfg, secrets, "live")
            if ok:
                try:
                    self.wallet = Wallet(secrets.wallet_private_key)
                    self.mode = "live"
                except SignerError as e:
                    missing = [str(e)]
            if self.mode != "live":
                self.mode_notes = missing
                self.db.alert("critical", "mode", "Live trading requested but NOT enabled: " + "; ".join(missing) + ". Running in paper mode.")
        self.portfolio = Portfolio(cfg, self.db, self.mode)
        self.risk = RiskManager(cfg, self.db, self.portfolio)
        self.executor = (LiveExecutor(cfg, self.jupiter, self.rpc, self.wallet) if self.mode == "live"
                         else p.get("executor") or PaperExecutor(cfg, self.jupiter))
        self.security = SecurityScanner(cfg, self.rugcheck, self.rpc, self.jupiter)
        self.smart = SmartMoneyTracker(cfg, self.db, self.helius)
        self.social = SocialEngine(self.x)
        self.scorer = ScoringEngine(cfg)
        self.ml = MLEngine(cfg, self.db, Path(cfg.database).parent / "models" if cfg.database != ":memory:" else Path("data/models"))

        self.market: dict[str, float] | None = None
        self._hints: dict[str, dict[str, Any]] = {}
        self._sampled: dict[str, float] = {}   # when the bot last recorded each coin's price for its own charts
        self._no_data: dict[str, float] = {}   # coins with no price data yet: mint -> when that was first noticed
        self._seen: set[str] = set()           # every coin glanced at since the bot started
        self._passed: set[str] = set()         # ...and those worth a full analysis
        self._queue: list[tuple[TokenSnapshot, str]] = []     # waiting for a full analysis, best first
        self._queue_lock = threading.Lock()
        self._search: dict[str, Any] = {"last": None, "found": 0}
        self._analysing: str | None = None
        self._analysed = 0
        # Coins spotted at launch that are too young (or too quiet so far) to analyse: mint -> when
        # to look again. Without this a new coin is forgotten as soon as it scrolls off the "newest
        # pools" list, minutes before it is old enough to be checked.
        self._nursery: dict[str, float] = {}
        self._last_equity_rec = 0.0
        self._last_housekeeping = 0.0
        self._last_summary_day = self.db.get_setting("last_summary_day")
        self._sell_retry: dict[int, float] = {}
        self.heartbeat: dict[str, float] = {}
        self._every: dict[str, float] = {}     # how often each loop is meant to run
        self.stop_event = threading.Event()
        self.started_at = time.time()
        self.session_start_equity = self.portfolio.equity()     # "this session" = since the bot last started

    # ------------------------------------------------------------------ utilities
    def alert(self, level: str, kind: str, msg: str, notify: bool = True, rich: str | None = None,
              photo: bytes | None = None, link: tuple[str, str] | None = None) -> None:
        """Log to the dashboard, and optionally message Telegram. `rich` is the formatted Telegram
        wording (with an optional picture); without it the plain message is sent with an icon."""
        self.db.alert(level, kind, msg)
        if notify:
            self.notifier.send(rich or messages.alert(level, msg), photo=photo, link=link)

    # ------------------------------------------------------------------ helpers for messages
    @property
    def practice(self) -> bool:
        return self.mode != "live"

    def _usd(self, sol: float | None) -> float | None:
        return sol * self.sol_usd if sol is not None and self.sol_usd else None

    def _recorded_prices(self, mint: str, since: float, n: int = 160) -> list[float]:
        rows = self.db.query("SELECT price_sol p FROM snapshots WHERE mint=? AND ts>=? AND price_sol>0 ORDER BY ts", (mint, since))
        pts = [r["p"] for r in rows]
        return pts[::max(1, len(pts) // n)]

    def _equity_series(self, hours: float, n: int = 200) -> list[float]:
        rows = self.db.query("SELECT equity_sol e FROM equity WHERE ts>=? ORDER BY ts", (time.time() - hours * 3600,))
        pts = [r["e"] for r in rows]
        return pts[::max(1, len(pts) // n)]

    def _picture(self, fn: Any, **kw: Any) -> bytes | None:
        return cards.safe(fn, **kw) if self.notifier.enabled and cards.available() else None

    def mc_at(self, mint: str, price_sol: float | None) -> float | None:
        """The coin's market cap in dollars when its price was price_sol, worked out from the newest
        recorded reading (market cap moves in step with price, because the number of coins is fixed)."""
        if not price_sol:
            return None
        r = self.db.one("SELECT COALESCE(NULLIF(market_cap, 0), fdv) mc, price_sol p FROM snapshots WHERE mint=? AND price_sol>0 "
                        "AND COALESCE(NULLIF(market_cap, 0), fdv)>0 ORDER BY ts DESC LIMIT 1", (mint,))
        return r["mc"] * price_sol / r["p"] if r else None

    @staticmethod
    def chart_link(mint: str) -> tuple[str, str]:
        """A Telegram button that opens the coin's live chart on DexScreener."""
        return ("📈 View chart on DexScreener", f"https://dexscreener.com/solana/{mint}")

    def live_armed(self) -> bool:
        return self.mode != "live" or bool(self.db.get_setting("live_armed", False))

    def refresh_market(self) -> None:
        if self.market and time.time() - self.market["ts"] < 60:
            return
        try:
            self.market = self.dex.sol_market()
        except ProviderError:
            if self.market and time.time() - self.market["ts"] > 300:
                self.market = None      # too old to trust

    @property
    def sol_usd(self) -> float | None:
        return self.market["price"] if self.market else None

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for name, fn in (("new pool", self.gecko.new_pools), ("trending pool", self.gecko.trending_pools)):
            try:
                for pool in fn():
                    found.setdefault(pool["mint"], name)
                    self._hints[pool["mint"]] = pool
            except ProviderError:
                pass
        for name, fn in (("paid boost", self.dex.boosted), ("new profile", self.dex.profiles)):
            try:
                for m in fn():
                    found.setdefault(m, name)
            except ProviderError:
                pass
        if self.smart.available:
            since = time.time() - self.cfg.smart_money.lookback_min * 60
            for r in self.db.query("SELECT DISTINCT wt.mint FROM wallet_trades wt JOIN wallets w ON w.address=wt.wallet "
                                   "WHERE wt.side='buy' AND wt.ts>=? AND w.score>=?", (since, self.cfg.smart_money.good_wallet_score)):
                found.setdefault(r["mint"], "smart money buy")
        now = time.time()
        for r in self.db.query("SELECT mint FROM tokens WHERE tracked_until>? AND last_eval<?",
                               (now, now - self.cfg.scan.reeval_minutes * 60)):
            found.setdefault(r["mint"], "watch list")
        if now - self._launch_polled >= self._launch_interval():
            self._launch_polled = now
            try:
                for g in self.launches.poll():
                    # straight into the watch list: its price is read on this very search, and the
                    # coin is analysed as soon as it is old enough
                    if g["mint"] not in self._nursery and len(self._nursery) < NURSERY_MAX and g["mint"] not in self._no_data:
                        self._nursery[g["mint"]] = now
                    self._launch_via[g["mint"]] = "pump.fun graduate"
            except ProviderError:
                pass
            if len(self._launch_via) > 4000:
                self._launch_via = dict(list(self._launch_via.items())[-2000:])
        due = sorted((t, m) for m, t in self._nursery.items() if t <= now)[:NURSERY_PER_CYCLE]
        for _, m in due:
            found.setdefault(m, self._launch_via.get(m, "spotted at launch"))
        if len(self._hints) > 3000:
            self._hints = dict(list(self._hints.items())[-1500:])
        return found

    def _nurse(self, s: TokenSnapshot, why: list[str], now: float) -> None:
        """A coin failed the quick checks. If the only problem is that it is young, or still quiet as
        new coins are, remember it and look again later. Give up once it is clearly not going anywhere."""
        age, min_age = s.age_min(), self.cfg.filters.min_age_min
        hopeless = {"too old", "too large to be an early-stage token", "no SOL price"} & set(why)
        if age is None or hopeless or age > min_age + NURSERY_EXTRA_MIN:
            self._nursery.pop(s.mint, None)
            return
        if s.mint not in self._nursery and len(self._nursery) >= NURSERY_MAX:
            return
        # too young: come back the moment it is old enough. Old enough but quiet: try again in a few minutes.
        due = now + (max(30.0, (min_age - age) * 60 + 5) if age < min_age else NURSERY_RETRY_S)
        if self._interesting(s):
            # Promising: keep reading its price about once a minute so the bot has its own chart
            # ready by the time the coin is old enough, whatever the chart feed is doing.
            self._sample(s, now)
            due = min(due, now + SAMPLE_EVERY_S)
        self._nursery[s.mint] = due

    def prefilter(self, s: TokenSnapshot) -> list[str]:
        f = self.cfg.filters
        out = []
        age = s.age_min()
        if s.price_sol is None:
            out.append("no SOL price")
        if s.liquidity_usd < f.min_liquidity_usd:
            out.append("liquidity too low")
        if s.liquidity_usd > f.max_liquidity_usd:
            out.append("too large to be an early-stage token")
        if age is None or age < f.min_age_min:
            out.append("too new to analyse")
        elif age > f.max_age_hours * 60:
            out.append("too old")
        if s.volume.get("h1", 0) < f.min_volume_h1_usd:
            out.append("volume too low")
        if s.buys("h1") + s.sells("h1") < f.min_txns_h1:
            out.append("too few trades")
        return out

    def _interesting(self, s: TokenSnapshot) -> bool:
        """Worth recording a price for: it has a real price and at least half the money in its pool
        that the bot would need before buying."""
        f = self.cfg.filters
        return bool(s.price_usd and s.price_usd > 0 and f.min_liquidity_usd * 0.5 <= s.liquidity_usd <= f.max_liquidity_usd)

    def _sample(self, s: TokenSnapshot, now: float) -> None:
        """Save this price so the bot can draw its own chart later (at most once per SAMPLE_EVERY_S per coin)."""
        if now - self._sampled.get(s.mint, 0.0) >= SAMPLE_EVERY_S:
            self._sampled[s.mint] = now
            self.db.save_snapshot(s)
            if len(self._sampled) > 6000:
                self._sampled = dict(sorted(self._sampled.items(), key=lambda kv: kv[1])[-3000:])

    def own_candles(self, mint: str, hours: float = 10.0) -> Any:
        """One-minute candles built from the prices the bot recorded itself. Rougher than an exchange
        chart (a few price checks per minute, volume shared out from the 5-minute total), so anything
        based on them is labelled an estimate."""
        import pandas as pd
        rows = self.db.query("SELECT ts, price_usd p, vol_m5 v FROM snapshots WHERE mint=? AND ts>? AND price_usd>0 ORDER BY ts",
                             (mint, time.time() - hours * 3600))
        out: list[list[float]] = []
        for r in rows:
            minute, p, v = int(r["ts"] // 60) * 60, float(r["p"]), max(0.0, float(r["v"] or 0.0)) / 5.0
            if out and out[-1][0] == minute:
                c = out[-1]
                c[2], c[3], c[4], c[5] = max(c[2], p), min(c[3], p), p, max(c[5], v)
                continue
            prev = out[-1][4] if out else p
            gap = (minute - out[-1][0]) // 60 - 1 if out else 0
            for k in range(int(gap) if 0 < gap <= 5 else 0):       # short gaps: the price simply held
                out.append([out[-1][0] + 60, prev, prev, prev, prev, v])
            out.append([minute, prev, max(prev, p), min(prev, p), p, v])
        return pd.DataFrame(out, columns=["ts", "open", "high", "low", "close", "volume"])

    def candles(self, pool: str, age_min: float | None = None, mint: str | None = None) -> dict[str, Any]:
        frames: dict[str, Any] = {}
        m1 = None
        try:
            m1 = self.gecko.ohlcv(pool, "minute", 1, 600)
        except ProviderError:
            pass
        if mint and (m1 is None or len(m1) < 30):
            # The chart feed is busy (or has too little history): use the bot's own recorded prices
            # when they give a longer chart.
            own = self.own_candles(mint)
            if len(own) >= 5 and (m1 is None or len(own) > len(m1)):
                m1, frames["source"] = own, "own"
        if m1 is not None:
            frames.update({"1m": m1, "5m": resample(m1, 5), "15m": resample(m1, 15)})
        if m1 is not None and (frames.get("source") == "own" or (age_min is not None and age_min < YOUNG_COIN_MIN)):
            # A coin this young has all of its history inside the 1-minute candles already, so the
            # hourly view is built from them. That saves a request on a tightly limited feed, which
            # lets the bot analyse about twice as many new coins.
            frames["1h"] = resample(m1, 60)
            return frames
        try:
            h1 = self.gecko.ohlcv(pool, "hour", 1, 200)
            frames.update({"1h": h1, "4h": resample(h1, 240)})
        except ProviderError:
            pass
        return frames

    def _robot_trades(self, snap: TokenSnapshot) -> str | None:
        try:
            return chart_check.robot_trades(self.gecko.trades(snap.pair_address))
        except ProviderError:
            return None                          # feed busy: this one check is skipped, the others still apply

    # ------------------------------------------------------------------ evaluation pipeline
    def evaluate(self, snap: TokenSnapshot, via: str) -> dict[str, Any]:
        now = time.time()
        hint = self._hints.get(snap.mint)
        if hint and hint.get("unique"):
            snap.unique = hint["unique"]
        existing = self.db.one("SELECT mint FROM tokens WHERE mint=?", (snap.mint,))
        if not existing:
            self.db.insert("tokens", {"mint": snap.mint, "symbol": snap.symbol, "name": snap.name, "pair_address": snap.pair_address,
                                      "first_seen": now, "discovered_via": via, "first_price_usd": snap.price_usd})
        self.db.save_snapshot(snap)

        sec = self.security.scan(snap)
        ta: dict[str, Any] = {"available": False, "bullish": [], "bearish": []}
        sm: dict[str, Any] = {"status": UNAVAILABLE, "reason": "not checked", "buyers": 0, "sellers": 0}
        soc: dict[str, Any] = {"status": UNAVAILABLE, "reasons": ["not checked"], "notes": []}
        if sec.verdict != "REJECT":
            frames = self.candles(snap.pair_address, snap.age_min(), mint=snap.mint)
            fake = chart_check.check(snap, frames)
            if fake:                             # a chart drawn by a robot is treated like any other failed scam check
                sec.critical.extend(fake)
                sec.verdict = "REJECT"
            ta = analyse(frames)
            if frames.get("source") == "own":
                ta["estimated"] = True          # shown as a rough estimate; see own_candles()
            sm = self.smart.activity_for(snap.mint)
            soc = self.social.analyse(snap)
        score = self.scorer.score(snap, sec, ta, sm, soc, self.market)
        ctx = dict(held=self.portfolio.holds(snap.mint), last_exit_ts=self.portfolio.last_exit(snap.mint), now_ts=now)
        decision = strategy.evaluate_entry(self.cfg, snap, score, sec, ta, sm, soc, **ctx)
        feats = features(snap, sec, ta, sm, score, self.market, len(decision.confirmations))
        ml_prob = self.ml.predict(feats)      # None unless a human has activated a model
        if ml_prob is not None:
            decision = strategy.evaluate_entry(self.cfg, snap, score, sec, ta, sm, soc, ml_prob=ml_prob, **ctx)
        if decision.action == "ENTER":
            # Last look before buying: the coin's individual trades. Only done for coins the bot is
            # about to buy, because the trade feed allows very few requests.
            fake = self._robot_trades(snap)
            if fake:
                sec.critical.append(fake)
                sec.verdict = "REJECT"
                score = self.scorer.score(snap, sec, ta, sm, soc, self.market)
                decision = strategy.evaluate_entry(self.cfg, snap, score, sec, ta, sm, soc, ml_prob=ml_prob, **ctx)
        ta_small = {k: v for k, v in ta.items() if k != "timeframes"}
        ta_small["timeframes"] = {tf: {k: r[k] for k in ("vote", "rsi", "atr_pct", "adx", "breakout", "bars")}
                                  for tf, r in (ta.get("timeframes") or {}).items()}
        eval_id = self.db.insert("evaluations", {
            "mint": snap.mint, "symbol": snap.symbol, "ts": now, "total_score": score.total,
            "classification": score.classification, "coverage": score.coverage, "decision": decision.action,
            "price_usd": snap.price_usd, "price_sol": snap.price_sol, "liquidity_usd": snap.liquidity_usd,
            "market_cap": snap.market_cap or snap.fdv, "age_min": snap.age_min(),
            "breakdown_json": json.dumps(score.to_dict()), "security_json": json.dumps(sec.to_dict()),
            "ta_json": json.dumps(ta_small, default=str), "decision_json": json.dumps(decision.to_dict()),
            "features_json": json.dumps(feats), "snapshot_json": json.dumps(snap.to_dict()),
            "ml_prob": ml_prob, "discovered_via": via, "strategy": self.cfg.strategy.name})
        tracked = now + self.cfg.scan.tracking_hours * 3600 if decision.action != "REJECT" else 0
        next_eval = now if decision.action != "REJECT" else now + (self.cfg.scan.rejected_reeval_minutes - self.cfg.scan.reeval_minutes) * 60
        self.db.execute("UPDATE tokens SET last_eval=?, tracked_until=MAX(tracked_until, ?), decimals=COALESCE(?, decimals), "
                        "pair_address=? WHERE mint=?", (next_eval, tracked, sec.decimals, snap.pair_address, snap.mint))
        result = {"eval_id": eval_id, "snap": snap, "sec": sec, "ta": ta, "score": score, "decision": decision, "sm": sm}
        if score.classification == "strong" and decision.action != "ENTER":
            self.alert("info", "scanner", f"{snap.symbol} scored {score.total:.0f} but was not bought. {decision.rationale}", notify=False)
        if decision.action == "ENTER":
            self.try_enter(result)
        return result

    # ------------------------------------------------------------------ entries
    def _outcome(self, eval_id: int | None, state: str, text: str) -> None:
        """Write down what actually happened after a 'buy' decision, so the dashboard never shows a
        buy that did not take place. state: bought | waiting | held."""
        row = self.db.one("SELECT decision_json FROM evaluations WHERE id=?", (eval_id,)) if eval_id else None
        if not row:
            return
        d = json.loads(row["decision_json"] or "{}")
        d.update(outcome=state, outcome_text=text)
        self.db.execute("UPDATE evaluations SET decision_json=? WHERE id=?", (json.dumps(d), eval_id))

    def _held(self, eval_id: int | None, sym: str, why: str, level: str, cat: str) -> bool:
        self.alert(level, cat, f"{sym}: wanted to buy but did not. Reason: {why}", notify=False)
        self._outcome(eval_id, "held", "Not bought: " + why)
        return False

    def try_enter(self, r: dict[str, Any]) -> None:
        snap, dec, sec = r["snap"], r["decision"], r["sec"]
        if not self.live_armed():
            self._held(r["eval_id"], snap.symbol, "real-money buying is switched off", "info", "entry")
            return
        rs = self.risk.status()
        if not rs["can_open"]:
            self._held(r["eval_id"], snap.symbol, rs["reasons"][0], "info", "risk")
            return
        if not self.sol_usd:
            self._held(r["eval_id"], snap.symbol, "the price of SOL could not be read", "warning", "data")
            return
        size, notes = self.risk.size(dec.stop_pct, snap.liquidity_usd, self.sol_usd)
        if size <= 0:
            self._held(r["eval_id"], snap.symbol, notes[-1], "info", "risk")
            return
        payload = {"mint": snap.mint, "symbol": snap.symbol, "size_sol": size, "stop_pct": dec.stop_pct, "tps": dec.take_profit,
                   "decimals": sec.decimals, "atr_pct": r["ta"].get("atr_pct"), "eval_id": r["eval_id"],
                   "ref_price_sol": snap.price_sol, "score": r["score"].total, "confirmations": dec.confirmations,
                   "size_notes": notes}
        if self.cfg.strategy.manual_approval:
            if self.db.one("SELECT 1 x FROM approvals WHERE mint=? AND status='pending'", (snap.mint,)):
                return
            aid = self.db.insert("approvals", {"mint": snap.mint, "symbol": snap.symbol, "created": time.time(),
                                               "expires": time.time() + self.cfg.strategy.approval_timeout_s,
                                               "status": "pending", "payload_json": json.dumps(payload)})
            self.db.alert("info", "approval", f"Approval needed: buy {size} SOL of {snap.symbol} (score {r['score'].total:.0f})")
            self.notifier.send(messages.approval(symbol=snap.symbol, score=r["score"].total, size_sol=size, stop_pct=dec.stop_pct,
                                                 reasons=dec.confirmations),
                               buttons=[("✅ Yes, buy it", f"approve:{aid}"), ("❌ No, skip it", f"reject:{aid}")])
            self._outcome(r["eval_id"], "waiting", "Waiting for you to say yes or no")
            return
        self.execute_entry(payload)

    def execute_entry(self, p: dict[str, Any]) -> bool:
        mint, sym = p["mint"], p["symbol"]
        eid = p.get("eval_id")
        if self.risk.killed or not self.live_armed():
            return self._held(eid, sym, "buying is stopped", "info", "entry")
        if self.portfolio.holds(mint):
            return self._held(eid, sym, "the bot already holds this coin", "info", "entry")
        rs = self.risk.status()
        if not rs["can_open"]:
            return self._held(eid, sym, rs["reasons"][0], "info", "risk")
        # Always trade on a fresh price: re-read the market right before sending the order.
        try:
            self.refresh_market()
            snap = self.dex.snapshots([mint], self.sol_usd).get(mint)
        except ProviderError:
            snap = None
        if not snap or not snap.price_sol or snap.data_age_s() > self.cfg.filters.max_data_age_s:
            return self._held(eid, sym, "no up-to-date price was available at the moment of buying", "warning", "data")
        if snap.price_sol > p["ref_price_sol"] * 1.08:
            return self._held(eid, sym, f"the price jumped {(snap.price_sol / p['ref_price_sol'] - 1) * 100:.0f}% in the seconds before buying, "
                                         "so the bot did not chase it", "info", "entry")
        if snap.liquidity_usd < self.cfg.filters.min_liquidity_usd:
            return self._held(eid, sym, "the money in its pool dropped just before buying", "warning", "entry")
        key = f"buy:{mint}:{p['eval_id']}"
        if self.db.one("SELECT 1 x FROM trades WHERE idempotency_key=?", (key,)):
            return False
        fill = self.executor.buy(mint, p["size_sol"], snap.price_sol, p["decimals"])
        if not fill.ok:
            if fill.fee_sol:
                self.portfolio.charge_fee(fill.fee_sol)
            return self._held(eid, sym, f"the order did not go through ({fill.error})", "warning", "execution")
        self.portfolio.open(fill, symbol=sym, decimals=p["decimals"], stop_pct=p["stop_pct"], tps=p["tps"],
                            liquidity_usd=snap.liquidity_usd, atr_pct=p.get("atr_pct"), evaluation_id=p["eval_id"],
                            strategy=self.cfg.strategy.name, reason="; ".join(p.get("confirmations", [])[:6]), key=key)
        self._outcome(eid, "bought", f"Bought with {fill.sol_amount:.3f} SOL")
        targets = [t["gain_pct"] for t in p.get("tps") or [] if t.get("gain_pct") is not None]
        facts = dict(symbol=sym, spent_sol=fill.sol_amount, spent_usd=self._usd(fill.sol_amount), score=p.get("score", 0),
                     stop_pct=p["stop_pct"], targets=targets, practice=self.practice,
                     mc_usd=(snap.market_cap or snap.fdv or 0) * fill.price_sol / snap.price_sol or None)
        chart = self.gecko.cached_closes(snap.pair_address) if getattr(snap, "pair_address", None) else []
        self.alert("trade", "buy", f"BOUGHT {sym}{' (practice)' if self.practice else ''}: spent {fill.sol_amount:.3f} SOL. Score {p.get('score', 0):.0f}. "
                                   f"Will sell automatically if it drops {p['stop_pct']:.0f}%.",
                   rich=messages.bought(reasons=p.get("confirmations", []), **facts),
                   photo=self._picture(cards.buy_card, prices=chart or self._recorded_prices(mint, time.time() - 3 * 3600), **facts),
                   link=self.chart_link(mint))
        return True

    def process_approvals(self) -> None:
        now = time.time()
        for a in self.db.query("SELECT * FROM approvals WHERE status IN ('pending','approved')"):
            if a["status"] == "pending" and now > a["expires"]:
                self.db.update("approvals", a["id"], {"status": "expired"})
            elif a["status"] == "approved":
                ok = self.execute_entry(json.loads(a["payload_json"]))
                self.db.update("approvals", a["id"], {"status": "executed" if ok else "cancelled"})

    def decide_approval(self, approval_id: int, approve: bool) -> str:
        a = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not a or a["status"] != "pending":
            return "That approval is no longer open."
        if time.time() > a["expires"]:
            self.db.update("approvals", approval_id, {"status": "expired"})
            return "Too late: the approval expired."
        self.db.update("approvals", approval_id, {"status": "approved" if approve else "rejected"})
        return f"{'Approved' if approve else 'Rejected'}: {a['symbol']}"

    # ------------------------------------------------------------------ exits
    def sell(self, pos: dict[str, Any], action: ExitAction, ref_price: float) -> bool:
        amount = int(pos["tokens_remaining_raw"] * min(action.fraction, 1.0))
        if action.fraction >= 0.999:
            amount = pos["tokens_remaining_raw"]
        if amount <= 0:
            return False
        urgent = action.kind in ("stop", "trail", "liquidity", "security", "emergency", "manual")
        fill = self.executor.sell(pos["mint"], amount, ref_price, pos["decimals"], urgent=urgent)
        if not fill.ok:
            if fill.fee_sol:
                self.portfolio.charge_fee(fill.fee_sol)
            self.alert("warning", "execution", f"{pos['symbol']}: tried to sell but the order did not go through ({fill.error}). Will try again.", notify=urgent)
            return False
        key = f"sell:{pos['id']}:{action.kind}:{action.tp_index}:{int(time.time() * 1000)}"
        closed, pnl = self.portfolio.apply_sell(pos, fill, action.reason, key)
        sym, now = pos["symbol"], time.time()
        prices = self._recorded_prices(pos["mint"], pos["opened_at"]) if self.notifier.enabled else []
        prices = [pos["entry_price_sol"]] + prices + [fill.price_sol]
        mcs = dict(mc_buy=self.mc_at(pos["mint"], pos["entry_price_sol"]), mc_sell=self.mc_at(pos["mint"], fill.price_sol))
        if closed:
            row = self.db.one("SELECT realised_pnl_sol, cost_sol, proceeds_sol FROM positions WHERE id=?", (pos["id"],))
            self.risk.on_close(row["realised_pnl_sol"])
            res, pct = row["realised_pnl_sol"], row["realised_pnl_sol"] / row["cost_sol"] * 100
            self.alert("trade", "sell", f"SOLD ALL {sym}: result {res:+.4f} SOL ({pct:+.1f}%) - {action.reason}",
                       rich=messages.sold(symbol=sym, pnl_sol=res, pnl_pct=pct, pnl_usd=self._usd(res), held_s=now - pos["opened_at"],
                                          reason=action.reason, balance_sol=self.portfolio.equity(), practice=self.practice, **mcs),
                       photo=self._picture(cards.sell_card, symbol=sym, prices=prices, entry_price=pos["entry_price_sol"], pnl_sol=res,
                                           pnl_pct=pct, pnl_usd=self._usd(res), cost_sol=row["cost_sol"], back_sol=row["proceeds_sol"],
                                           held_s=now - pos["opened_at"], practice=self.practice, **mcs),
                       link=self.chart_link(pos["mint"]))
        else:
            cost_share = fill.sol_amount - fill.fee_sol - pnl
            pct = pnl / cost_share * 100 if cost_share > 0 else None
            self.alert("trade", "sell", f"SOLD part of {sym}: {fill.sol_amount:.3f} SOL ({pnl:+.4f} SOL) - {action.reason}",
                       rich=messages.sold_part(symbol=sym, got_sol=fill.sol_amount, pnl_sol=pnl, pnl_pct=pct, pnl_usd=self._usd(pnl),
                                               reason=action.reason, practice=self.practice, **mcs),
                       photo=self._picture(cards.sell_card, symbol=sym, prices=prices, entry_price=pos["entry_price_sol"], pnl_sol=pnl,
                                           pnl_pct=pct or 0.0, pnl_usd=self._usd(pnl), cost_sol=max(cost_share, 0.0),
                                           back_sol=fill.sol_amount, held_s=now - pos["opened_at"], practice=self.practice, partial=True, **mcs), link=self.chart_link(pos["mint"]))
        return True

    def _fallback_price(self, pos: dict[str, Any]) -> float | None:
        """Second price source: what Jupiter would actually pay for the whole position right now."""
        try:
            q = self.jupiter.quote_sell(pos["mint"], pos["tokens_remaining_raw"])
            return (q["out_amount"] / LAMPORTS) / (pos["tokens_remaining_raw"] / 10 ** pos["decimals"])
        except ProviderError:
            return None

    def monitor_cycle(self) -> None:
        self.process_approvals()
        positions = self.portfolio.open_positions()
        now = time.time()
        if positions:
            self.refresh_market()
            try:
                snaps = self.dex.snapshots([p["mint"] for p in positions], self.sol_usd)
            except ProviderError:
                snaps = {}
            for pos in positions:
                self._manage(pos, snaps.get(pos["mint"]), now)
        if now - self._last_equity_rec >= 60:
            if self.mode == "live":
                try:
                    self.portfolio.sync_cash(self.rpc.sol_balance(self.wallet.address))
                except ProviderError:
                    pass
            self.refresh_market()
            self.portfolio.record_equity(self.sol_usd)
            self._last_equity_rec = now

    def _manage(self, pos: dict[str, Any], snap: TokenSnapshot | None, now: float) -> None:
        if pos["status"] == "stuck":          # written off: keep trying to salvage it, slowly
            if now - self._sell_retry.get(pos["id"], 0) > 300:
                self._sell_retry[pos["id"]] = now
                price = self._fallback_price(pos)
                if price:
                    self.db.update("positions", pos["id"], {"status": "open"})
                    self.sell(pos, ExitAction(1.0, "Salvaged after data outage", "emergency"), price)
            return
        price = snap.price_sol if snap and snap.price_sol else None
        liq = snap.liquidity_usd if snap else None
        if price is None:
            price = self._fallback_price(pos)
            outage_min = (now - (pos["last_seen"] or pos["opened_at"])) / 60
            if price is None:
                if outage_min >= self.cfg.exits.data_outage_exit_min:
                    self.portfolio.write_off(pos, "No price and no sell route: valued at zero")
                    self.alert("critical", "position", f"{pos['symbol']}: no market data and no sell route for {outage_min:.0f} min. "
                                                       "Position valued at zero; the bot will keep trying to sell.")
                return
            if outage_min >= self.cfg.exits.data_outage_exit_min:
                self.sell(pos, ExitAction(1.0, f"Market data unavailable for {outage_min:.0f} min", "emergency"), price)
                return
        critical: list[str] = []
        extra: dict[str, Any] = {}
        if snap and now - (pos["last_security_check"] or 0) > self.cfg.exits.security_recheck_min * 60:
            extra["last_security_check"] = now
            rep = self.security.scan(snap, sell_test=False)
            # only act on findings that are hard evidence, not on the report being unavailable
            critical = [c for c in rep.critical if "could not be verified" not in c and "decimals unknown" not in c]
            # A coin the bot already holds is sold if its trading now looks robot-made. The chart-shape
            # test is left out here: it is right about 99 times in 100, which is fine for refusing a
            # buy but would add up to wrongly selling good coins when repeated every few minutes.
            fake = self._robot_trades(snap)
            critical += chart_check.check(snap, {}) + ([fake] if fake else [])
        sm = self.smart.activity_for(pos["mint"]) if self.smart.available else {}
        actions, upd = strategy.evaluate_exit(
            self.cfg, pos, price=price, liquidity_usd=liq, chg_m5=snap.price_change.get("m5") if snap else None,
            buys_m5=snap.buys("m5") if snap else 0, sells_m5=snap.sells("m5") if snap else 0, now_ts=now,
            smart_sellers=sm.get("sellers", 0) if sm.get("status") != UNAVAILABLE else 0, security_critical=critical)
        if "tp" in upd:
            extra["tp_json"] = json.dumps(upd.pop("tp"))
        self.portfolio.mark(pos["id"], price, {**upd, **extra})
        for a in actions:
            if not self.sell(pos, a, price) and a.kind == "tp":
                # the take-profit didn't fill: un-tick it so it is retried
                tps = pos["tp"]
                self.db.update("positions", pos["id"], {"tp_json": json.dumps(tps)})

    def close_all(self, reason: str) -> int:
        n = 0
        for pos in self.portfolio.open_positions():
            price = pos["last_price_sol"] or self._fallback_price(pos) or 0.0
            n += bool(self.sell(pos, ExitAction(1.0, reason, "manual"), price))
        return n

    # ------------------------------------------------------------------ scan loop
    # Searching is two jobs that each run all the time, so a slow analysis never stops the search:
    #   search_cycle()  - cheap: find coins, read their prices, keep the ones worth a closer look
    #   analyse_next()  - slow: fully analyse the best waiting coin, one at a time, non-stop
    def _recently_analysed(self, mint: str, now: float) -> bool:
        return self.db.one("SELECT 1 x FROM tokens WHERE mint=? AND last_eval>?",
                           (mint, now - self.cfg.scan.reeval_minutes * 60)) is not None

    def search_cycle(self) -> int:
        """Find coins and queue the promising ones. Returns how many are waiting to be analysed."""
        self.refresh_market()
        self.smart.poll()
        found = self.discover()
        now = time.time()
        fresh = [m for m in found if not self._recently_analysed(m, now)]
        self._search = {"last": now, "found": len(found)}
        if not fresh:
            return len(self._queue)
        try:
            snaps = self.dex.snapshots(fresh[:150], self.sol_usd)
        except ProviderError as e:
            self.alert("warning", "data", f"Market data feed failed: {e}", notify=False)
            return len(self._queue)
        for m in fresh[:150]:
            if m in snaps:
                self._no_data.pop(m, None)
                continue
            # No price data. A coin seconds old is often not on the price feed yet, so keep asking
            # for a while; if it never shows up (or it vanished), stop.
            first = self._no_data.setdefault(m, now)
            if now - first > NURSERY_NO_DATA_MIN * 60:
                self._nursery.pop(m, None)                  # the entry in _no_data stays, so it is not picked up again
            elif m in self._nursery or len(self._nursery) < NURSERY_MAX:
                self._nursery[m] = now + 90
        if len(self._no_data) > 8000:
            self._no_data = dict(sorted(self._no_data.items(), key=lambda kv: kv[1])[-4000:])
        cands = []
        for s in snaps.values():
            self._seen.add(s.mint)
            why = self.prefilter(s)
            if not why:
                self._sample(s, now)
                self._passed.add(s.mint)
                cands.append((s, found.get(s.mint, "scan")))
                # keep hold of it until it has really been analysed, even if it leaves every list
                if s.mint in self._nursery or len(self._nursery) < NURSERY_MAX:
                    self._nursery[s.mint] = now + 20
            else:
                self._nurse(s, why, now)
        if len(self._seen) > 50000:
            self._seen, self._passed = set(list(self._seen)[-25000:]), set(list(self._passed)[-25000:])
        cands.sort(key=lambda c: -c[0].volume.get("h1", 0))
        with self._queue_lock:
            self._queue = cands            # always the freshest prices; busiest coins first
        return len(cands)

    def analyse_next(self) -> dict[str, Any] | None:
        """Fully analyse the best waiting coin. Returns its result, or None when nothing is waiting."""
        now = time.time()
        with self._queue_lock:
            pick = None
            while self._queue and pick is None:
                s, via = self._queue.pop(0)
                # skip prices that have gone stale while waiting (the next search re-reads them)
                if s.data_age_s(now) <= self.cfg.filters.max_data_age_s and not self._recently_analysed(s.mint, now):
                    pick = (s, via)
        if pick is None:
            return None
        s, via = pick
        self._nursery.pop(s.mint, None)
        self._analysing = s.symbol
        try:
            return self.evaluate(s, via)
        except ProviderError as e:
            self.alert("warning", "data", f"{s.symbol}: analysis failed ({e})", notify=False)
            return None
        finally:
            self._analysing = None
            self._analysed += 1

    def scan_cycle(self) -> list[dict[str, Any]]:
        """One search followed by its analyses, in order. The live bot runs the two parts as
        separate always-on jobs; this combined form is for tests and one-off runs."""
        self.search_cycle()
        out = []
        for _ in range(self.cfg.scan.max_evals_per_cycle):
            if self.stop_event.is_set():
                break
            r = self.analyse_next()
            if r is None and not self._queue:
                break
            if r is not None:
                out.append(r)
        return out

    # ------------------------------------------------------------------ tracking + housekeeping
    def tracking_cycle(self) -> None:
        now = time.time()
        mints = [r["mint"] for r in self.db.query("SELECT mint FROM tokens WHERE tracked_until>? LIMIT 300", (now,))]
        if mints:
            self.refresh_market()
            try:
                for s in self.dex.snapshots(mints, self.sol_usd).values():
                    self.db.save_snapshot(s)
            except ProviderError:
                pass
        if now - self._last_housekeeping > 900:
            self._last_housekeeping = now
            label_evaluations(self.cfg, self.db, now)
            self._discover_winner_wallets()
            self.db.execute("DELETE FROM alerts WHERE ts<?", (now - 14 * 86400,))
            # recorded prices of coins that were never analysed are only useful for a few hours
            self.db.execute("DELETE FROM snapshots WHERE ts<? AND mint NOT IN (SELECT mint FROM tokens)", (now - 12 * 3600,))
        self._daily_summary(now)

    def _discover_winner_wallets(self) -> None:
        if not self.smart.available:
            return
        done = set(self.db.get_setting("winner_mints", []))
        rows = self.db.query("SELECT t.mint, t.pair_address, t.first_price_usd, (SELECT price_usd FROM snapshots s WHERE s.mint=t.mint "
                             "ORDER BY ts DESC LIMIT 1) last FROM tokens t WHERE t.first_price_usd>0 AND t.pair_address IS NOT NULL")
        for r in rows:
            if r["mint"] in done or not r["last"] or r["last"] < 3 * r["first_price_usd"]:
                continue
            try:
                n = self.smart.discover_from_winner(r["pair_address"])
                done.add(r["mint"])
                if n:
                    self.alert("info", "smart_money", f"Added {n} early buyers of a 3x token as candidate wallets", notify=False)
            except ProviderError:
                break
            break   # one per housekeeping pass keeps API use low
        self.db.set_setting("winner_mints", sorted(done)[-2000:])

    def _daily_summary(self, now: float) -> None:
        day = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
        if self._last_summary_day == day:
            return
        first_run = self._last_summary_day is None
        self._last_summary_day = day
        self.db.set_setting("last_summary_day", day)
        if first_run:
            return
        st, rs = self.portfolio.stats(), self.risk.status(now)
        wr = f"{st['win_rate'] * 100:.0f}%" if st["win_rate"] is not None else "n/a"
        facts = dict(practice=self.practice, equity_sol=rs["equity"], equity_usd=self._usd(rs["equity"]), day_pct=rs["day_pct"],
                     realised_sol=st["realised_pnl_sol"], win_rate=st["win_rate"], closed=st["closed_positions"],
                     open_positions=rs["open_positions"], trades=st["total_trades"])
        self.alert("info", "summary", f"Daily summary ({self.mode}): equity {rs['equity']:.3f} SOL, realised {st['realised_pnl_sol']:+.3f} SOL, "
                                      f"open positions {rs['open_positions']}, win rate {wr}, trades {st['total_trades']}",
                   rich=messages.daily(**facts),
                   photo=self._picture(cards.equity_card, title="Daily summary", subtitle="Total value, last 7 days",
                                       equity=self._equity_series(24 * 7), total_sol=rs["equity"], total_usd=self._usd(rs["equity"]),
                                       change_pct=rs["day_pct"], practice=self.practice, stats=self._card_stats(st, rs)))

    def _card_stats(self, st: dict[str, Any], rs: dict[str, Any]) -> list[tuple[str, str, Any]]:
        banked = st["realised_pnl_sol"]
        return [("Today", cards.pct(rs["day_pct"], 2), cards.GOOD if rs["day_pct"] > 0 else cards.BAD if rs["day_pct"] < 0 else None),
                ("Profit banked", cards.sol(banked, 3, True), cards.GOOD if banked > 0 else cards.BAD if banked < 0 else None),
                ("Winning trades", f"{st['win_rate'] * 100:.0f}%" if st["win_rate"] is not None else "n/a", None),
                ("Coins held", str(rs["open_positions"]), None)]

    # ------------------------------------------------------------------ telegram handlers
    def on_command(self, cmd: str) -> Any:
        """Returns the reply text, or (text, picture) when a chart goes with it."""
        if cmd == "/stop":
            self.risk.kill("Stopped from Telegram")
            return "🛑 <b>EMERGENCY STOP is on.</b>\nThe bot will not buy anything new. Coins it holds are still protected by their loss limits.\n\nSend /resume to let it buy again."
        if cmd == "/resume":
            self.risk.resume()
            return "▶️ <b>Trading resumed.</b> The bot can buy again."
        if cmd in ("/start", "/help", "/menu"):
            return messages.started(self.practice) + "\n\n" + messages.HELP if cmd == "/start" else messages.HELP
        if cmd == "/status":
            rs, st = self.risk.status(), self.portfolio.stats()
            start = self.portfolio.starting
            text = messages.status(practice=self.practice, equity_sol=rs["equity"], equity_usd=self._usd(rs["equity"]), day_pct=rs["day_pct"],
                                   total_pct=(rs["equity"] / start - 1) * 100 if start else None, open_positions=rs["open_positions"],
                                   realised_sol=st["realised_pnl_sol"], win_rate=st["win_rate"], closed=st["closed_positions"],
                                   can_open=rs["can_open"], reason=(rs["reasons"] or [""])[0], killed=self.risk.killed)
            return text, self._picture(cards.equity_card, title="Memebot status", subtitle="Total value, last 24 hours",
                                       equity=self._equity_series(24), total_sol=rs["equity"], total_usd=self._usd(rs["equity"]),
                                       change_pct=rs["day_pct"], practice=self.practice, stats=self._card_stats(st, rs))
        if cmd == "/live":
            if self.mode == "live":
                return "💵 The bot is already using <b>real money</b>. Send /practice to go back to pretend money."
            ready = self.live_ready()
            if not ready["ok"]:
                return messages.live_not_ready(ready["missing"])
            self._live_asked = time.time()
            try:
                balance = self.rpc.sol_balance(ready["wallet"])
            except Exception:          # the balance is only shown for information: never block on it
                balance = None
            return {"text": messages.live_confirm(ready["wallet"], balance, bool(self.cfg.strategy.manual_approval), styles.STYLES[self.style]["label"]),
                    "buttons": [("💵 Yes, use real money", "golive:yes"), ("Cancel", "golive:no")]}
        if cmd == "/style":
            return {"text": messages.style_menu(self.style),
                    "buttons": [(f"{s['icon']} {s['label']}", f"style:{k}") for k, s in styles.STYLES.items()]}
        if cmd == "/practice":
            return self.switch_mode("paper", "Telegram")[1]
        if cmd == "/dashboard":
            url = self.dashboard_url()
            if not url:
                return "🖥 I could not work out the dashboard's address. Add DASHBOARD_URL=http://your-address:port to .env and restart."
            return {"text": messages.dashboard(url), "link": ("🖥 Open dashboard", url)}
        if cmd == "/version":
            return self.version_text()
        if cmd == "/trades":
            rows = self.db.query("SELECT symbol, realised_pnl_sol, cost_sol, opened_at, closed_at FROM positions "
                                 "WHERE status='closed' AND mode=? ORDER BY closed_at DESC LIMIT 8", (self.mode,))
            return messages.trades(rows, self.sol_usd, self.practice)
        if cmd == "/holding":
            rows, now = [], time.time()
            for p in self.portfolio.open_positions():
                cost = p["cost_sol"] * p["tokens_remaining_raw"] / p["tokens_raw"]
                value = p["tokens_remaining_raw"] / 10 ** p["decimals"] * (p["last_price_sol"] or 0)
                rows.append({"symbol": p["symbol"], "size_sol": cost, "pnl_sol": value - cost,
                             "pnl_pct": (value / cost - 1) * 100 if cost else None, "held_s": now - p["opened_at"],
                             "mc_buy": self.mc_at(p["mint"], p["entry_price_sol"]), "mc_now": self.mc_at(p["mint"], p["last_price_sol"])})
            return messages.holding(rows, self.practice)
        return None

    def on_callback(self, data: str) -> str | None:
        kind, _, ident = data.partition(":")
        if kind in ("approve", "reject") and ident.isdigit():
            return self.decide_approval(int(ident), kind == "approve")
        if kind == "style":
            return self.set_style(ident, "Telegram")[1]
        if kind == "golive":
            if ident != "yes":
                self._live_asked = 0.0
                return "Cancelled. Still using pretend money."
            if self._switching:
                return "⏳ Already switching. The bot will be back in under a minute."
            if self.mode != "live" and time.time() - self._live_asked > LIVE_CONFIRM_WINDOW_S:
                return "That button has expired. Send /live again if you still want real money."
            self._live_asked = 0.0
            return self.switch_mode("live", "Telegram")[1]
        if kind == "cmd" and ident in ("/status", "/trades", "/holding", "/help", "/dashboard"):     # quick-view buttons only
            return self.on_command(ident)
        return None

    # ------------------------------------------------------------------ practice <-> real money switch
    def live_ready(self) -> dict[str, Any]:
        """Is everything in place for real money? The wallet key and the written confirmation still
        have to be put in .env by hand, once: the switch can never work without them."""
        s, missing, wallet = self.secrets, [], None
        if not s.wallet_private_key:
            missing.append("WALLET_PRIVATE_KEY is empty in .env (the private key of the bot's own wallet)")
        else:
            try:
                wallet = self.wallet.address if self.wallet else Wallet(s.wallet_private_key).address
            except SignerError as e:
                missing.append(str(e))
        if s.live_confirm != LIVE_CONFIRM_PHRASE:
            missing.append(f"LIVE_TRADING_CONFIRM in .env must be {LIVE_CONFIRM_PHRASE}")
        if not s.dashboard_password:
            missing.append("DASHBOARD_PASSWORD is empty in .env")
        return {"ok": not missing, "missing": missing, "wallet": wallet}

    def switch_mode(self, target: str, source: str) -> tuple[bool, str]:
        """Switch between practice and real money. The bot restarts itself into the other mode a few
        seconds later. Safe to call twice (a repeated button press changes nothing)."""
        if target not in ("paper", "live"):
            return False, "Unknown mode."
        if self._switching:
            return True, "⏳ Already switching. The bot will be back in under a minute."
        if target == self.mode and target == self.requested_mode:
            return True, ("💵 Already using <b>real money</b>." if target == "live" else "🧪 Already in <b>practice mode</b> (pretend money).")
        if target == "live":
            ready = self.live_ready()
            if not ready["ok"]:
                return False, messages.live_not_ready(ready["missing"])
        self.db.set_setting("mode_switch", target)
        self.db.set_setting("live_armed", target == "live")      # confirming the switch IS the arming step
        self.requested_mode, self._switching = target, target
        if target == "live":
            self.db.alert("critical", "mode", f"REAL-MONEY mode switched on from {source}. The bot is restarting and can then spend real money.")
            text = ("💵 <b>Switching to REAL MONEY.</b>\nThe bot restarts and is back in under a minute. "
                    "Practice trades are kept and paused.\n\nSend /practice to go back, or /stop to block all buying.")
        else:
            self.db.alert("warning", "mode", f"Practice mode switched on from {source}. The bot is restarting with pretend money.")
            held = len(self.portfolio.open_positions()) if self.mode == "live" else 0
            text = ("🧪 <b>Switching to practice mode.</b>\nThe bot restarts and is back in under a minute. It will not spend real money."
                    + (f"\n\n⚠️ It still holds {held} real coin(s). In practice mode it does NOT watch or sell them: "
                       f"sell them yourself in your wallet, or switch back to real money." if held else ""))
        threading.Thread(target=self._restart_soon, name="mode-switch", daemon=True).start()
        return True, text

    def set_style(self, name: str, source: str) -> tuple[bool, str]:
        """Change how picky the bot is. It restarts itself with the new rules a few seconds later."""
        if not styles.valid(name):
            return False, "Unknown trading style."
        if self._restyling or self._switching:
            return True, "⏳ Already restarting. The bot will be back in under a minute."
        s = styles.STYLES[name]
        if name == self.style:
            return True, f"{s['icon']} Already on <b>{s['label']}</b>."
        self.db.set_setting("style", name)
        self._restyling = name
        self.db.alert("warning", "style", f"Trading style changed to {s['label']} from {source}. The bot is restarting with the new rules.")
        threading.Thread(target=self._restart_soon, name="style-switch", daemon=True).start()
        return True, (f"{s['icon']} <b>Trading style: {s['label']}</b>\n{messages.esc(s['blurb'])}\n\n"
                      "The bot restarts and is back in under a minute. Scam checks and loss limits stay exactly the same.")

    def _restart_soon(self) -> None:
        time.sleep(MODE_RESTART_DELAY_S if self._restart is Updater.restart else 0)
        self._quiesce()
        self._restart()

    # ------------------------------------------------------------------ dashboard link
    def dashboard_url(self) -> str | None:
        """The address to open the dashboard from a phone. DASHBOARD_URL in .env wins; otherwise the
        server's own public address and the port the hosting panel gave it."""
        fixed = os.environ.get("DASHBOARD_URL", "").strip()
        if fixed.startswith(("http://", "https://")) and len(fixed) < 200:
            return fixed.rstrip("/")
        port = int(self.cfg.dashboard.port)
        for var in ("SERVER_PORT", "PORT"):
            if os.environ.get(var, "").strip().isdigit():
                port = int(os.environ[var])
                break
        if not self._public_host:
            for candidate in (os.environ.get("SERVER_IP", "").strip(), None):
                host = candidate if candidate is not None else self._lookup_ip()
                try:
                    if host and ipaddress.ip_address(host).is_global:
                        self._public_host = host
                        break
                except ValueError:
                    continue
        if not self._public_host:
            return None
        host = f"[{self._public_host}]" if ":" in self._public_host else self._public_host
        return f"http://{host}:{port}"

    # ------------------------------------------------------------------ self-update
    def version_text(self) -> str:
        u = self.updater
        if not u or not u.enabled:
            return f"🧩 Version <b>{messages.esc(self.version)}</b>\nAutomatic updates are off" + (f" ({u.off_reason})." if u else ".")
        extra = (f"\n⬆️ Version {messages.esc(u.available)} is ready. It installs when you restart the server." if u.available
                 else f"\n⚠️ Version {messages.esc(u.failed)} failed its checks and was not installed." if u.failed else "\nThis is the newest version.")
        return f"🧩 Version <b>{messages.esc(self.version)}</b>\nUpdates itself from GitHub ({messages.esc(u.repo)}).{extra}"

    def update_cycle(self, at_start: bool = False) -> bool:
        """Look for a newer version; install it and restart if there is one. Returns True only in tests
        (a real restart never returns). In real-money mode a running bot never replaces itself: the
        update waits until you restart the server yourself, so no code changes under an open trade
        without you being there."""
        u = self.updater
        if not u or not u.enabled:
            return False
        u.last_check = time.time()
        try:
            remote = u.remote_version()
            u.last_error = ""
        except (UpdateError, Exception) as e:      # no connection, repository not there yet...: just try again later
            u.last_error = str(e)[:200]
            return False
        if not u.newer(remote) or remote == u.failed:
            u.available = None if not u.newer(remote) else u.available
            return False
        if self.mode == "live" and not at_start:
            u.available = remote
            if self._update_told != remote:
                self._update_told = remote
                self.alert("info", "update", f"Version {remote} is ready. In real-money mode the bot does not replace itself while running: "
                                             f"restart the server on Wispbyte when you want to install it.")
            return False
        try:
            staging = u.stage(remote)
            if not at_start:
                self.alert("info", "update", f"Installing version {remote} (was {self.version}). The bot restarts itself and is back in under a minute.")
                self._quiesce()
            u.install(staging)
        except UpdateError as e:
            u.failed, u.last_error = remote, str(e)[:200]
            self.alert("warning", "update", f"Version {remote} was downloaded but failed its checks, so nothing was changed: {e}")
            if not at_start and self.stop_event.is_set():       # loops were stopped for the swap: this process must be replaced either way
                u.restart()
            return False
        self.db.set_setting("updated_from", self.version)
        u.restart()
        return True

    def _quiesce(self) -> None:
        """Stop the loops and wait for whatever they are in the middle of (a buy or a sell) to finish."""
        self.stop_event.set()
        me = threading.current_thread()
        for t in self._threads:
            if t is not me:
                t.join(timeout=90)

    # ------------------------------------------------------------------ status + loops
    def system_status(self) -> dict[str, Any]:
        clients = [self.dex.http, self.dex.meta, self.gecko.http, self.launches.http, self.rugcheck.http, self.rpc.http, self.jupiter.http]
        if self.helius:
            clients.append(self.helius.http)
        if self.x:
            clients.append(self.x.http)
        if self.notifier.enabled:
            clients.append(self.notifier.http)
        now, u = time.time(), self.updater
        return {"mode": self.mode, "requested_mode": self.requested_mode, "live_ready": self.live_ready(), "switching": self._switching,
                "style": {**styles.describe(self.style), "changing": self._restyling, "all": [styles.describe(k) for k in styles.STYLES]}, "mode_notes": self.mode_notes, "live_armed": self.live_armed(),
                "wallet": self.wallet.address if self.wallet else None, "killed": self.risk.killed,
                "kill_reason": (self.db.get_setting("kill_switch") or {}).get("reason", ""),
                "providers": [dict(c.status) for c in clients],
                "optional": {"helius": bool(self.helius), "x_api": bool(self.x), "telegram": self.notifier.enabled,
                             "jupiter_key": bool(self.secrets.jupiter_api_key)},
                "loops": {k: round(now - v) for k, v in self.heartbeat.items()},
                # a loop is "stuck" only when it is well overdue for ITS OWN schedule (the update check runs every 10 minutes)
                "stale": sorted(k for k, v in self.heartbeat.items() if now - v > max(180.0, 2.5 * self._every.get(k, 0))),
                "execution": dict(self.executor.status), "market": self.market, "uptime_s": round(now - self.started_at),
                "prefilter": {"seen": len(self._seen), "passed": len(self._passed)},
                "search": {"last_s": round(now - self._search["last"]) if self._search["last"] else None,
                           "on_lists": self._search["found"], "seen": len(self._seen), "passed": len(self._passed),
                           "analysed": self._analysed, "queued": len(self._queue), "analysing": self._analysing,
                           "waiting": len(self._nursery), "every_s": self._search_interval(),
                           "graduates": self.launches.found, "own_allowance": bool(self.launches.dedicated)},
                "version": self.version,
                "update": ({"on": u.enabled, "repo": u.repo, "why_off": u.off_reason, "available": u.available, "failed": u.failed,
                            "error": u.last_error, "checked_s": round(now - u.last_check) if u.last_check else None} if u else {"on": False, "why_off": "not set up"}),
                "ml": {**self.ml.dataset_size(), "versions": self.ml.versions()}}

    def _search_interval(self) -> float:
        """Seconds between searches. `scan.search_interval_s` in config.yaml overrides the default."""
        try:
            return max(5.0, float(self.cfg.scan.get("search_interval_s", SEARCH_INTERVAL_S)))
        except (TypeError, ValueError):
            return float(SEARCH_INTERVAL_S)

    def _launch_interval(self) -> float:
        """Seconds between blockchain checks for newly graduated coins (`scan.launch_poll_s` overrides)."""
        try:
            return max(10.0, float(self.cfg.scan.get("launch_poll_s", LAUNCH_POLL_S)))
        except (TypeError, ValueError):
            return float(LAUNCH_POLL_S)

    def _loop(self, name: str, fn: Any, interval: float) -> None:
        errors = 0
        self._every[name] = float(interval)
        while not self.stop_event.is_set():
            t0 = time.time()
            try:
                fn()
                errors = 0
            except Exception as e:   # a bug or outage in one loop must never kill the bot
                errors += 1
                tb = traceback.format_exc(limit=3).splitlines()[-1][:200]
                self.db.alert("warning", "system", f"{name} loop error: {type(e).__name__}: {tb}")
                if errors == 5:
                    self.notifier.send(messages.alert("warning", f"Part of the bot ({name}) has failed 5 times in a row: "
                                                                 f"{type(e).__name__}. It keeps retrying. Check the dashboard's Health page."))
            self.heartbeat[name] = time.time()
            self.stop_event.wait(max(1.0, interval - (time.time() - t0)) * min(1 + errors, 5))

    def start(self) -> list[threading.Thread]:
        self.update_cycle(at_start=True)          # a waiting update goes in before anything else runs
        if self.mode == "live":
            try:
                self.portfolio.sync_cash(self.rpc.sol_balance(self.wallet.address))
            except ProviderError:
                self.alert("critical", "mode", "Could not read the wallet balance at start-up.")
        self.started_at, self.session_start_equity = time.time(), self.portfolio.equity()
        sc = self.cfg.scan
        loops = [("scanner", self.search_cycle, self._search_interval()), ("analyser", self.analyse_next, 1),
                 ("monitor", self.monitor_cycle, sc.monitor_interval_s),
                 ("tracker", self.tracking_cycle, sc.tracking_interval_s)]
        if self.notifier.enabled:
            loops.append(("telegram", lambda: self.notifier.poll(self.on_command, self.on_callback), 3))
        if self.updater and self.updater.enabled:
            loops.append(("updater", self.update_cycle, UPDATE_CHECK_S))
        threads = self._threads = [threading.Thread(target=self._loop, args=l, name=l[0], daemon=True) for l in loops]
        for t in threads:
            t.start()
        was = self.db.get_setting("updated_from")
        if was:
            self.db.set_setting("updated_from", None)
            self.alert("info", "update", f"Updated itself from version {was} to {self.version}.")
        self.db.alert("info", "system", "Bot started in " + ("REAL-MONEY mode." if self.mode == "live" else "practice mode (pretend money)."))
        self.notifier.setup()
        self.notifier.send(messages.started(self.practice), keyboard=True)      # also installs the bottom buttons
        return threads

    def stop(self) -> None:
        self.stop_event.set()
