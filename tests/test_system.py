"""End-to-end tests: the whole engine against the simulated market, plus backtest, ML and dashboard API.
All market data here is synthetic (see tests/fakes.py)."""
from __future__ import annotations

import asyncio
import base64
import json
import time

import pytest

from memebot.db import Database
from memebot.engines.backtest import compare, run_backtest
from memebot.engines.execution import LiveExecutor
from memebot.engines.ml import MLEngine, label_evaluations
from memebot.engines.signer import Wallet, b58encode
from memebot.models import LAMPORTS
from memebot.web import create_app

from .fakes import World, make_cfg, make_engine


def _entered(w=None, cfg=None, **kw):
    w = w or World()
    t = w.add(1, **kw)
    e = make_engine(w, cfg)
    e.scan_cycle()
    return w, t, e


# ----------------------------------------------------------------------------- full pipeline
def test_pipeline_enters_good_token_and_rejects_scams():
    w = World()
    good = w.add(1)
    w.add(2, symbol="RUG", mint_authority="Dev1")
    w.add(3, symbol="HONEY", honeypot=True)
    w.add(4, symbol="TINY", liquidity=3_000.0)
    w.add(5, symbol="DUMP", trend="down", chg={"m5": -6.0, "h1": -20.0, "h6": -30.0, "h24": -40.0},
          txns={"m5": (20, 60), "h1": (300, 700), "h6": (1, 1), "h24": (1, 1)})
    e = make_engine(w)
    results = e.scan_cycle()
    by = {r["snap"].symbol: r for r in results}
    assert set(by) == {"TST1", "RUG", "HONEY", "DUMP"}                      # TINY never reached deep analysis
    assert by["TST1"]["decision"].action == "ENTER"
    assert by["RUG"]["decision"].action == "REJECT" and by["HONEY"]["decision"].action == "REJECT"
    assert by["DUMP"]["decision"].action != "ENTER"
    pos = e.portfolio.open_positions()
    assert len(pos) == 1 and pos[0]["mint"] == good.mint and pos[0]["mode"] == "paper"
    assert pos[0]["stop_price"] < pos[0]["entry_price_sol"]
    ev = e.db.one("SELECT * FROM evaluations WHERE mint=?", (good.mint,))
    assert json.loads(ev["breakdown_json"])["categories"] and json.loads(ev["features_json"])["confirmations"] >= 5
    assert e.portfolio.cash < 10 and e.risk.status()["equity"] == pytest.approx(10, abs=0.05)   # only costs were lost


def test_same_token_is_not_reanalysed_or_rebought_every_cycle():
    w, t, e = _entered()
    n = e.db.one("SELECT COUNT(*) n FROM evaluations")["n"]
    e.scan_cycle(); e.scan_cycle()
    assert e.db.one("SELECT COUNT(*) n FROM evaluations")["n"] == n and len(e.portfolio.open_positions()) == 1


def test_take_profit_then_trailing_stop():
    w, t, e = _entered()
    entry = e.portfolio.open_positions()[0]["entry_price_sol"]
    t.price_usd *= 1.16
    e.monitor_cycle()
    pos = e.portfolio.open_positions()[0]
    assert pos["tokens_remaining_raw"] < pos["tokens_raw"] and pos["tp"][0]["done"] and pos["trail_active"] == 1
    sells = e.db.query("SELECT * FROM trades WHERE side='sell'")
    assert len(sells) == 1 and "Take profit 1" in sells[0]["reason"] and sells[0]["pnl_sol"] > 0
    t.price_usd *= 0.80
    e.monitor_cycle()
    assert e.portfolio.open_positions() == []
    closed = e.db.one("SELECT * FROM positions")
    assert closed["status"] == "closed" and ("stop" in closed["exit_reason"].lower())
    assert e.portfolio.cash == pytest.approx(10 + closed["realised_pnl_sol"], abs=1e-9)
    assert entry > 0


def test_stop_loss_closes_and_counts_the_loss():
    w, t, e = _entered()
    t.price_usd *= 0.85
    e.monitor_cycle()
    p = e.db.one("SELECT * FROM positions")
    assert p["status"] == "closed" and p["realised_pnl_sol"] < 0 and "Stop loss" in p["exit_reason"]
    assert e.risk.status()["consecutive_losses"] == 1
    e.db.execute("UPDATE tokens SET last_eval=0")
    t.price_usd /= 0.85
    e.scan_cycle()
    assert e.portfolio.open_positions() == []            # cooldown: no instant revenge re-entry


def test_liquidity_pull_triggers_emergency_exit():
    w, t, e = _entered()
    t.liquidity *= 0.4
    e.monitor_cycle()
    p = e.db.one("SELECT * FROM positions")
    assert p["status"] == "closed" and "Liquidity fell" in p["exit_reason"]


def test_new_security_problem_while_holding_triggers_exit():
    w, t, e = _entered()
    t.chain_mint_authority = t.mint_authority = "DevTookItBack"
    e.db.execute("UPDATE positions SET last_security_check=0")
    e.monitor_cycle()
    assert "Security alert" in e.db.one("SELECT exit_reason FROM positions")["exit_reason"]


def test_dead_token_is_written_off_at_zero():
    w, t, e = _entered()
    t.listed = False                                     # no price anywhere and no sell route
    e.monitor_cycle()
    assert e.portfolio.open_positions()[0]["status"] == "open"     # brief outage: wait
    e.db.execute("UPDATE positions SET last_seen=?", (time.time() - 3600,))
    e.monitor_cycle()
    pos = e.portfolio.open_positions()[0]
    assert pos["status"] == "stuck" and pos["last_price_sol"] == 0
    assert e.portfolio.equity() == pytest.approx(e.portfolio.cash)
    assert e.db.one("SELECT COUNT(*) n FROM alerts WHERE level='critical'")["n"] >= 1


def test_price_feed_outage_falls_back_to_second_source():
    w, t, e = _entered()
    w.fail_hosts.add("api.dexscreener.com")
    t.price_usd *= 0.80                                  # crash happens while the main feed is down
    e.monitor_cycle()
    assert e.db.one("SELECT status FROM positions")["status"] == "closed"      # Jupiter quote caught it


def test_kill_switch_blocks_entries():
    w = World(); w.add(1); e = make_engine(w)
    e.risk.kill("test")
    e.scan_cycle()
    assert e.portfolio.open_positions() == []
    e.risk.resume(); e.db.execute("UPDATE tokens SET last_eval=0")
    e.scan_cycle()
    assert len(e.portfolio.open_positions()) == 1


