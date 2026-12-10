"""The Wallets tab: who the bot watches and what each trader did. Run with:  python -m pytest"""
from __future__ import annotations

import json
import time

import pytest

from memebot.engines.signer import b58encode
from memebot.engines.smart_money import WalletTrade, wallet_positions, wallet_stats
from memebot.web import create_app

from .fakes import World, make_engine, mint_name
from .test_system import _http

A, B = b58encode(bytes([7] * 32)), b58encode(bytes([9] * 32))
H = {"x-memebot": "1"}


def T(mint, side, sol, tokens, ts, wallet=A):
    return WalletTrade(f"sig{mint}{side}{ts}", wallet, mint, ts, side, sol, tokens)


def test_per_coin_results_add_up_to_the_wallet_totals():
    trades = [T("WIN", "buy", 1.0, 100, 10), T("WIN", "sell", 3.0, 100, 20),            # +2.0, fully sold
              T("HALF", "buy", 2.0, 200, 30), T("HALF", "sell", 1.5, 100, 40),          # sold half for 1.5 (cost 1.0): +0.5, still holding
              T("LOSS", "buy", 1.0, 50, 50), T("LOSS", "buy", 1.0, 50, 55), T("LOSS", "sell", 0.5, 100, 60),   # -1.5
              T("HELD", "buy", 0.7, 10, 70),
              T("OLD", "sell", 4.0, 10, 80)]                                            # bought before tracking: cost unknown
    P = {p["mint"]: p for p in wallet_positions(trades)}
    assert [p["mint"] for p in wallet_positions(trades)][0] == "OLD"                    # newest activity first
    assert P["WIN"]["status"] == "sold" and P["WIN"]["realised_sol"] == pytest.approx(2.0) and P["WIN"]["realised_pct"] == pytest.approx(200)
    assert P["HALF"]["status"] == "part sold" and P["HALF"]["realised_sol"] == pytest.approx(0.5) and P["HALF"]["cost_left"] == pytest.approx(1.0) and P["HALF"]["tokens_left"] == pytest.approx(100)
    assert P["LOSS"]["status"] == "sold" and P["LOSS"]["realised_sol"] == pytest.approx(-1.5) and P["LOSS"]["buys"] == 2 and P["LOSS"]["realised_pct"] == pytest.approx(-75)
    assert P["HELD"]["status"] == "holding" and P["HELD"]["realised_pct"] is None and P["HELD"]["bought_sol"] == pytest.approx(0.7)
    assert P["OLD"]["status"] == "unknown" and P["OLD"]["realised_pct"] is None and P["OLD"]["unknown_cost_sol"] == 4.0   # never a made-up profit
    st = wallet_stats(trades)
    assert sum(p["realised_sol"] for p in P.values()) == pytest.approx(st["realised_pnl_sol"]) == pytest.approx(1.0)
    assert st["closed"] == 3 == sum(1 for p in P.values() if p["realised_pct"] is not None)


def _seeded():
    w = World(); t = w.add(1)
    e = make_engine(w, helius=True)
    now = time.time()
    e.scan_cycle()                                               # the bot now knows coin 1 (symbol + a fresh price)
    e.smart.add_wallet(A, "early_buyer"); e.smart.add_wallet(B, "early_buyer")
    trades = [T(t.mint, "buy", 1.0, 1000, now - 600), T("Other111111111111111111111111111111111111111", "buy", 2.0, 5, now - 500),
              T("Other111111111111111111111111111111111111111", "sell", 5.0, 5, now - 100)]
    for x in trades:
        e.db.execute("INSERT INTO wallet_trades(sig,wallet,mint,ts,side,sol,tokens) VALUES(?,?,?,?,?,?,?)", (x.sig, x.wallet, x.mint, x.ts, x.side, x.sol, x.tokens))
    e.db.execute("UPDATE wallets SET score=72, status='tracked', updated_at=?, stats_json=? WHERE address=?", (now, json.dumps(wallet_stats(trades)), A))
    return w, t, e, create_app(e)


def get(app, path):
    code, _, body = _http(app, "GET", path)
    return code, json.loads(body)


