"""Unit tests for the individual modules. Run with:  python -m pytest"""
from __future__ import annotations

import base64
import time

import numpy as np
import pandas as pd
import pytest

from memebot.config import ConfigError, Cfg, live_allowed, validate, Secrets
from memebot.engines import technical as ta
from memebot.engines.execution import Guard, PaperExecutor
from memebot.engines.risk import Portfolio, RiskManager
from memebot.engines.scoring import ScoringEngine, SocialEngine
from memebot.engines.security import SecurityScanner
from memebot.engines.signer import SignerError, Wallet, b58decode, b58encode
from memebot.engines.smart_money import WalletTrade, parse_swaps, wallet_score, wallet_stats
from memebot.engines.strategy import evaluate_entry, evaluate_exit, plan_stop_and_targets
from memebot.db import Database
from memebot.http import HttpClient, ProviderError, fnum
from memebot.models import LAMPORTS, SOL_MINT, UNAVAILABLE, Fill, SecurityReport
from memebot.providers.dexscreener import parse_pair
from memebot.providers.geckoterminal import clean_candles, resample

from .fakes import World, make_cfg, make_engine


# ----------------------------------------------------------------------------- http
def _client(responses, **kw):
    it = iter(responses)
    slept = []
    c = HttpClient("t", "https://x.test", rate_per_min=0, transport=lambda *a: next(it), sleep=slept.append, **kw)
    return c, slept


def test_http_retries_rate_limit_then_succeeds():
    c, slept = _client([(429, None, {"Retry-After": "3"}), (200, {"ok": 1}, {})])
    assert c.get("/a") == {"ok": 1}
    assert slept == [3.0] and c.status["ok"] is True and c.status["errors"] == 1


def test_http_client_error_is_not_retried():
    c, slept = _client([(404, {"e": 1}, {})])
    with pytest.raises(ProviderError):
        c.get("/a")
    assert c.status["ok"] is False and c.status["calls"] == 1


def test_http_gives_up_after_retries_and_survives_network_errors():
    def boom(*a):
        raise ConnectionError("down")
    c = HttpClient("t", "https://x.test", rate_per_min=0, transport=boom, sleep=lambda s: None, retries=2)
    with pytest.raises(ProviderError):
        c.get("/a")
    assert c.status["calls"] == 3


def test_http_rate_limiter_spaces_calls():
    t = [0.0]
    slept = []
    c = HttpClient("t", "https://x.test", rate_per_min=60, transport=lambda *a: (200, {}, {}),
                   sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)), clock=lambda: t[0])
    c.get("/a"); c.get("/a"); c.get("/a")
    assert slept == [1.0, 1.0]


def test_fnum_handles_bad_values():
    assert fnum("1.5") == 1.5 and fnum(None) is None and fnum("abc", 0.0) == 0.0 and fnum(float("nan"), 7) == 7


# ----------------------------------------------------------------------------- providers
def test_parse_pair_validates():
    w = World(); t = w.add(1)
    s = parse_pair(w._pair(t))
    assert s and s.mint == t.mint and s.price_sol == pytest.approx(t.price_usd / 150, rel=1e-6) and s.buys("h1") == 600
    bad = w._pair(t); bad["priceUsd"] = "0"
    assert parse_pair(bad) is None
    bad = w._pair(t); bad["liquidity"] = None
    assert parse_pair(bad) is None
    bad = w._pair(t); bad["chainId"] = "ethereum"
    assert parse_pair(bad) is None
    assert parse_pair({"garbage": True}) is None


def test_malicious_metadata_is_truncated():
    w = World(); t = w.add(1)
    p = w._pair(t); p["baseToken"]["symbol"] = "<script>" * 50; p["baseToken"]["name"] = "x" * 5000
    s = parse_pair(p)
    assert len(s.symbol) <= 20 and len(s.name) <= 60


def test_clean_candles_drops_bad_rows_and_sorts():
    rows = [[120, 1, 2, 0.5, 1.5, 10], [60, 1, 1.2, 0.9, 1.1, 5], [60, 1, 1.2, 0.9, 1.1, 5],   # duplicate
            [180, 1, 0.5, 0.4, 1, 1],              # high below open: impossible
            [240, None, 1, 1, 1, 1], "junk", [300, 1, 1, 1, -1, 1]]
    df = clean_candles(rows)
    assert list(df["ts"]) == [60, 120]