def test_provider_outages_never_crash_or_trade_blind():
    w = World(); w.add(1); e = make_engine(w)
    w.fail_hosts.add("api.rugcheck.xyz")
    r = e.scan_cycle()
    assert r[0]["decision"].action == "REJECT" and e.portfolio.open_positions() == []     # unverifiable = rejected
    w.fail_hosts = {"api.dexscreener.com"}
    e.db.execute("UPDATE tokens SET last_eval=0")
    assert e.scan_cycle() == []
    w.fail_hosts = {"api.geckoterminal.com"}             # discovery + candles down
    w2 = World(); w2.add(1); e2 = make_engine(w2); w2.fail_hosts = {"api.jup.ag"}
    r = e2.scan_cycle()
    assert r[0]["decision"].action == "REJECT"           # can't prove it can be sold


def test_no_candles_means_no_trade():
    w = World(); t = w.add(1); e = make_engine(w)
    e.candles = lambda pool, age_min=None, mint=None: {}
    r = e.scan_cycle()
    assert r[0]["decision"].action == "WATCH" and e.portfolio.open_positions() == []


def test_manual_approval_flow_and_telegram():
    w = World(); t = w.add(1)
    e = make_engine(w, make_cfg(**{"strategy.manual_approval": True}), telegram=True)
    e.scan_cycle()
    assert e.portfolio.open_positions() == []
    a = e.db.one("SELECT * FROM approvals")
    assert a["status"] == "pending"
    msg = next(m for m in w.telegram if m["body"] and "reply_markup" in m["body"])
    assert msg["body"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"approve:{a['id']}"
    assert "Approved" in e.on_callback(f"approve:{a['id']}")
    e.monitor_cycle()
    assert len(e.portfolio.open_positions()) == 1 and e.db.one("SELECT status FROM approvals")["status"] == "executed"
    assert "no longer open" in e.decide_approval(a["id"], True)          # can't be approved twice


def test_approval_expires_and_stale_signal_is_not_chased():
    w = World(); t = w.add(1)
    e = make_engine(w, make_cfg(**{"strategy.manual_approval": True}))
    e.scan_cycle()
    a = e.db.one("SELECT * FROM approvals")
    e.db.execute("UPDATE approvals SET expires=?", (time.time() - 1,))
    assert "expired" in e.decide_approval(a["id"], True)
    e.db.execute("UPDATE approvals SET expires=?, status='approved'", (time.time() + 60,))
    t.price_usd *= 1.25                                   # price ran away while waiting for the human
    e.monitor_cycle()
    assert e.portfolio.open_positions() == [] and e.db.one("SELECT status FROM approvals")["status"] == "cancelled"


def test_telegram_commands():
    w = World(); w.add(1); e = make_engine(w, telegram=True)
    assert "EMERGENCY STOP" in e.on_command("/stop") and e.risk.killed
    assert "resumed" in e.on_command("/resume") and not e.risk.killed
    text, picture = e.on_command("/status")
    assert "Practice mode" in text and "Total value" in text and e.on_command("/nonsense") is None
    assert picture is None or picture[:4] == b"\x89PNG"          # a chart card when Pillow is installed
    assert "None yet" in e.on_command("/trades") and "None at the moment" in e.on_command("/holding")
    assert "/status" in e.on_command("/help")


def test_telegram_trade_messages_are_formatted_and_carry_a_chart():
    """A buy then a sell: each sends one formatted message, with a PNG chart when Pillow is present."""
    from memebot import cards
    from memebot.notify import Notifier
    w = World(); t = w.add(1, symbol="<b>X")                     # a hostile coin name must be escaped
    sent = []
    e = make_engine(w, telegram=True)
    e.notifier = Notifier("tok", "42", w.client("telegram", "https://api.telegram.org/botX"),
                          photo_sender=lambda method, fields, photo: sent.append((method, fields, photo)) or True)
    e.scan_cycle(); e.monitor_cycle()
    assert e.portfolio.open_positions(), "the fake market should produce a buy"
    t.price_usd *= 0.5                                            # crash through the loss limit
    e.monitor_cycle(); e.monitor_cycle()
    assert not e.portfolio.open_positions()
    if cards.available():
        caps = [f["caption"] for _, f, _ in sent]
        assert any("BOUGHT $&lt;b&gt;X" in c for c in caps) and any("SOLD $&lt;b&gt;X" in c for c in caps)
        assert all(p[:4] == b"\x89PNG" and len(p) > 5000 for _, _, p in sent)
        assert all(f["parse_mode"] == "HTML" and "pretend money" in f["caption"] for _, f, _ in sent)
        url = f"https://dexscreener.com/solana/{t.mint}"            # every buy and sell has a button that opens the chart
        assert all(json.loads(f["reply_markup"])["inline_keyboard"][0][0].get("url") == url for _, f, _ in sent)


def test_messages_escape_and_plain_fallback():
    from memebot import messages
    from memebot.notify import plain
    m = messages.sold(symbol="A&B", pnl_sol=-0.1, pnl_pct=-12.5, pnl_usd=-6.0, held_s=3700, reason="Loss limit <hit>",
                      balance_sol=9.9, practice=True)
    assert "A&amp;B" in m and "&lt;hit&gt;" in m and "-12.5%" in m and "1h 1m" in m and "Loss" in m
    assert "<b>" not in plain(m) and "A&B" in plain(m) and "<hit>" in plain(m)
    assert "pretend money" in messages.bought(symbol="X", spent_sol=0.2, spent_usd=None, score=85, stop_pct=12,
                                              targets=[18, 36], reasons=["a", "b"], practice=True)


def test_rate_limited_feed_backs_off_instead_of_hammering():
    """HTTP 429 with cooldown_429 set: one retry only, and every later call waits out the cooldown."""
    from memebot.http import HttpClient, ProviderError
    now, slept, calls = [1000.0], [], []

    def transport(method, url, params, body, headers, timeout):
        calls.append(now[0])
        return 429, None, {}

    def sleep(s):
        slept.append(s); now[0] += s

    c = HttpClient("g", "https://x.test", rate_per_min=60, retries=3, transport=transport, sleep=sleep,
                   clock=lambda: now[0], cooldown_429=30)
    with pytest.raises(ProviderError) as err:
        c.get("/a")
    assert err.value.status == 429 and len(calls) == 2            # not 4 attempts
    assert calls[1] - calls[0] >= 30                              # waited before the single retry
    with pytest.raises(ProviderError):
        c.get("/b")
    assert calls[2] - calls[1] >= 60                              # second failure means a longer wait for everyone


def test_live_mode_falls_back_to_paper_without_safeguards():
    w = World(); w.add(1)
    e = make_engine(w, make_cfg(mode="live"))
    assert e.mode == "paper" and e.mode_notes
    assert e.db.one("SELECT COUNT(*) n FROM alerts WHERE kind='mode'")["n"] == 1


def test_tracking_records_prices_for_later_study():
    w, t, e = _entered()
    before = e.db.one("SELECT COUNT(*) n FROM snapshots")["n"]
    e.tracking_cycle()
    assert e.db.one("SELECT COUNT(*) n FROM snapshots")["n"] == before + 1


def test_loop_survives_exceptions():
    w = World(); e = make_engine(w)
    calls = []

    def bad():
        calls.append(1)
        if len(calls) >= 2:
            e.stop_event.set()
        raise RuntimeError("boom")
    e.stop_event.wait = lambda s: None
    e._loop("test", bad, 0)
    assert len(calls) == 2 and e.db.one("SELECT COUNT(*) n FROM alerts WHERE kind='system'")["n"] == 2


# ----------------------------------------------------------------------------- live executor (stubbed network)
class _StubRPC:
    def __init__(self, sol=5.0, tokens=1_000_000): self.sol, self.tokens, self.simulated = sol, tokens, 0
    def sol_balance(self, owner): return self.sol
    def token_balance_raw(self, owner, mint): return self.tokens
    def simulate(self, tx): self.simulated += 1; return True, ""


class _StubJupiter:
    def __init__(self, tx, status="Success"): self.tx, self.status, self.executed = tx, status, []
    def order(self, i, o, amount, bps=None, taker=None):
        out = int(amount / LAMPORTS / 1e-5 * 1e6) if o != "So11111111111111111111111111111111111111112" else int(amount / 1e6 * 1e-5 * LAMPORTS)
        return {"in_amount": amount, "out_amount": out, "transaction": self.tx, "request_id": "req1", "error_code": None, "error_message": None}
    def execute(self, signed, rid):
        self.executed.append((signed, rid))
        return {"status": self.status, "signature": "SIG123", "code": 0 if self.status == "Success" else -1000, "error": "failed to land"}


def _wallet_and_tx():
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
    pub = key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    msg = b"\x80" + bytes([1, 0, 1, 2]) + pub + b"\x07" * 32 + b"rest"
    return Wallet(b58encode(seed + pub)), base64.b64encode(b"\x01" + b"\x00" * 64 + msg).decode()


def test_live_executor_buy_and_sell_flow():
    wallet, tx = _wallet_and_tx()
    jup, rpc = _StubJupiter(tx), _StubRPC()
    ex = LiveExecutor(make_cfg(), jup, rpc, wallet)
    f = ex.buy("MintX", 0.5, 1e-5, 6)
    assert f.ok and f.mode == "live" and f.tx_sig == "SIG123" and abs(f.tokens_raw - 50_000_000_000) <= 1 and rpc.simulated == 1
    assert jup.executed[0][1] == "req1" and jup.executed[0][0] != tx          # what was sent is the SIGNED transaction
    rpc.tokens = 400
    f = ex.sell("MintX", 1000, 1e-5, 6)
    assert f.ok and f.tokens_raw == 400                                       # never sells more than the wallet holds
    rpc.tokens = 0
    assert not ex.sell("MintX", 1000, 1e-5, 6).ok


def test_live_executor_refuses_and_reports_failures():
    wallet, tx = _wallet_and_tx()
    ex = LiveExecutor(make_cfg(), _StubJupiter(tx), _StubRPC(sol=0.1), wallet)
    assert "not enough SOL" in ex.buy("MintX", 0.5, 1e-5, 6).error
    ex = LiveExecutor(make_cfg(), _StubJupiter(""), _StubRPC(), wallet)
    assert "could not build" in ex.buy("MintX", 0.5, 1e-5, 6).error
    ex = LiveExecutor(make_cfg(), _StubJupiter(tx, status="Failed"), _StubRPC(), wallet)
    assert "swap failed" in ex.buy("MintX", 0.5, 1e-5, 6).error
    ex = LiveExecutor(make_cfg(), _StubJupiter(tx), _StubRPC(), wallet)
    assert "price impact" in ex.buy("MintX", 0.5, 0.5e-5, 6).error            # market moved against the reference


# ----------------------------------------------------------------------------- backtest
T0 = 1_700_000_000.0


def _rec(db, mint, ts, score=90.0, conf=6, atr=3.0, cls="strong", verdict="PASS", price=1e-9):
    db.insert("evaluations", {"mint": mint, "symbol": mint, "ts": ts, "total_score": score, "classification": cls,
                              "decision": "ENTER", "price_sol": price,       # deliberately absurd: using it would be look-ahead-free but wrong
                              "features_json": json.dumps({"confirmations": conf, "atr_pct": atr, "chg_h1": 10, "chg_m5": 2, "x": score / 100}),
                              "security_json": json.dumps({"verdict": verdict})})


def _snap(db, mint, ts, price_sol, liq=200_000.0):
    db.insert("snapshots", {"mint": mint, "ts": ts, "price_usd": price_sol * 150, "price_sol": price_sol, "liquidity_usd": liq,
                            "chg_m5": 0.0, "buys_m5": 10, "sells_m5": 10})


def _bt_cfg(**o):
    return make_cfg(**{"execution.paper_fail_rate": 0.0, **o})


def test_backtest_fills_after_signal_takes_profit_and_writes_off_dead_tokens():
    db = Database(":memory:")
    _snap(db, "WIN", T0 - 60, 0.5e-5)                    # price BEFORE the signal must not be used
    _rec(db, "WIN", T0)
    for i, mult in enumerate([1.0, 1.05, 1.14, 1.27, 1.55, 1.60, 1.2]):
        _snap(db, "WIN", T0 + 30 + i * 60, 1e-5 * mult)
    _rec(db, "DEAD", T0 + 10)
    _snap(db, "DEAD", T0 + 40, 2e-5)                     # filled, then the token vanishes
    _rec(db, "LATE", T0 + 20)
    _snap(db, "LATE", T0 + 20 + 900, 1e-5)               # first price 15 minutes later: untradeable
    _rec(db, "WEAK", T0 + 30, score=70.0, cls="potential")
    _snap(db, "WEAK", T0 + 60, 1e-5)
    _rec(db, "SCAM", T0 + 30, verdict="REJECT")
    _snap(db, "SCAM", T0 + 60, 1e-5)
    _snap(db, "TICK", T0 + 2 * 3600, 1e-5)               # time passes
    r = run_backtest(_bt_cfg(), db)
    trades = {t["symbol"]: t for t in r["trade_list"]}
    assert set(trades) == {"WIN", "DEAD"}
    assert trades["WIN"]["pnl_sol"] > 0 and trades["WIN"]["opened"] == T0 + 30
    assert trades["DEAD"]["ret_pct"] == pytest.approx(-100, abs=1) and r["worthless"] == 1
    assert r["skipped"]["no_price_after_signal"] == 1
    assert r["trades"] == 2 and r["warning"]             # honest about tiny samples
    assert r["max_drawdown_pct"] < 0 and r["final_sol"] == pytest.approx(10 + sum(t["pnl_sol"] for t in r["trade_list"]), abs=1e-6)


def test_backtest_costs_make_a_flat_market_lose_money():
    db = Database(":memory:")
    _rec(db, "FLAT", T0)
    for i in range(400):
        _snap(db, "FLAT", T0 + 30 + i * 60, 1e-5)
    r = run_backtest(_bt_cfg(), db)
    assert r["trades"] == 1 and r["trade_list"][0]["pnl_sol"] < 0 and "holding time" in r["trade_list"][0]["reason"]


def test_backtest_failed_transactions_and_threshold_comparison():
    db = Database(":memory:")
    for i, score in enumerate([82, 86, 91, 95]):
        m = f"M{i}"
        _rec(db, m, T0 + i * 4000, score=score)
        for j in range(5):
            _snap(db, m, T0 + i * 4000 + 30 + j * 60, 1e-5 * (1 + 0.1 * j))
    r = run_backtest(_bt_cfg(**{"execution.paper_fail_rate": 1.0}), db)
    assert r["trades"] == 0 and r["skipped"]["failed_tx"] == 4 and r["final_sol"] < 10       # fees still paid
    rows = compare(_bt_cfg(), db, [80, 90, 99])
    assert [x["trades"] for x in rows] == [4, 2, 0]


# ----------------------------------------------------------------------------- ML
def test_labelling_uses_only_later_prices_and_counts_vanished_tokens_as_losses():
    cfg = make_cfg(); db = Database(":memory:")
    for name, path in (("UP", [1, 1.1, 1.35]), ("DOWN", [1, 0.9, 0.8]), ("GONE", [1, 1.01])):
        db.insert("evaluations", {"mint": name, "ts": T0, "decision": "WATCH", "features_json": "{}"})
        _snap(db, name, T0 - 100, 9.0)                   # a huge earlier price that must be ignored
        gap = 1800 if name != "GONE" else 600
        for i, p in enumerate(path):
            _snap(db, name, T0 + 60 + i * gap, p * 1e-5)
    db.insert("evaluations", {"mint": "REJ", "ts": T0, "decision": "REJECT", "features_json": "{}"})
    assert label_evaluations(cfg, db, T0 + 3 * 3600) == 3
    lab = {r["mint"]: r for r in db.query("SELECT e.mint, l.* FROM labels l JOIN evaluations e ON e.id=l.evaluation_id")}
    assert (lab["UP"]["label"], lab["UP"]["outcome"]) == (1, "target")
    assert (lab["DOWN"]["label"], lab["DOWN"]["outcome"]) == (0, "stopped")
    assert (lab["GONE"]["label"], lab["GONE"]["outcome"]) == (0, "data_vanished")
    assert label_evaluations(cfg, db, T0 + 1000) == 0    # too early to judge: nothing labelled


def test_ml_refuses_small_data_then_trains_out_of_sample_and_needs_human_activation(tmp_path):
    import random
    cfg = make_cfg(); db = Database(":memory:"); ml = MLEngine(cfg, db, tmp_path)
    assert ml.train()["ok"] is False and ml.predict({"signal": 1.0}) is None
    rng = random.Random(0)
    for i in range(500):
        sig = rng.random()
        eid = db.insert("evaluations", {"mint": f"m{i}", "ts": T0 + i * 600, "decision": "WATCH",
                                        "features_json": json.dumps({"signal": sig, "noise": rng.random()})})
        db.insert("labels", {"evaluation_id": eid, "label": int(sig + rng.gauss(0, 0.15) > 0.6), "ret_pct": 0, "outcome": "x", "computed_at": 0})
    res = ml.train()
    assert res["ok"] and res["metrics"]["auc"] > 0.8 and res["metrics"]["beats_baseline"]
    assert res["metrics"]["useful_features"][0]["name"] == "signal"
    v = ml.versions()[0]
    assert v["status"] == "candidate" and v["n_test"] >= 30
    assert ml.predict({"signal": 0.9, "noise": 0.5}) is None                 # trained, but not in use
    assert ml.activate(v["id"])["ok"]
    assert ml.predict({"signal": 0.95, "noise": 0.5}) > 0.7 > 0.3 > ml.predict({"signal": 0.05, "noise": 0.5})
    assert db.one("SELECT COUNT(*) n FROM strategy_changes")["n"] == 1         # the change is on record
    ml.deactivate()
    assert ml.predict({"signal": 0.9}) is None


# ----------------------------------------------------------------------------- dashboard API
def _http(app, method, path, headers=None, body=b""):
    async def run():
        sent = []
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
                 "raw_path": path.encode(), "query_string": b"", "root_path": "", "scheme": "http",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
                 "client": ("127.0.0.1", 5555), "server": ("test", 80)}
        done = False

        async def receive():
            nonlocal done
            if done:
                await asyncio.sleep(3600)
            done = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(m):
            sent.append(m)
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return start["status"], {k.decode(): v.decode() for k, v in start["headers"]}, data
    return asyncio.run(run())