def test_wallet_list_and_one_trader_in_detail():
    w, t, e, app = _seeded()
    code, L = get(app, "/api/wallets")
    assert code == 200 and L["on"] and L["total"] == 2 and L["proven"] == 1 and L["checked"] == 1
    first, second = L["wallets"]
    assert first["address"] == A and first["status"] == "tracked" and first["score"] == 72 and first["trades"] == 3
    assert first["closed"] == 1 and first["pnl_sol"] == pytest.approx(3.0) and first["win_rate"] == 1.0
    assert second["address"] == B and second["checked_at"] is None and second["trades"] == 0 and second["closed"] == 0
    code, D = get(app, f"/api/wallet/{A}")
    assert code == 200 and D["wallet"]["address"] == A and D["open"] == 1 and len(D["recent"]) == 3 and D["recent"][0]["side"] == "sell"
    P = {p["mint"]: p for p in D["positions"]}
    known = P[t.mint]
    assert known["symbol"] == "TST1" and known["status"] == "holding" and known["value_sol"] == pytest.approx(1000 * t.price_usd / w.sol_usd, rel=0.05)
    assert known["unrealised_sol"] == pytest.approx(known["value_sol"] - 1.0) and D["priced"] == 1 and D["unrealised_sol"] == pytest.approx(known["unrealised_sol"])
    other = P["Other111111111111111111111111111111111111111"]
    assert other["symbol"] == "" and other["status"] == "sold" and other["realised_sol"] == pytest.approx(3.0) and other["value_sol"] is None
    assert get(app, f"/api/wallet/{B}")[1]["positions"] == []
    assert get(app, "/api/wallet/nobody")[0] == 404


def test_follow_and_stop_watching_a_wallet():
    w, t, e, app = _seeded()
    post = lambda act, body: json.loads(_http(app, "POST", f"/api/act/{act}", H, json.dumps(body).encode())[2])     # noqa: E731
    for bad in ("", "hello", "0x0D1f6a2b62698335C74A7515B21C991FA8B77351", "l" * 40, A + "x" * 20):
        assert post("follow_wallet", {"address": bad})["ok"] is False, bad
    mine = b58encode(bytes([3] * 32))
    assert post("follow_wallet", {"address": f"  {mine} "})["ok"]
    L = get(app, "/api/wallets")[1]
    assert L["wallets"][0]["address"] == mine and L["wallets"][0]["source"] == "you" and L["total"] == 3   # yours are listed first
    assert post("follow_wallet", {"address": A})["ok"] and e.db.one("SELECT source, score FROM wallets WHERE address=?", (A,))["source"] == "you"
    assert post("unfollow_wallet", {"address": A})["ok"] and get(app, f"/api/wallet/{A}")[0] == 404
    assert e.db.one("SELECT COUNT(*) n FROM wallet_trades WHERE wallet=?", (A,))["n"] == 0
    assert post("unfollow_wallet", {"address": A})["ok"] is False
    assert _http(app, "POST", "/api/act/follow_wallet", {}, json.dumps({"address": mine}).encode())[0] == 400


def test_following_needs_a_helius_key():
    w = World(); w.add(1)
    e = make_engine(w)
    app = create_app(e)
    r = json.loads(_http(app, "POST", "/api/act/follow_wallet", H, json.dumps({"address": A}).encode())[2])
    assert r["ok"] is False and "Helius" in r["message"] and get(app, "/api/wallets")[1] == {**get(app, "/api/wallets")[1], "on": False, "wallets": []}


def test_wallet_lookups_are_spaced_out_and_yours_go_first():
    w = World(); w.add(1)
    e = make_engine(w, helius=True)
    looked = []
    e.smart.refresh_wallet = lambda a: looked.append(a)
    for i in range(5):
        e.smart.add_wallet(b58encode(bytes([20 + i] * 32)), "early_buyer")
    mine = b58encode(bytes([3] * 32))
    e.smart.add_wallet(mine, "you")
    e.db.execute("UPDATE wallets SET updated_at=? WHERE address=?", (time.time() - 3600, mine))   # checked an hour ago; the others never
    e.smart.poll(); e.smart.poll(); e.smart.poll()
    assert len(looked) == 2 and looked[0] == mine                # one batch, not three, and the wallet you follow first
    e.smart._last_poll -= 301
    e.smart.poll()
    assert len(looked) == 4