def test_resample_builds_bigger_candles():
    df = pd.DataFrame({"ts": [0, 60, 120, 180, 240, 300], "open": [1, 2, 3, 4, 5, 6], "high": [2, 3, 4, 5, 6, 7],
                       "low": [0.5, 1, 2, 3, 4, 5], "close": [2, 3, 4, 5, 6, 7], "volume": [1] * 6})
    r = resample(df, 5)
    assert list(r["ts"]) == [0, 300] and r["open"][0] == 1 and r["close"][0] == 6 and r["high"][0] == 6 and r["volume"][0] == 5


# ----------------------------------------------------------------------------- technical analysis
def _series(n=200, drift=0.002, seed=1):
    rng = np.random.default_rng(seed)
    c = np.cumprod(1 + drift + rng.normal(0, 0.004, n))
    o = np.concatenate([[c[0]], c[:-1]])
    return pd.DataFrame({"ts": np.arange(n) * 60, "open": o, "high": np.maximum(o, c) * 1.002,
                         "low": np.minimum(o, c) * 0.998, "close": c, "volume": np.linspace(100, 400, n)})


def test_rsi_extremes_and_range():
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert ta.rsi(up).iloc[-1] == 100.0
    down = pd.Series(np.arange(60, 1, -1, dtype=float))
    assert ta.rsi(down).iloc[-1] == pytest.approx(0.0, abs=1e-9)
    r = ta.rsi(_series()["close"]).dropna()
    assert ((r >= 0) & (r <= 100)).all()


def test_ema_matches_manual_calculation():
    s = pd.Series([1.0, 2, 3, 4, 5, 6])
    k = 2 / 4
    manual = [1.0]
    for x in s[1:]:
        manual.append(x * k + manual[-1] * (1 - k))
    assert ta.ema(s, 3).iloc[-1] == pytest.approx(manual[-1])


def test_macd_bollinger_atr_vwap_sane():
    df = _series()
    line, sig, hist = ta.macd(df["close"])
    assert hist.iloc[-1] == pytest.approx(line.iloc[-1] - sig.iloc[-1])
    lo, mid, hi = ta.bollinger(df["close"])
    assert lo.iloc[-1] < mid.iloc[-1] < hi.iloc[-1]
    assert ta.atr(df).iloc[-1] > 0
    assert df["low"].min() <= ta.vwap(df).iloc[-1] <= df["high"].max()
    assert df["low"].min() <= ta.volume_profile_poc(df) <= df["high"].max()


def test_pivots_never_use_unconfirmed_bars():
    df = _series(80)
    highs, lows = ta.pivots(df, k=3)
    assert all(i <= len(df) - 4 for i, _ in highs + lows)


def test_analyse_direction_and_missing_data():
    up = ta.analyse({"1m": _series(300, 0.002), "5m": _series(120, 0.004, 2)})
    down = ta.analyse({"1m": _series(300, -0.002), "5m": _series(120, -0.004, 2)})
    assert up["available"] and up["agg"] > 0.2 and down["agg"] < -0.2
    assert up["atr_pct"] > 0 and up["bullish"] and down["bearish"]
    none = ta.analyse({"1m": _series(10)})
    assert none["available"] is False


# ----------------------------------------------------------------------------- security
def _scan(**kw):
    w = World(); t = w.add(1, **kw)
    e = make_engine(w)
    snap = e.dex.snapshots([t.mint], 150.0)[t.mint]
    return e.security.scan(snap)


def test_security_clean_token_passes():
    r = _scan()
    assert r.verdict == "PASS" and r.decimals == 6 and r.facts["top10_pct"] == pytest.approx(18.0)
    assert r.facts["roundtrip_loss_pct"] < 2 and r.facts["lp_locked_pct"] == 100


def test_security_pool_account_excluded_from_holders():
    assert _scan().facts["top1_pct"] == 4.0     # the 35% pool account is not counted as a whale