def test_new_coin_is_remembered_until_old_enough_then_analysed():
    """A coin seen at launch scrolls off the 'newest' list long before it is old enough to analyse.
    The bot must remember it and come back, not forget it."""
    w = World(); t = w.add(1, age_min=2.0)
    e = make_engine(w)
    assert e.scan_cycle() == [] and t.mint in e._nursery          # too young: nothing analysed, but remembered
    assert time.time() < e._nursery[t.mint] <= time.time() + 46   # ...and its price is read again within the minute
    t.in_new_pools = False                                        # it has left every list
    assert e.scan_cycle() == [] and t.mint in e._nursery          # not due yet, still remembered
    t.age_min = 16.0
    e._nursery[t.mint] = time.time() - 1                          # the wait is over
    r = e.scan_cycle()
    assert [x["snap"].mint for x in r] == [t.mint] and t.mint not in e._nursery
    assert e.db.one("SELECT discovered_via v FROM evaluations")["v"] == "spotted at launch"


def test_nursery_gives_up_on_dead_and_hopeless_coins():
    w = World(); quiet = w.add(1, age_min=2.0); gone = w.add(2, age_min=2.0)
    e = make_engine(w)
    e.scan_cycle()
    assert {quiet.mint, gone.mint} <= set(e._nursery)
    for t in (quiet, gone):
        t.in_new_pools = False
        e._nursery[t.mint] = time.time() - 1
    quiet.age_min, gone.listed = 500.0, False                     # one is now old, one has vanished
    e.cfg.filters.min_volume_h1_usd = 10 ** 12                    # ...and the old one never got busy enough
    e.scan_cycle()
    assert quiet.mint not in e._nursery
    assert gone.mint in e._nursery                                # no price data: it may just be too new, so keep asking...
    e._no_data[gone.mint] -= 31 * 60                              # ...but not for ever
    e._nursery[gone.mint] = time.time() - 1
    e.scan_cycle()
    assert gone.mint not in e._nursery


