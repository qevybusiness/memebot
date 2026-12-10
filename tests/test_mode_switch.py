"""Switching between practice and real money from Telegram and the dashboard. Run with:  python -m pytest"""
from __future__ import annotations

import json
import time

import pytest

from memebot.config import LIVE_CONFIRM_PHRASE
from memebot.db import Database
from memebot.engines.signer import b58encode
from memebot.http import HttpClient
from memebot.notify import KEYBOARD, Notifier
from memebot.web import create_app

from .fakes import World, blank_secrets, make_cfg, make_engine
from .test_system import _http

KEY = b58encode(bytes(range(1, 33)))
H = {"x-memebot": "1"}


def ready_secrets(**over):
    s = blank_secrets()
    s.wallet_private_key, s.live_confirm, s.dashboard_password = KEY, LIVE_CONFIRM_PHRASE, "pw"
    for k, v in over.items():
        setattr(s, k, v)
    return s


def boot(db=None, secrets=None, cfg=None):
    """One 'start of the bot' on a database that survives restarts."""
    w = World(); w.add(1)
    db = db or Database(":memory:")
    return w, make_engine(w, cfg, secrets=secrets or ready_secrets(), db=db), db


def wait_restart(w, n=1):
    for _ in range(200):
        if w.calls.count("RESTART") >= n:
            return True
        time.sleep(0.01)
    return False


def test_telegram_switch_to_real_money_needs_a_confirm_press_then_restarts_into_live():
    w, e, db = boot()
    assert e.mode == "paper" and e.live_ready()["ok"]
    ask = e.on_command("/live")
    assert "Switch to REAL MONEY?" in ask["text"] and e.live_ready()["wallet"] in ask["text"] and KEY not in ask["text"]
    assert "by itself" in ask["text"] and [d for _, d in ask["buttons"]] == ["golive:yes", "golive:no"]
    assert db.get_setting("mode_switch") is None and "RESTART" not in w.calls          # asking changes nothing
    said = e.on_callback("golive:yes")
    assert "Switching to REAL MONEY" in said and wait_restart(w) and e.stop_event.is_set()
    assert db.get_setting("mode_switch") == "live" and db.get_setting("live_armed") is True
    assert "Already switching" in e.on_callback("golive:yes") and w.calls.count("RESTART") == 1   # a double press does nothing more

    w2, e2, _ = boot(db)                                                                # the restarted bot
    assert e2.mode == "live" and e2.live_armed() and e2.wallet.address == e.live_ready()["wallet"]
    assert "already" in e2.on_command("/live").lower()
    assert "Already" in e2.on_callback("golive:yes") and "RESTART" not in w2.calls       # Telegram re-delivering the press is harmless

    assert "Switching to practice" in e2.on_command("/practice") and wait_restart(w2)
    assert db.get_setting("mode_switch") == "paper" and db.get_setting("live_armed") is False
    w3, e3, _ = boot(db)
    assert e3.mode == "paper" and e3.requested_mode == "paper" and not e3.mode_notes
    assert "Already" in e3.on_command("/practice") and "RESTART" not in w3.calls


def test_the_confirm_button_expires_and_cancel_changes_nothing():
    w, e, db = boot()
    assert "expired" in e.on_callback("golive:yes")                 # never asked: a stray or forged press does nothing
    e.on_command("/live")
    assert "Cancelled" in e.on_callback("golive:no") and "expired" in e.on_callback("golive:yes")
    e.on_command("/live")
    e._live_asked -= 121
    assert "expired" in e.on_callback("golive:yes")
    assert db.get_setting("mode_switch") is None and "RESTART" not in w.calls and e.mode == "paper"


@pytest.mark.parametrize("over, needs", [
    ({"wallet_private_key": ""}, "WALLET_PRIVATE_KEY"), ({"live_confirm": "yes"}, "LIVE_TRADING_CONFIRM"),
    ({"dashboard_password": ""}, "DASHBOARD_PASSWORD"), ({"wallet_private_key": "not-a-key!"}, "WALLET_PRIVATE_KEY"),
])
def test_real_money_cannot_be_switched_on_without_the_env_safeguards(over, needs):
    w, e, db = boot(secrets=ready_secrets(**over))
    said = e.on_command("/live")
    assert isinstance(said, str) and "can't be switched on" in said and needs in said
    e._live_asked = time.time()
    assert "can't be switched on" in e.on_callback("golive:yes")
    ok, msg = e.switch_mode("live", "test")
    assert not ok and db.get_setting("mode_switch") is None and "RESTART" not in w.calls
    # even a forced switch setting cannot get past a missing safeguard
    db.set_setting("mode_switch", "live")
    w2, e2, _ = boot(db, secrets=ready_secrets(**over))
    assert e2.mode == "paper" and e2.mode_notes