@pytest.mark.parametrize("kw,needle", [
    ({"mint_authority": "Dev111"}, "Mint authority"),
    ({"freeze_authority": "Dev111"}, "Freeze authority"),
    ({"honeypot": True}, "can be sold"),
    ({"sell_tax": 0.30}, "hidden sell tax"),
    ({"top_pcts": [30, 10, 8, 5, 3, 2, 1, 1, 1, 1]}, "Top 10 holders"),
    ({"lp_locked": 0.0}, "liquidity is locked"),
    ({"risks": [{"name": "Creator history of rugged tokens", "level": "danger", "description": "", "score": 9000}]}, "danger flag"),
    ({"no_report": True}, "could not be verified"),
])
def test_security_rejects(kw, needle):
    r = _scan(**kw)
    assert r.verdict == "REJECT" and any(needle in c for c in r.critical), r.critical


def test_security_chain_overrides_report():
    """RugCheck says the mint authority is revoked but the blockchain says otherwise: trust the chain."""
    r = _scan(mint_authority=None, chain_mint_authority="Dev111")
    assert r.verdict == "REJECT" and any("Mint authority" in c for c in r.critical)


def test_security_warning_only_gives_warn():
    r = _scan(risks=[{"name": "Mutable metadata", "level": "warn", "description": "can change", "score": 100}])
    assert r.verdict == "WARN" and r.warnings


def _lock(markets):
    rep = SecurityReport(mint="M")
    make_engine(World()).security._liquidity_lock({"markets": markets}, rep)
    return rep


def _pool(locked, usd, lp_mint="LpMint111", supply=1000):
    return {"marketType": "x", "mintLP": lp_mint,
            "lp": {"lpLockedPct": locked, "baseUSD": usd / 2, "quoteUSD": usd / 2, "lpMint": lp_mint, "lpTotalSupply": supply}}


NO_LP = "11111111111111111111111111111111"


def test_lp_lock_ignores_pools_that_cannot_be_locked():
    """Shape seen live: a burned pump.fun pool next to a bigger Meteora DLMM pool (no LP token, always 0%)."""
    r = _lock([_pool(0, 170_000, NO_LP, 0), _pool(100, 120_000), _pool(0, 5, NO_LP, 0)])
    assert r.facts["lp_locked_pct"] == 100 and not r.critical
    assert any("cannot be locked" in w for w in r.warnings) and r.facts["lp_unlockable_pct"] > 50


def test_lp_lock_still_rejects_a_really_unlocked_pool():
    r = _lock([_pool(0, 170_000, NO_LP, 0), _pool(34, 120_000)])
    assert r.facts["lp_locked_pct"] == 34 and any("liquidity is locked" in c for c in r.critical)
    r = _lock([_pool(0, 100_000)])          # a normal pool at 0% is not excused
    assert any("liquidity is locked" in c for c in r.critical)


def test_lp_lock_only_unlockable_pools_is_unknown_not_safe():
    r = _lock([_pool(0, 170_000, NO_LP, 0)])
    assert r.sources["lp_lock"] == UNAVAILABLE and "lp_locked_pct" not in r.facts and r.warnings


# ----------------------------------------------------------------------------- scoring
def _score(engine, t, **kw):
    snap = engine.dex.snapshots([t.mint], 150.0)[t.mint]
    sec = engine.security.scan(snap)
    tech = ta.analyse(engine.candles(t.pool)) if sec.verdict != "REJECT" else {"available": False}
    sm = engine.smart.activity_for(t.mint)
    soc = engine.social.analyse(snap)
    market = engine.dex.sol_market()
    return snap, sec, tech, sm, soc, engine.scorer.score(snap, sec, tech, sm, soc, market)


def test_scoring_good_token_is_strong_and_explained():
    w = World(); t = w.add(1); e = make_engine(w)
    *_, score = _score(e, t)
    assert score.classification == "strong" and score.total >= 80
    assert score.coverage == 75                       # smart money (15) + social (10) had no data
    assert {c.name for c in score.categories if c.status == UNAVAILABLE} == {"smart_money", "social"}
    assert all(c.reasons for c in score.categories)   # every category explains itself
    assert all(0 <= c.points <= c.max_points for c in score.categories)
    assert any("No data for" in n for n in score.notes)


def test_scoring_zero_policy_is_stricter():
    w = World(); t = w.add(1)
    e = make_engine(w, make_cfg(**{"scoring.unavailable_policy": "zero"}))
    *_, score = _score(e, t)
    assert score.total <= 75 and score.classification != "strong"