def test_brand_new_coin_with_no_price_data_yet_is_picked_up_when_it_appears():
    w = World(); t = w.add(1, age_min=0.5)
    t.listed = False                                              # on the 'newest' list, but the price feed has nothing yet
    e = make_engine(w)
    e._hints[t.mint] = {"mint": t.mint}
    e._nursery[t.mint] = 0.0                                      # as if just seen on the newest-pools list
    e.search_cycle()
    assert t.mint in e._nursery and t.mint in e._no_data and e.system_status()["search"]["seen"] == 0
    t.listed, t.age_min = True, 16.0                              # a quarter of an hour later it is trading and old enough
    e._nursery[t.mint] = time.time() - 1
    assert [x["snap"].mint for x in e.scan_cycle()] == [t.mint] and t.mint not in e._no_data


def test_search_and_analysis_are_separate_continuous_jobs():
    w = World(); a = w.add(1); b = w.add(2)
    e = make_engine(w)
    assert e.search_cycle() == 2 and e.db.one("SELECT COUNT(*) n FROM evaluations")["n"] == 0    # searching analyses nothing
    st = e.system_status()["search"]
    assert st["queued"] == 2 and st["seen"] == 2 and st["passed"] == 2 and st["analysed"] == 0 and st["last_s"] is not None
    first = e.analyse_next()
    assert first is not None and e.db.one("SELECT COUNT(*) n FROM evaluations")["n"] == 1
    assert e.search_cycle() == 1                                   # the analysed coin is not queued again
    assert e.analyse_next() is not None and e.analyse_next() is None and e.system_status()["search"]["analysed"] == 2
    e.search_cycle()
    assert e.system_status()["search"]["seen"] == 2                # counts coins, not repeat looks


