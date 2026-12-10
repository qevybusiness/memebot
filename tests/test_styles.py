"""Trading styles (careful / balanced / aggressive). Run with:  python -m pytest"""
from __future__ import annotations

import copy
import json
import time

import pytest

from memebot import styles
from memebot.db import Database
from memebot.web import create_app

from .fakes import World, make_cfg, make_engine
from .test_system import _http


def boot(style=None, db=None):
    w = World(); w.add(1)
    db = db or Database(":memory:")
    if style:
        db.set_setting("style", style)
    return w, make_engine(w, db=db), db


def wait_restart(w):
    for _ in range(200):
        if "RESTART" in w.calls:
            return True
        time.sleep(0.01)
    return False


def flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        out.update(flat(v, f"{prefix}{k}.") if isinstance(v, dict) else {f"{prefix}{k}": v})
    return out


def test_no_style_ever_touches_scam_checks_or_loss_limits():
    base = flat(make_cfg())
    for name, s in styles.STYLES.items():
        for path in s["set"]:
            assert not any(path == p or path.startswith(p) for p in styles.PROTECTED), (name, path)
        cfg = make_cfg()
        styles.apply(cfg, name)
        after = flat(cfg)
        changed = {k for k in after if after[k] != base.get(k)}
        assert changed == {p for p, v in s["set"].items() if base.get(p) != v}, name      # changes exactly what it says, nothing else
        for k in base:
            if k.startswith(("security.", "exits.", "execution.")) or k in ("risk.risk_per_trade_pct", "risk.max_daily_loss_pct",
                                                                            "risk.max_weekly_drawdown_pct", "risk.max_position_pct"):
                assert after[k] == base[k], (name, k)


def test_styles_get_steadily_less_picky_and_careful_is_config_yaml_untouched():
    cfgs = {n: styles.apply(c := make_cfg(), n) and c for n in ("careful", "balanced", "aggressive")}
    assert flat(cfgs["careful"]) == flat(make_cfg())
    for key in ("strategy.entry_score", "strategy.min_confirmations", "strategy.min_reward_risk", "filters.min_liquidity_usd", "filters.min_volume_h1_usd"):
        c, b, a = (flat(cfgs[n])[key] for n in ("careful", "balanced", "aggressive"))
        assert c > b > a > 0, key
    for n, c in cfgs.items():       # the buy bar and the "strong" label always move together, or nothing could ever be bought
        assert c.strategy.entry_score == c.scoring.thresholds.strong > c.scoring.thresholds.potential > c.scoring.thresholds.weak
    assert styles.apply(make_cfg(), "nonsense") == styles.DEFAULT_STYLE and styles.apply(make_cfg(), None) == styles.DEFAULT_STYLE


def test_a_coin_careful_refuses_is_bought_by_aggressive_but_a_scam_never_is():
    """Same coin, same market: only the style differs."""
    def run(style, no_chart=False, **token):
        w = World(); w.add(1, **token)
        db = Database(":memory:"); db.set_setting("style", style)
        e = make_engine(w, db=db)
        if no_chart:
            e.candles = lambda pool, age_min=None, mint=None: {}
        e.scan_cycle()
        r = e.db.one("SELECT decision, total_score, decision_json FROM evaluations ORDER BY ts DESC LIMIT 1")
        return r, len(e.portfolio.open_positions())
    # a decent coin whose price chart cannot be had yet
    r, held = run("careful", no_chart=True)
    assert r["decision"] != "ENTER" and held == 0 and "price history" in r["decision_json"]
    r, held = run("aggressive", no_chart=True)
    assert r["decision"] == "ENTER" and held == 1, r["decision_json"]
    # a middling coin: flat price, sellers level with buyers
    mid = dict(chg={"m5": 0.5, "h1": 2.0, "h6": 5.0, "h24": 8.0}, txns={"m5": (40, 38), "h1": (450, 380), "h6": (1500, 1400), "h24": (2500, 2400)}, liquidity=45_000.0)
    seen = {st: run(st, **mid) for st in styles.STYLES}
    print({st: (r["decision"], round(r["total_score"], 1)) for st, (r, _) in seen.items()})
    assert seen["careful"][1] == 0 and seen["aggressive"][1] >= seen["balanced"][1] >= seen["careful"][1]
    # a coin that fails a scam check is refused by every style
    for style in styles.STYLES:
        r, held = run(style, mint_authority="SomeoneCanPrintMore11111111111111111111111")
        assert r["decision"] == "REJECT" and held == 0, style


def test_changing_style_from_telegram_restarts_with_the_new_rules_and_is_remembered():
    w, e, db = boot("careful")
    assert e.style == "careful" and e.cfg.strategy.entry_score == 80
    menu = e.on_command("/style")
    assert "Careful" in menu["text"] and "← now" in menu["text"] and [d for _, d in menu["buttons"]] == ["style:careful", "style:balanced", "style:aggressive"]
    assert "Already on" in e.on_callback("style:careful") and "RESTART" not in w.calls
    said = e.on_callback("style:aggressive")
    assert "Aggressive" in said and "loss limits stay" in said and wait_restart(w) and db.get_setting("style") == "aggressive"
    assert "Already restarting" in e.on_callback("style:balanced") and db.get_setting("style") == "aggressive"
    w2, e2, _ = boot(db=db)
    assert e2.style == "aggressive" and e2.cfg.strategy.entry_score == 55 and e2.cfg.security.top10_reject_pct == 50
    assert e2.set_style("yolo", "test")[0] is False and db.get_setting("style") == "aggressive"


def test_a_fresh_install_starts_on_the_default_style():
    w = World(); w.add(1)
    from memebot.orchestrator import Engine
    from .fakes import blank_secrets
    e = Engine(make_cfg(), blank_secrets(), Database(":memory:"), {"restart": lambda: None, "notifier": make_engine(w).notifier})
    assert e.style == styles.DEFAULT_STYLE == "aggressive"


def test_dashboard_style_buttons():
    w, e, db = boot("careful")
    app = create_app(e)
    st = json.loads(_http(app, "GET", "/api/state")[2])["system"]["style"]
    assert st["name"] == "careful" and [a["name"] for a in st["all"]] == ["careful", "balanced", "aggressive"] and st["changing"] is None
    post = lambda body: json.loads(_http(app, "POST", "/api/act/set_style", {"x-memebot": "1"}, json.dumps(body).encode())[2])     # noqa: E731
    assert post({"style": "yolo"})["ok"] is False
    r = post({"style": "balanced"})
    assert r["ok"] and "Balanced" in r["message"] and "<b>" not in r["message"] and wait_restart(w)
    assert json.loads(_http(app, "GET", "/api/state")[2])["system"]["style"]["changing"] == "balanced"