def test_scoring_critical_security_always_rejects():
    w = World(); t = w.add(1, mint_authority="Dev"); e = make_engine(w)
    *_, score = _score(e, t)
    assert score.classification == "reject"


def test_scoring_low_coverage_cannot_be_strong():
    w = World(); t = w.add(1)
    e = make_engine(w, make_cfg(**{"scoring.min_coverage": 90}))
    *_, score = _score(e, t)
    assert score.classification == "weak" and any("not tradeable" in n for n in score.notes)


def test_social_without_key_is_unavailable_and_flags_paid_boosts():
    w = World(); t = w.add(1); e = make_engine(w)
    snap = e.dex.snapshots([t.mint], 150.0)[t.mint]
    snap.boosts_active = 3
    soc = SocialEngine(None).analyse(snap)
    assert soc["status"] == UNAVAILABLE and any("paid" in n for n in soc["notes"])


def test_config_validation():
    cfg = make_cfg()
    cfg["scoring"]["weights"]["security"] = 99
    with pytest.raises(ConfigError):
        validate(cfg)
    cfg = make_cfg(); cfg["mode"] = "yolo"
    with pytest.raises(ConfigError):
        validate(cfg)


def test_live_needs_every_safeguard():
    cfg = make_cfg(); s = Secrets()
    for k in s.__dict__:
        setattr(s, k, "")
    assert live_allowed(cfg, s)[0] is False
    cfg["mode"] = "live"; s.wallet_private_key = "x"; s.dashboard_password = "p"
    ok, missing = live_allowed(cfg, s)
    assert not ok and any("LIVE_TRADING_CONFIRM" in m for m in missing)
    assert "x" not in repr(s) or repr(s).count("wallet_private_key") == 1   # repr lists names, never values


# ----------------------------------------------------------------------------- strategy
def test_entry_happy_path_and_blockers():
    w = World(); t = w.add(1); e = make_engine(w)
    snap, sec, tech, sm, soc, score = _score(e, t)
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=False, last_exit_ts=None, now_ts=time.time())
    assert d.action == "ENTER" and len(d.confirmations) >= 5 and not d.blockers
    assert e.cfg.exits.min_stop_pct <= d.stop_pct <= e.cfg.exits.max_stop_pct
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=True, last_exit_ts=None, now_ts=time.time())
    assert d.action == "WATCH" and any("Already holding" in b for b in d.blockers)
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=False, last_exit_ts=time.time() - 60, now_ts=time.time())
    assert any("Cooldown" in b for b in d.blockers)
    snap.price_change["h1"] = 400.0
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=False, last_exit_ts=None, now_ts=time.time())
    assert d.action != "ENTER" and any("too late to chase" in b for b in d.blockers)


def test_entry_requires_candles():
    w = World(); t = w.add(1); e = make_engine(w)
    snap, sec, _, sm, soc, _ = _score(e, t)
    tech = {"available": False}
    score = e.scorer.score(snap, sec, tech, sm, soc, e.dex.sol_market())
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=False, last_exit_ts=None, now_ts=time.time())
    assert d.action != "ENTER"


def test_entry_ml_gate():
    w = World(); t = w.add(1); e = make_engine(w, make_cfg(**{"strategy.ml_min_probability": 0.6}))
    snap, sec, tech, sm, soc, score = _score(e, t)
    d = evaluate_entry(e.cfg, snap, score, sec, tech, sm, soc, held=False, last_exit_ts=None, now_ts=time.time(), ml_prob=0.3)
    assert d.action == "WATCH" and any("ML model" in b for b in d.blockers)


def _pos(cfg, entry=1.0, atr=3.0):
    stop, tps = plan_stop_and_targets(cfg, atr)
    return {"entry_price_sol": entry, "stop_price": entry * (1 - stop / 100), "initial_stop_pct": stop, "peak_price": entry,
            "trail_active": 0, "tp": tps, "opened_at": 1000.0, "entry_liquidity_usd": 100_000.0, "atr_pct": atr}


def _exit(cfg, pos, price, **kw):
    args = dict(liquidity_usd=100_000.0, chg_m5=0.0, buys_m5=10, sells_m5=10, now_ts=1060.0)
    args.update(kw)
    return evaluate_exit(cfg, pos, price=price, **args)