def test_stale_queue_entries_are_not_analysed():
    w = World(); w.add(1)
    e = make_engine(w)
    e.search_cycle()
    e._queue[0][0].fetched_at -= 3600                              # the price is an hour old by the time its turn comes
    assert e.analyse_next() is None and e.db.one("SELECT COUNT(*) n FROM evaluations")["n"] == 0


def test_coin_picture_is_read_and_reaches_the_dashboard():
    from memebot.providers.dexscreener import parse_pair
    w = World(); t = w.add(1)
    pair = w._pair(t)
    pair["info"] = {"imageUrl": "https://cdn.example/coin.png"}
    assert parse_pair(pair).image_url == "https://cdn.example/coin.png"
    for bad in ("http://cdn.example/x.png", "javascript:alert(1)", 5, None):      # only plain https links are kept
        pair["info"] = {"imageUrl": bad}
        assert parse_pair(pair).image_url == ""
    w2, t2, e = _entered()
    row = e.db.one("SELECT id, snapshot_json FROM evaluations ORDER BY id DESC LIMIT 1")
    snap = json.loads(row["snapshot_json"]); snap["image_url"] = "https://cdn.example/coin.png"
    e.db.execute("UPDATE evaluations SET snapshot_json=? WHERE id=?", (json.dumps(snap), row["id"]))
    s = json.loads(_http(create_app(e), "GET", "/api/state")[2])
    assert s["scanner"][0]["image"] == s["positions"][0]["image"] == s["trades"][0]["image"] == "https://cdn.example/coin.png"


def test_graduations_are_read_from_the_blockchain_and_watched_until_old_enough():
    w = World(); t = w.add(1, age_min=1.0)
    t.in_new_pools = False                                        # on no list at all: only the blockchain knows about it
    w.graduations = [("SigOld", "MintThatIsNotOnThePriceFeedYet11111111111"), ("SigNew", t.mint)]
    e = make_engine(w)
    assert e.scan_cycle() == []                                   # too young to analyse...
    assert t.mint in e._nursery and e.launches.found == 2         # ...but caught and being watched
    assert e.db.one("SELECT COUNT(*) n FROM snapshots WHERE mint=?", (t.mint,))["n"] == 1      # price recording started
    assert e.system_status()["search"]["graduates"] == 2
    assert "launches" in {p["name"] for p in e.system_status()["providers"]}
    e._launch_polled = 0
    e.search_cycle()
    assert e.launches.found == 2                                  # nothing new: the same graduations are not counted twice
    w.graduations.append(("SigNewer", w.add(2, age_min=1.0).mint))
    e._launch_polled = 0
    e.search_cycle()
    assert e.launches.found == 3
    t.age_min = 16.0
    e._nursery[t.mint] = time.time() - 1
    r = e.scan_cycle()
    assert t.mint in [x["snap"].mint for x in r]
    assert e.db.one("SELECT discovered_via v FROM evaluations WHERE mint=?", (t.mint,))["v"] == "pump.fun graduate"