def test_the_switch_overrides_config_yaml_in_both_directions():
    w, e, db = boot(cfg=make_cfg(mode="live"))
    assert e.mode == "live" and not e.live_armed()                  # config.yaml alone still needs arming, as before
    assert e.switch_mode("paper", "test")[0] and wait_restart(w)
    w2, e2, _ = boot(db, cfg=make_cfg(mode="live"))
    assert e2.mode == "paper"                                       # the switch wins over config.yaml
    assert e2.switch_mode("bogus", "test")[0] is False


def test_leaving_real_money_warns_about_coins_still_held():
    w, e, db = boot(cfg=make_cfg(mode="live"))
    e.portfolio.open_positions = lambda: [{"id": 1}, {"id": 2}]
    ok, msg = e.switch_mode("paper", "test")
    assert ok and "still holds 2 real coin" in msg and "does NOT watch or sell" in msg


def test_strangers_cannot_switch_and_buttons_exist():
    posts, updates = [], []

    def transport(method, url, params, body, headers, timeout):
        if url.endswith("/getUpdates"):
            r = list(updates); updates.clear()
            return 200, {"ok": True, "result": r}, {}
        posts.append((url.rsplit("/", 1)[1], body))
        return 200, {"ok": True}, {}
    n = Notifier("tok", "42", HttpClient("telegram", "https://t.test", rate_per_min=0, transport=transport, retries=0))
    w, e, db = boot()
    updates += [{"update_id": 1, "message": {"text": "/live", "chat": {"id": 99}}},
                {"update_id": 2, "callback_query": {"id": "2", "data": "golive:yes", "message": {"chat": {"id": 99}}}}]
    n.poll(e.on_command, e.on_callback)
    assert posts == [] and e._live_asked == 0 and db.get_setting("mode_switch") is None
    updates.append({"update_id": 3, "message": {"text": "💵 Real money", "chat": {"id": 42}}})
    n.poll(e.on_command, e.on_callback)
    sent = [b for name, b in posts if name == "sendMessage"][-1]
    assert [b["callback_data"] for b in sent["reply_markup"]["inline_keyboard"][0]] == ["golive:yes", "golive:no"]
    assert db.get_setting("mode_switch") is None                    # the bottom button only asks: one tap never spends money
    labels = [t for row in KEYBOARD for t in row]
    assert "💵 Real money" in labels and "🧪 Practice" in labels


def test_dashboard_switch():
    w, e, db = boot(secrets=blank_secrets())
    app = create_app(e)                                             # no password in this test, so no login step
    state = json.loads(_http(app, "GET", "/api/state")[2])["system"]
    assert state["live_ready"]["ok"] is False and state["requested_mode"] == "paper" and state["switching"] is None
    post = lambda body: json.loads(_http(app, "POST", "/api/act/set_mode", H, json.dumps(body).encode())[2])     # noqa: E731
    assert post({"mode": "live"})["ok"] is False and "ARM LIVE TRADING" in post({"mode": "live"})["message"]
    r = post({"mode": "live", "confirm": "ARM LIVE TRADING"})
    assert r["ok"] is False and "WALLET_PRIVATE_KEY" in r["message"] and "<b>" not in r["message"]
    assert _http(app, "POST", "/api/act/set_mode", {}, b'{"mode":"live","confirm":"ARM LIVE TRADING"}')[0] == 400   # anti-CSRF header still required
    e.secrets = ready_secrets()
    ready = json.loads(_http(app, "GET", "/api/state")[2])["system"]["live_ready"]
    assert ready["ok"] and ready["wallet"] and KEY not in json.dumps(ready)
    r = post({"mode": "live", "confirm": "ARM LIVE TRADING"})
    assert r["ok"] and "REAL MONEY" in r["message"] and wait_restart(w) and db.get_setting("mode_switch") == "live"
    assert json.loads(_http(app, "GET", "/api/state")[2])["system"]["switching"] == "live"


@pytest.mark.parametrize("value, says", [
    ("0x" + "ab" * 20, "Ethereum"), ("apple banana cherry dog eagle frog grape horse igloo jelly kite lemon", "recovery phrase"),
    ("<paste the key>", "placeholder"), ("abc!def", "not a Solana private key"), ("abc", "wrong length"),
])
def test_a_wrong_wallet_key_is_explained_without_showing_it(value, says):
    w, e, db = boot(secrets=ready_secrets(wallet_private_key=value))
    said = e.on_command("/live")
    assert says in said and value not in said and e.mode == "paper"


def test_a_key_pasted_with_quotes_or_spaces_still_works():
    w, e, db = boot(secrets=ready_secrets(wallet_private_key=f'  "{KEY}"  '))
    assert e.live_ready()["ok"] and e.live_ready()["wallet"] == boot()[1].live_ready()["wallet"]