def test_stop_distance_follows_volatility_within_bounds():
    cfg = make_cfg()
    assert plan_stop_and_targets(cfg, 0.5)[0] == cfg.exits.min_stop_pct
    assert plan_stop_and_targets(cfg, 4.0)[0] == 10.0
    assert plan_stop_and_targets(cfg, 50.0)[0] == cfg.exits.max_stop_pct
    assert plan_stop_and_targets(cfg, None)[0] == cfg.exits.max_stop_pct      # unknown volatility: widest stop, smallest size


def test_exit_stop_loss():
    cfg = make_cfg(); p = _pos(cfg)
    acts, _ = _exit(cfg, p, 0.91)
    assert acts and acts[0].kind == "stop" and acts[0].fraction == 1.0
    acts, _ = _exit(cfg, p, 0.95)
    assert not acts


def test_exit_take_profit_ladder_sells_original_fractions():
    cfg = make_cfg(); p = _pos(cfg)           # stop 8% -> targets +12%, +24%, +48%
    remaining = 1.0
    sold = []
    for price in (1.13, 1.25, 1.50):
        acts, upd = _exit(cfg, p, price)
        assert len(acts) == 1 and acts[0].kind == "tp"
        sold.append(remaining * acts[0].fraction)
        remaining -= sold[-1]
        p.update(upd)
    assert sold == pytest.approx([0.35, 0.30, 0.20])
    assert remaining == pytest.approx(0.15)       # the runner, protected by the trailing stop
    acts, _ = _exit(cfg, p, 1.50)
    assert not acts                               # each level fires once


def test_exit_trailing_stop_ratchets_up_never_down():
    cfg = make_cfg(); p = _pos(cfg)
    _, upd = _exit(cfg, p, 1.30)
    p.update({k: v for k, v in upd.items() if k != "tp"})
    assert p["trail_active"] == 1 and p["stop_price"] > 1.0       # locked in above entry after +2R
    high_stop = p["stop_price"]
    _, upd = _exit(cfg, p, 1.20)
    assert "stop_price" not in upd                                # a pullback never lowers the stop
    acts, _ = _exit(cfg, p, high_stop * 0.99)
    assert acts[0].kind == "trail"


def test_exit_liquidity_security_momentum_time_smart_money():
    cfg = make_cfg()
    acts, _ = _exit(cfg, _pos(cfg), 1.0, liquidity_usd=50_000.0)
    assert acts[0].kind == "liquidity"
    acts, _ = _exit(cfg, _pos(cfg), 1.0, security_critical=["Mint authority is active"])
    assert acts[0].kind == "security"
    acts, _ = _exit(cfg, _pos(cfg), 0.97, chg_m5=-15.0, buys_m5=5, sells_m5=30)
    assert acts[0].kind == "momentum"
    acts, _ = _exit(cfg, _pos(cfg), 1.0, now_ts=1000.0 + cfg.exits.max_hold_min * 60 + 1)
    assert acts[0].kind == "time"
    acts, _ = _exit(cfg, _pos(cfg), 1.0, smart_sellers=2)
    assert acts[0].kind == "smart_money"


# ----------------------------------------------------------------------------- risk
def _risk(**over):
    cfg = make_cfg(**over); db = Database(":memory:")
    pf = Portfolio(cfg, db, "paper")
    return cfg, db, pf, RiskManager(cfg, db, pf)


def _open(pf, mint="M1", sol=0.5, price=1e-5, key="k1"):
    fill = Fill(True, "buy", mint, sol, int(sol / price * 1e6), price, 0.001, 0.2, "", "", "paper")
    return pf.open(fill, symbol="T", decimals=6, stop_pct=10, tps=[], liquidity_usd=1e5, atr_pct=3, evaluation_id=None,
                   strategy="s", reason="r", key=key)