def test_graduation_parser_only_accepts_real_graduations():
    from memebot.providers.launches import WSOL, parse_graduation
    mint = "AKk2b9fNi2vA6KsK6eQbjeXa66yzTPkiG4KtStJDpump"
    ok = {"blockTime": 1796900000, "meta": {"err": None, "logMessages": ["Program log: Instruction: MigrateV2"],
                                             "postTokenBalances": [{"mint": mint}, {"mint": WSOL}]}}
    assert parse_graduation(ok) == {"mint": mint, "ts": 1796900000.0}
    bad = [None, {}, {"meta": None},
           {**ok, "meta": {**ok["meta"], "err": {"InstructionError": [0, "Custom"]}}},                 # failed transaction
           {**ok, "meta": {**ok["meta"], "logMessages": ["Program log: Instruction: Buy"]}},           # an ordinary trade
           {**ok, "meta": {**ok["meta"], "postTokenBalances": [{"mint": WSOL}]}},                      # no coin
           {**ok, "meta": {**ok["meta"], "postTokenBalances": [{"mint": mint}, {"mint": "x" * 40}]}}]  # two coins: not a graduation
    assert [parse_graduation(b) for b in bad] == [None] * len(bad)


def test_graduation_feed_survives_a_failing_rpc_and_resumes():
    from memebot.http import HttpClient, ProviderError
    from memebot.providers.launches import GraduationFeed
    state = {"fail_tx": True}
    sigs = ["S3", "S2", "S1"]                                     # newest first

    def transport(method, url, params, body, headers, timeout):
        if body["method"] == "getSignaturesForAddress":
            until = body["params"][1].get("until")
            out = sigs[: sigs.index(until)] if until in sigs else sigs
            return 200, {"result": [{"signature": s, "err": None} for s in out]}, {}
        if state["fail_tx"] and body["params"][0] == "S2":
            return 500, None, {}
        return 200, {"result": {"blockTime": 1, "meta": {"err": None, "logMessages": ["Program log: Instruction: Migrate"],
                                                         "postTokenBalances": [{"mint": "Mint" + body["params"][0] + "x" * 30}]}}}, {}

    f = GraduationFeed(client=HttpClient("launches", "https://rpc.test", rate_per_min=0, retries=0, transport=transport, sleep=lambda s: None))
    assert [g["mint"][:6] for g in f.poll()] == ["MintS1"]        # S2 could not be read: stop there, keep what we have
    state["fail_tx"] = False
    assert [g["mint"][:6] for g in f.poll()] == ["MintS2", "MintS3"]      # picks up exactly where it stopped
    assert f.poll() == [] and f.found == 3


def test_graduation_feed_skips_a_transaction_it_can_never_read():
    """Found on live data: one unreadable transaction must not block every later graduation."""
    from memebot.http import HttpClient
    from memebot.providers.launches import MAX_TX_VERSION, GraduationFeed
    sigs, asked = ["S3", "S2", "S1"], []

    def transport(method, url, params, body, headers, timeout):
        if body["method"] == "getSignaturesForAddress":
            until = body["params"][1].get("until")
            return 200, {"result": [{"signature": s, "err": None} for s in (sigs[: sigs.index(until)] if until in sigs else sigs)]}, {}
        asked.append(body["params"][1]["maxSupportedTransactionVersion"])
        if body["params"][0] == "S2":
            return 200, {"error": {"code": -32015, "message": "Transaction version (9) is not supported"}}, {}
        return 200, {"result": {"blockTime": 1, "meta": {"err": None, "logMessages": ["Program log: Instruction: MigrateV2"],
                                                         "postTokenBalances": [{"mint": "Mint" + body["params"][0] + "x" * 30}]}}}, {}

    f = GraduationFeed(client=HttpClient("launches", "https://rpc.test", rate_per_min=0, retries=0, transport=transport, sleep=lambda s: None))
    got = [g["mint"][:6] for _ in range(4) for g in f.poll()]
    assert got == ["MintS1", "MintS3"] and set(asked) == {MAX_TX_VERSION} and MAX_TX_VERSION >= 1
    sigs.insert(0, "S4"); sigs.insert(0, "S5")                    # the same coin graduating in two transactions counts once
    f2 = [g["mint"] for g in f.poll()]
    assert len(f2) == 2 and f.found == 4


def _record_prices(e, t, minutes, per_min=2, drift=0.004):
    """Simulate the bot having recorded this coin's price itself for a while."""
    now, p = time.time(), t.price_usd * (1 - drift) ** (minutes * per_min)
    for i in range(minutes * per_min):
        p *= 1 + drift
        e.db.insert("snapshots", {"mint": t.mint, "ts": now - (minutes * per_min - i) * 60 / per_min, "price_usd": p,
                                  "price_sol": p / 150, "liquidity_usd": t.liquidity, "vol_m5": 5000.0, "source": "dexscreener"})


def test_own_price_charts_are_used_when_the_chart_feed_is_blocked():
    from memebot.engines import technical as ta
    w = World(); t = w.add(1)
    e = make_engine(w)
    w.fail_hosts.add("api.geckoterminal.com")                     # the shared-address problem: every request refused
    assert e.candles(t.pool, 40, mint=t.mint) == {}               # nothing recorded yet: honestly no chart
    _record_prices(e, t, minutes=45)
    frames = e.candles(t.pool, 40, mint=t.mint)
    m1 = frames["1m"]
    assert frames["source"] == "own" and 44 <= len(m1) <= 47 and (m1["high"] >= m1["low"]).all() and (m1["volume"] > 0).all()
    assert list(m1["ts"]) == sorted(m1["ts"]) and m1["open"].iloc[5] == pytest.approx(m1["close"].iloc[4])
    assert ta.analyse(frames)["available"]
    r = e.evaluate(e.dex.snapshots([t.mint], 150.0)[t.mint], "test")
    tech = next(c for c in r["score"].categories if c.name == "technical")
    assert tech.status == "estimated" and "own price checks" in tech.reasons[0]


def test_real_chart_feed_is_preferred_when_it_works():
    w = World(); t = w.add(1)
    e = make_engine(w)
    _record_prices(e, t, minutes=45)
    frames = e.candles(t.pool, 40, mint=t.mint)
    assert "source" not in frames and len(frames["1m"]) > 100


def test_promising_new_coins_have_their_price_recorded_while_they_wait():
    w = World(); t = w.add(1, age_min=2.0); small = w.add(2, age_min=2.0, liquidity=500.0)
    e = make_engine(w)
    e.search_cycle()
    n = lambda tok: e.db.one("SELECT COUNT(*) n FROM snapshots WHERE mint=?", (tok.mint,))["n"]       # noqa: E731
    assert n(t) == 1 and n(small) == 0                            # only coins with enough money in the pool
    assert e._nursery[t.mint] <= time.time() + 46                 # looked at again within the minute, not in 13
    e.search_cycle()
    assert n(t) == 1                                              # ...but not recorded more than once per 45 s
    e._sampled[t.mint] -= 60
    e._nursery[t.mint] = time.time() - 1
    e.search_cycle()
    assert n(t) == 2


def test_blocked_feed_fails_fast_and_never_stalls_the_search():
    from memebot.http import HttpClient, ProviderError
    now, slept, calls = [1000.0], [], []
    codes = [429, 429, 200]

    def transport(method, url, params, body, headers, timeout):
        calls.append(now[0])
        c = codes.pop(0)
        return c, ({"ok": 1} if c == 200 else None), {}

    c = HttpClient("g", "https://x.test", rate_per_min=600, retries=3, transport=transport, sleep=lambda s: slept.append(s),
                   clock=lambda: now[0], cooldown_429=30, fail_fast=True)
    for _ in range(5):                                            # one real request, then instant refusals
        with pytest.raises(ProviderError):
            c.get("/a")
    assert len(calls) == 1 and sum(slept) < 1
    now[0] += 31                                                  # cooldown over: ask again (refused again)...
    with pytest.raises(ProviderError):
        c.get("/a")
    now[0] += 31                                                  # ...and again, this time it works
    assert c.get("/a") == {"ok": 1} and len(calls) == 3 and sum(slept) < 1