def test_position_size_is_risk_based_and_capped():
    cfg, db, pf, rm = _risk()
    size, notes = rm.size(stop_pct=10, liquidity_usd=1e6, sol_usd=150)
    assert size == 0.5 and any("max position" in n for n in notes)       # 1% risk / 10% stop = 1 SOL, capped at 5% of 10
    size, _ = rm.size(stop_pct=22, liquidity_usd=1e6, sol_usd=150)
    assert size == pytest.approx(10 * 0.01 / 0.22, abs=1e-3)             # wider stop -> smaller position
    size, notes = rm.size(stop_pct=10, liquidity_usd=3000, sol_usd=150)
    assert size == pytest.approx(0.2) and any("pool share" in n for n in notes)
    size, notes = rm.size(stop_pct=10, liquidity_usd=300, sol_usd=150)
    assert size == 0.0                                                   # too small to be worth the fees


def test_size_shrinks_after_losses_never_grows():
    cfg, db, pf, rm = _risk(**{"risk.max_position_pct": 50})
    base, _ = rm.size(10, 1e7, 150)
    rm.on_close(-0.1); rm.on_close(-0.1)
    after, notes = rm.size(10, 1e7, 150)
    assert after == pytest.approx(base / 2) and any("halved" in n for n in notes)
    rm.on_close(+0.5)
    assert rm.size(10, 1e7, 150)[0] == pytest.approx(base)               # back to normal, not above it


def test_daily_loss_limit_blocks_new_positions():
    cfg, db, pf, rm = _risk()
    assert rm.status()["can_open"]
    pf._add_cash(-0.5)          # lose 5% of a 10 SOL account
    st = rm.status()
    assert not st["can_open"] and any("Daily loss" in r for r in st["reasons"])


def test_weekly_drawdown_limit():
    cfg, db, pf, rm = _risk(**{"risk.max_daily_loss_pct": 50})
    rm.status()
    pf._add_cash(-1.2)
    assert any("Weekly drawdown" in r for r in rm.status()["reasons"])


def test_consecutive_losses_pause_and_kill_switch_persist():
    cfg, db, pf, rm = _risk()
    for _ in range(cfg.risk.max_consecutive_losses):
        rm.on_close(-0.01)
    assert any("Paused" in r for r in rm.status()["reasons"])
    rm.resume()
    assert rm.status()["can_open"]
    rm.kill("test")
    assert RiskManager(cfg, db, pf).killed                 # a fresh instance (i.e. a restart) still sees it
    assert not rm.status()["can_open"]


def test_max_positions_and_exposure():
    cfg, db, pf, rm = _risk(**{"risk.max_positions": 2})
    _open(pf, "M1", key="a"); _open(pf, "M2", key="b")
    assert any("Maximum of 2" in r for r in rm.status()["reasons"])
    cfg, db, pf, rm = _risk(**{"risk.max_exposure_pct": 4})
    _open(pf, "M1", key="a")
    assert any("exposure" in r for r in rm.status()["reasons"])


def test_portfolio_accounting_through_partial_exits():
    cfg, db, pf, rm = _risk()
    pid = _open(pf, sol=1.0, price=1e-5)
    assert pf.cash == pytest.approx(10 - 1.0 - 0.001)
    pos = pf.open_positions()[0]
    half = pos["tokens_raw"] // 2
    closed, pnl = pf.apply_sell(pos, Fill(True, "sell", "M1", 0.75, half, 1.5e-5, 0.001, 0, "", "", "paper"), "tp", "s1")
    assert not closed and pnl == pytest.approx(0.75 - 0.001 - 0.5)
    pos = pf.open_positions()[0]
    closed, pnl = pf.apply_sell(pos, Fill(True, "sell", "M1", 0.4, pos["tokens_remaining_raw"], 0.8e-5, 0.001, 0, "", "", "paper"), "stop", "s2")
    assert closed and pf.open_positions() == []
    row = db.one("SELECT * FROM positions WHERE id=?", (pid,))
    assert row["realised_pnl_sol"] == pytest.approx(0.75 + 0.4 - 1.0 - 0.003)
    assert pf.cash == pytest.approx(10 + row["realised_pnl_sol"])        # cash reconciles exactly with P&L
    assert pf.stats()["win_rate"] == 1.0


def test_duplicate_trade_keys_are_rejected_by_the_database():
    cfg, db, pf, rm = _risk()
    _open(pf, key="same")
    with pytest.raises(Exception):
        _open(pf, "M2", key="same")