def test_telegram_buttons_work_like_commands():
    """Bottom-keyboard labels and quick buttons run the same commands; only read-only views are one-tap inline."""
    from memebot.http import HttpClient
    from memebot.notify import Notifier
    posts, updates = [], []

    def transport(method, url, params, body, headers, timeout):
        if url.endswith("/getUpdates"):
            r = list(updates); updates.clear()
            return 200, {"ok": True, "result": r}, {}
        posts.append((url.rsplit("/", 1)[1], body))
        return 200, {"ok": True}, {}

    n = Notifier("tok", "42", HttpClient("telegram", "https://t.test", rate_per_min=0, transport=transport))
    w = World(); w.add(1); e = make_engine(w)
    msg = lambda i, text, chat=42: {"update_id": i, "message": {"text": text, "chat": {"id": chat}}}          # noqa: E731
    cb = lambda i, data: {"update_id": i, "callback_query": {"id": str(i), "data": data, "message": {"chat": {"id": 42}}}}  # noqa: E731

    def run(*ups):
        posts.clear(); updates.extend(ups); n.poll(e.on_command, e.on_callback)
        return [b for name, b in posts if name == "sendMessage"]

    out = run(msg(1, "📊 Status"), msg(2, "🧾 Trades"), msg(3, "💼 Coins held"))
    assert ["Memebot status" in out[0]["text"], "Finished trades" in out[1]["text"], "Coins held now" in out[2]["text"]] == [True] * 3
    quick = out[0]["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for row in quick for b in row] == ["cmd:/status", "cmd:/trades", "cmd:/holding", "cmd:/dashboard", "cmd:/help"]
    out = run(msg(4, "❓ Help"))
    labels = [b["text"] for row in out[0]["reply_markup"]["keyboard"] for b in row]
    assert "📊 Status" in labels and "🛑 Stop buying" in labels and out[0]["reply_markup"]["is_persistent"]
    run(msg(5, "🛑 Stop buying")); assert e.risk.killed
    run(msg(6, "▶️ Resume buying")); assert not e.risk.killed
    out = run(cb(7, "cmd:/trades"))
    assert "Finished trades" in out[0]["text"] and ("answerCallbackQuery", {"callback_query_id": "7", "text": ""}) in posts
    assert run(cb(8, "cmd:/stop")) == [] and not e.risk.killed          # stopping is never a one-tap inline button
    assert run(msg(9, "/stop", chat=99)) == [] and not e.risk.killed    # strangers are ignored
    n.setup()
    assert posts[-1][0] == "setMyCommands" and {c["command"] for c in posts[-1][1]["commands"]} >= {"status", "trades", "holding"}


def test_dashboard_profit_for_today_session_and_all_time():
    w, t, e = _entered()
    e.session_start_equity = e.portfolio.equity()                 # the session starts now, after the buy and its fees
    for _ in range(2):
        t.price_usd *= 1.5
        e.monitor_cycle()
    s = json.loads(_http(create_app(e), "GET", "/api/state")[2])
    p, eq = s["overview"]["pnl"], s["overview"]["equity_sol"]
    assert set(p) == {"today", "session", "all"}
    assert p["all"]["sol"] == pytest.approx(eq - s["overview"]["starting_sol"]) == pytest.approx(s["overview"]["total_pnl_sol"])
    assert p["session"]["sol"] > 0 and p["session"]["sol"] > p["all"]["sol"]      # the session missed the entry fee
    assert p["today"]["pct"] == pytest.approx(s["overview"]["day_pct"])
    assert p["all"]["banked_sol"] == pytest.approx(s["overview"]["realised_pnl_sol"], abs=0.01)


def test_dashboard_state_and_controls():
    w, t, e = _entered()
    app = create_app(e)
    code, _, body = _http(app, "GET", "/api/state")
    s = json.loads(body)
    assert code == 200 and s["overview"]["active_positions"] == 1 and s["positions"][0]["symbol"] == "TST1"
    assert s["scanner"][0]["score"] >= 80 and s["system"]["mode"] == "paper" and len(s["trades"]) == 1
    assert {p["name"] for p in s["system"]["providers"]} >= {"dexscreener", "geckoterminal", "rugcheck", "jupiter", "solana-rpc"}
    code, _, body = _http(app, "GET", f"/api/analysis/{s['scanner'][0]['eval_id']}")
    a = json.loads(body)
    assert code == 200 and len(a["breakdown"]["categories"]) == 8 and a["plan"]["confirmations"] and a["security"]["verdict"] == "PASS"
    assert _http(app, "POST", "/api/act/kill")[0] == 400                      # missing anti-CSRF header
    assert _http(app, "POST", "/api/act/kill", {"x-memebot": "1"})[0] == 200 and e.risk.killed
    _http(app, "POST", "/api/act/resume", {"x-memebot": "1"})
    assert not e.risk.killed
    code, _, body = _http(app, "POST", "/api/act/arm_live", {"x-memebot": "1"}, b'{"confirm":"ARM LIVE TRADING"}')
    assert json.loads(body)["ok"] is False                                    # paper mode can never be armed
    code, _, body = _http(app, "POST", "/api/act/close_position", {"x-memebot": "1"}, json.dumps({"id": s["positions"][0]["id"]}).encode())
    assert json.loads(body)["ok"] and e.portfolio.open_positions() == []
    code, _, body = _http(app, "POST", "/api/act/backtest", {"x-memebot": "1"})
    assert code == 200 and "total_return_pct" in json.loads(body)
    assert _http(app, "GET", "/")[0] == 200


def test_dashboard_requires_login_when_password_is_set_and_never_leaks_secrets():
    w, t, e = _entered()
    e.secrets.dashboard_password = "s3cret-pass"
    e.secrets.wallet_private_key = "PRIVATEKEYVALUE"
    app = create_app(e)
    assert _http(app, "GET", "/api/state")[0] == 401
    assert _http(app, "GET", "/")[0] == 302
    assert _http(app, "POST", "/login", body=b"password=wrong")[0] == 401
    code, headers, _ = _http(app, "POST", "/login", body=b"password=s3cret-pass")
    assert code == 302 and "HttpOnly" in headers["set-cookie"] and "SameSite=strict" in headers["set-cookie"]
    cookie = headers["set-cookie"].split(";")[0]
    code, _, body = _http(app, "GET", "/api/state", {"cookie": cookie})
    assert code == 200 and b"s3cret-pass" not in body and b"PRIVATEKEYVALUE" not in body
    for _ in range(8):
        _http(app, "POST", "/login", body=b"password=guess")
    assert _http(app, "POST", "/login", body=b"password=s3cret-pass")[0] == 429   # brute-force lockout


# ----------------------------------------------------------------------------- what happened after "buy"
def _plan(e, mint):
    return json.loads(e.db.one("SELECT decision_json FROM evaluations WHERE mint=? ORDER BY id DESC", (mint,))["decision_json"])


def test_a_real_buy_is_marked_as_bought_on_the_coin():
    w, t, e = _entered()
    assert _plan(e, t.mint)["outcome"] == "bought"


def test_a_buy_that_was_held_back_says_so_and_gives_the_reason():
    w = World()
    t = w.add(1)
    e = make_engine(w)
    e.risk.kill("test")
    e.scan_cycle()
    assert not e.portfolio.open_positions()
    plan = _plan(e, t.mint)
    assert plan["action"] == "ENTER" and plan["outcome"] == "held" and plan["outcome_text"].startswith("Not bought: ")
    row = next(r for r in json.loads(_http(create_app(e), "GET", "/api/state")[2])["scanner"] if r["mint"] == t.mint)
    assert row["outcome"] == "held" and "stopped" in row["outcome_text"]


# ----------------------------------------------------------------------------- market cap ("MC") on messages
def test_market_cap_is_shown_on_buy_sell_and_held_coin_messages():
    from memebot import cards, messages
    assert [cards.mc(v) for v in (None, 0, 950, 45_300, 1_250_000, 2_100_000_000)] == ["", "", "$950", "$45.3K", "$1.25M", "$2.10B"]
    kw = dict(symbol="X", spent_sol=0.2, spent_usd=None, score=85, stop_pct=12, targets=[30], reasons=[], practice=True)
    assert "MC: <b>$1.25M</b>" in messages.bought(mc_usd=1_250_000, **kw) and "MC" not in messages.bought(**kw)
    m = messages.sold(symbol="X", pnl_sol=0.1, pnl_pct=30, pnl_usd=None, held_s=60, reason="r", balance_sol=10, practice=True,
                      mc_buy=1_000_000, mc_sell=1_300_000)
    assert "MC: <b>$1.00M → $1.30M</b>" in m
    w, t, e = _entered()
    pos = e.portfolio.open_positions()[0]
    assert e.mc_at(t.mint, pos["entry_price_sol"]) > 0
    assert "MC: $" in e.on_command("/holding")
    assert json.loads(_http(create_app(e), "GET", "/api/state")[2])["positions"][0]["mc_buy"] > 0

# ----------------------------------------------------------------------------- fake (robot-made) charts
def test_staircase_charts_and_robot_trading_are_recognised_but_normal_ones_are_not():
    import random
    from memebot.engines import chart_check as cc
    rng = random.Random(7)
    stairs = [1.0]
    while len(stairs) < 90:
        for _ in range(rng.randint(4, 9)):
            stairs.append(stairs[-1] * (1 + 0.004 * rng.uniform(0.8, 1.2)))
        stairs.append(stairs[-1] * (1 - rng.uniform(0.02, 0.05)))
    assert "staircase" in cc.staircase(stairs)
    normal = [1.0]
    for _ in range(90):
        normal.append(normal[-1] * (1 + 0.004 + rng.gauss(0, 0.01 * rng.expovariate(1))))
    assert cc.staircase(normal) is None and cc.staircase(stairs[:10]) is None       # too short to judge
    dust = [{"usd": 2.0 + i % 3} for i in range(180)] + [{"usd": 291.0}] * 20      # what the real case looked like
    assert "tiny" in cc.robot_trades(dust)
    assert "repeated" in cc.robot_trades([{"usd": 20.0 + i % 25} for i in range(150)] + [{"usd": 291.0}] * 8)
    assert cc.robot_trades([{"usd": 20.0 + (i * 37) % 180} for i in range(200)]) is None
    assert cc.lopsided(4571, 1444, -31.0) and not cc.lopsided(4571, 1444, 60.0) and not cc.lopsided(549, 425, -16.0)


def test_a_coin_traded_by_a_robot_is_not_bought():
    w = World()
    t = w.add(1, trades=[("buy", 2.0 + i % 3) for i in range(200)])
    e = make_engine(w)
    r = e.scan_cycle()[0]
    assert r["decision"].action == "REJECT" and not e.portfolio.open_positions()
    assert any("Fake-looking trading" in c for c in r["sec"].critical)


def test_a_held_coin_is_sold_when_its_trading_turns_robot_made():
    w, t, e = _entered()
    assert e.portfolio.open_positions()
    t.trades = [("buy", 2.0 + i % 3) for i in range(200)]
    e.db.execute("UPDATE positions SET last_security_check=0")
    e.monitor_cycle()
    assert not e.portfolio.open_positions()
    assert "Fake-looking trading" in e.db.one("SELECT exit_reason r FROM positions")["r"]