# ----------------------------------------------------------------------------- execution + signing
def test_paper_fills_cost_more_than_the_quote():
    w = World(); t = w.add(1); e = make_engine(w)
    ref = t.price_usd / 150
    buy = e.executor.buy(t.mint, 0.5, ref, 6)
    assert buy.ok and buy.price_sol > ref and buy.slippage_pct > 0 and buy.fee_sol > 0.002
    sell = e.executor.sell(t.mint, buy.tokens_raw, ref, 6)
    assert sell.ok and sell.price_sol < ref and sell.sol_amount < 0.5      # an instant round trip always loses


def test_paper_buy_refuses_excessive_price_impact_and_bad_prices():
    w = World(); t = w.add(1, liquidity=25_000.0); e = make_engine(w)
    ref = t.price_usd / 150
    f = e.executor.buy(t.mint, 5.0, ref, 6)             # 5 SOL into a tiny pool
    assert not f.ok and "price impact" in f.error
    f = e.executor.buy(t.mint, 0.1, ref * 1.5, 6)       # reference price disagrees with the quote
    assert not f.ok and "disagree" in f.error


def test_paper_simulated_failures_charge_fees():
    w = World(); t = w.add(1)
    e = make_engine(w, make_cfg(**{"execution.paper_fail_rate": 1.0}))
    f = e.executor.buy(t.mint, 0.5, t.price_usd / 150, 6)
    assert not f.ok and f.fee_sol > 0 and f.tokens_raw == 0


def test_no_route_means_no_fill():
    w = World(); t = w.add(1, honeypot=True); e = make_engine(w)
    f = e.executor.sell(t.mint, 10 ** 9, t.price_usd / 150, 6)
    assert not f.ok and "no quote" in f.error


def test_duplicate_order_guard():
    g = Guard()
    assert g.acquire("m", "buy") and not g.acquire("m", "buy") and g.acquire("m", "sell")
    g.release("m", "buy")
    assert g.acquire("m", "buy")


def _fake_tx(pubkeys: list[bytes], versioned: bool) -> str:
    msg = (b"\x80" if versioned else b"") + bytes([len(pubkeys), 0, 1]) + bytes([len(pubkeys) + 1]) + b"".join(pubkeys) + b"\x07" * 32 + b"blockhash-and-instructions"
    return base64.b64encode(bytes([len(pubkeys)]) + b"\x00" * 64 * len(pubkeys) + msg).decode()


@pytest.mark.parametrize("versioned", [True, False])
def test_wallet_signs_the_right_slot_with_a_valid_signature(versioned):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from cryptography.hazmat.primitives import serialization as ser
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
    pub = key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    wallet = Wallet(b58encode(seed + pub))
    assert wallet.address == b58encode(pub) and b58encode(seed)[:8] not in repr(wallet)
    other = b"\x09" * 32
    signed = base64.b64decode(wallet.sign_transaction(_fake_tx([other, pub], versioned)))
    assert signed[1:65] == b"\x00" * 64                       # someone else's slot untouched
    message = signed[1 + 128:]
    Ed25519PublicKey.from_public_bytes(pub).verify(signed[65:129], message)   # raises if invalid
    with pytest.raises(SignerError):
        wallet.sign_transaction(_fake_tx([other], versioned))                 # we are not a signer
    with pytest.raises(SignerError):
        wallet.sign_transaction("AAAA")


def test_wallet_rejects_bad_keys_and_base58_roundtrip():
    for bad in ("", "not-base58-0OIl", b58encode(b"short"), "[1,2,3]"):
        with pytest.raises(SignerError):
            Wallet(bad)
    for data in (b"\x00\x00hello", bytes(range(64)), b"\xff" * 32):
        assert b58decode(b58encode(data)) == data
    assert b58encode(bytes(32)) == "1" * 32                   # the Solana system program address


# ----------------------------------------------------------------------------- smart money
W = "WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def _swap(sig, ts, sol_delta, mint, tok_delta, wrapped=False):
    tt = [{"mint": mint, "tokenAmount": abs(tok_delta), "toUserAccount": W if tok_delta > 0 else "pool",
           "fromUserAccount": "pool" if tok_delta > 0 else W}]
    if wrapped:   # the same SOL also appears as a wrapped-SOL transfer: must not be double counted
        tt.append({"mint": SOL_MINT, "tokenAmount": abs(sol_delta), "toUserAccount": W if sol_delta > 0 else "pool",
                   "fromUserAccount": "pool" if sol_delta > 0 else W})
    return {"signature": sig, "timestamp": ts, "tokenTransfers": tt,
            "accountData": [{"account": W, "nativeBalanceChange": int(sol_delta * LAMPORTS)}]}


def test_parse_swaps_classifies_and_skips_ambiguous():
    txs = [_swap("a", 100, -1.0, "TOK", 5000, wrapped=True), _swap("b", 200, 1.8, "TOK", -5000),
           {"signature": "c", "timestamp": 300, "transactionError": {"x": 1}, "tokenTransfers": []},
           {"signature": "d", "timestamp": 400, "accountData": [{"account": W, "nativeBalanceChange": -5000}],     # token-to-token
            "tokenTransfers": [{"mint": "A", "tokenAmount": 5, "toUserAccount": W, "fromUserAccount": "p"},
                               {"mint": "B", "tokenAmount": 9, "toUserAccount": "p", "fromUserAccount": W}]}]
    trades = parse_swaps(W, txs)
    assert [(t.side, round(t.sol, 2), t.tokens) for t in trades] == [("buy", 1.0, 5000), ("sell", 1.8, 5000)]


def test_wallet_stats_and_evidence_based_score():
    trades = []
    for i in range(12):
        win = i % 4 != 0                                       # 9 wins, 3 losses
        trades += [WalletTrade(f"b{i}", W, f"T{i}", i * 1000, "buy", 1.0, 100.0),
                   WalletTrade(f"s{i}", W, f"T{i}", i * 1000 + 600, "sell", 2.0 if win else 0.4, 100.0)]
    trades.append(WalletTrade("open", W, "HELD", 99999, "buy", 50.0, 1.0))      # a big open bag proves nothing
    st = wallet_stats(trades)
    assert st["closed"] == 12 and st["win_rate"] == 0.75 and st["realised_pnl_sol"] == pytest.approx(9 - 1.8)
    assert st["avg_hold_min"] == pytest.approx(10.0)
    assert wallet_score(st) >= 60
    assert wallet_score(wallet_stats(trades[:6])) == 0.0        # 3 closed trades: not enough evidence
    losing = [WalletTrade(f"b{i}", W, f"T{i}", i, "buy", 1.0, 1.0) for i in range(12)] + \
             [WalletTrade(f"s{i}", W, f"T{i}", i + 1, "sell", 0.5, 1.0) for i in range(12)]
    assert wallet_score(wallet_stats(losing)) == 0.0


def test_wallet_stats_partial_sell_uses_average_cost():
    tr = [WalletTrade("1", W, "T", 1, "buy", 1.0, 100.0), WalletTrade("2", W, "T", 2, "buy", 3.0, 100.0),
          WalletTrade("3", W, "T", 3, "sell", 3.0, 100.0)]
    st = wallet_stats(tr)
    assert st["realised_pnl_sol"] == pytest.approx(1.0)        # sold half: cost 2.0, got 3.0


def test_tracker_scores_wallets_and_reports_activity():
    w = World(); t = w.add(1); e = make_engine(w, helius=True)
    assert e.smart.activity_for(t.mint)["status"] == UNAVAILABLE         # nobody has earned a score yet
    now = time.time()
    txs = []
    for i in range(12):
        txs += [_swap(f"b{i}", now - 90000 + i * 100, -1.0, f"T{i}", 10), _swap(f"s{i}", now - 80000 + i * 100, 2.0, f"T{i}", -10)]
    txs.append(_swap("fresh", now - 600, -2.0, t.mint, 777))
    w.helius_txs[W] = txs
    e.smart.add_wallet(W, "watchlist")
    assert e.smart.refresh_wallet(W) >= 60
    act = e.smart.activity_for(t.mint)
    assert act["status"] == "verified" and act["buyers"] == 1 and act["sellers"] == 0
    assert e.scorer._smart(act).points == pytest.approx(6.0)
    assert e.discover().get(t.mint) in ("new pool", "smart money buy")


def test_tracker_without_key_is_unavailable_not_zero():
    w = World(); t = w.add(1); e = make_engine(w)
    act = e.smart.activity_for(t.mint)
    assert act["status"] == UNAVAILABLE and "Helius" in act["reason"]
