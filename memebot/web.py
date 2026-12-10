"""Dashboard backend (Starlette). Read-only views plus a few guarded controls.

Security: password login when DASHBOARD_PASSWORD is set (required for anything but localhost),
session cookie is HttpOnly + SameSite=Strict, every control is a POST that needs a custom header
(blocks cross-site form posts), and nothing here ever returns a secret.
"""
from __future__ import annotations

import hmac
import json
import secrets as pysecrets
import time
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .engines.backtest import run_backtest
from .engines.signer import b58decode
from .engines.smart_money import POLL_INTERVAL_S, WalletTrade, wallet_positions
from .notify import plain
from .orchestrator import Engine

STATIC = Path(__file__).parent / "static"
LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Memebot login</title><body style="background:#0a0a0d radial-gradient(700px 420px at 50% 0%,rgba(197,242,75,.08),transparent 60%);color:#f3f3f6;
font-family:Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:grid;place-items:center;height:100vh;margin:0">
<form method=post action=/login style="background:#121217;padding:30px;border:1px solid #22222c;border-radius:20px;width:300px;max-width:88vw">
<div style="display:flex;align-items:center;gap:12px;margin-bottom:20px"><div style="width:40px;height:40px;border-radius:12px;background:#c5f24b;display:grid;place-items:center">
<svg viewBox="0 0 24 24" width="20" height="20" fill="#0d1002"><path d="M13.5 2 5 13.5h5.5L9.5 22 18 10.5h-5.5z"/></svg></div>
<div><b style="font-size:18px;display:block;line-height:1.2">Memebot</b><span style="color:#9b9baa;font-size:13px">Sign in to your dashboard</span></div></div>
<input type=password name=password placeholder=Password autofocus
style="width:100%;box-sizing:border-box;padding:12px;background:#0a0a0d;color:#f3f3f6;border:1px solid #2c2c38;border-radius:11px;font:inherit">
<button style="margin-top:12px;width:100%;padding:12px;background:#c5f24b;color:#0d1002;border:0;border-radius:11px;font:inherit;font-weight:700;cursor:pointer">Sign in</button>
__MSG__</form>"""


def create_app(engine: Engine) -> Starlette:
    db, cfg = engine.db, engine.cfg
    password = engine.secrets.dashboard_password
    sessions: dict[str, float] = {}
    fails: dict[str, list[float]] = {}

    def authed(req: Request) -> bool:
        if not password:
            return True
        tok = req.cookies.get("mb_session", "")
        exp = sessions.get(tok)
        return bool(exp and exp > time.time())

    def guard(fn):
        async def wrapped(req: Request) -> Response:
            if not authed(req):
                return JSONResponse({"error": "login required"}, status_code=401)
            if req.method == "POST" and req.headers.get("x-memebot") != "1":
                return JSONResponse({"error": "bad request"}, status_code=400)
            return await fn(req)
        return wrapped

    async def index(req: Request) -> Response:
        if not authed(req):
            return RedirectResponse("/login", status_code=302)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    async def login(req: Request) -> Response:
        if req.method == "GET":
            return Response(LOGIN_PAGE.replace("__MSG__", ""), media_type="text/html")
        ip = req.client.host if req.client else "?"
        recent = [t for t in fails.get(ip, []) if time.time() - t < 600]
        if len(recent) >= 8:
            return Response(LOGIN_PAGE.replace("__MSG__", "<p style='color:#eb6263'>Too many attempts. Wait 10 minutes.</p>"),
                            media_type="text/html", status_code=429)
        form = await req.body()
        from urllib.parse import parse_qs
        given = (parse_qs(form.decode("utf-8", "ignore")).get("password") or [""])[0]
        if password and hmac.compare_digest(given.encode(), password.encode()):
            tok = pysecrets.token_urlsafe(32)
            sessions[tok] = time.time() + 12 * 3600
            r = RedirectResponse("/", status_code=302)
            r.set_cookie("mb_session", tok, httponly=True, samesite="strict", max_age=12 * 3600)
            return r
        fails[ip] = recent + [time.time()]
        return Response(LOGIN_PAGE.replace("__MSG__", "<p style='color:#eb6263'>Wrong password.</p>"), media_type="text/html", status_code=401)

    def overview() -> dict[str, Any]:
        pf, rs, st = engine.portfolio, engine.risk.status(), engine.portfolio.stats()
        week = db.one("SELECT equity_sol FROM equity WHERE ts>=? ORDER BY ts LIMIT 1", (time.time() - 7 * 86400,))
        week_pct = (rs["equity"] / week["equity_sol"] - 1) * 100 if week and week["equity_sol"] else None
        mode, day0 = engine.mode, time.time() - 86400
        closed = db.query("SELECT realised_pnl_sol p, cost_sol c FROM positions WHERE status='closed' AND mode=?", (mode,))
        pcts = [c["p"] / c["c"] * 100 for c in closed if c["c"]]
        extra = {
            "total_pnl_sol": rs["equity"] - pf.starting,
            "total_pnl_pct": (rs["equity"] / pf.starting - 1) * 100 if pf.starting else None,
            "wins": sum(1 for c in closed if c["p"] > 0), "losses": sum(1 for c in closed if c["p"] <= 0),
            "avg_pnl_pct": sum(pcts) / len(pcts) if pcts else None,
            "best_pnl_pct": max(pcts) if pcts else None, "worst_pnl_pct": min(pcts) if pcts else None,
            "trades_today": db.one("SELECT COUNT(*) n FROM trades WHERE mode=? AND ts>?", (mode, day0))["n"],
            "closed_today": db.one("SELECT COUNT(*) n FROM positions WHERE status='closed' AND mode=? AND closed_at>?", (mode, day0))["n"],
            "pnl_today_sol": db.one("SELECT COALESCE(SUM(pnl_sol),0) s FROM trades WHERE mode=? AND side='sell' AND ts>?", (mode, day0))["s"],
            "volume_sol": db.one("SELECT COALESCE(SUM(sol_amount),0) s FROM trades WHERE mode=?", (mode,))["s"],
        }
        # Profit or loss over three periods = how much the total value changed (so it includes coins
        # still held), plus how much of that is already banked from sells in the same period.
        now, eq = time.time(), rs["equity"]

        def period(base: float, since: float) -> dict[str, Any]:
            return {"sol": eq - base, "pct": (eq / base - 1) * 100 if base else None, "since": since,
                    "banked_sol": db.one("SELECT COALESCE(SUM(pnl_sol),0) s FROM trades WHERE mode=? AND side='sell' AND ts>=?", (mode, since))["s"],
                    "finished": db.one("SELECT COUNT(*) n FROM positions WHERE status='closed' AND mode=? AND closed_at>=?", (mode, since))["n"]}

        day_base = eq / (1 + rs["day_pct"] / 100) if rs["day_pct"] > -100 else pf.starting
        extra["pnl"] = {"today": period(day_base, now - now % 86400),
                        "session": period(engine.session_start_equity, engine.started_at),
                        "all": period(pf.starting, 0)}
        return {**extra,
                "equity_sol": rs["equity"], "cash_sol": pf.cash, "invested_sol": rs["exposure_sol"], "starting_sol": pf.starting,
                "sol_usd": engine.sol_usd, "realised_pnl_sol": st["realised_pnl_sol"], "unrealised_pnl_sol": st["unrealised_pnl_sol"],
                "day_pct": rs["day_pct"], "week_pct": week_pct, "win_rate": st["win_rate"], "total_trades": st["total_trades"],
                "closed_positions": st["closed_positions"], "active_positions": rs["open_positions"],
                "can_open": rs["can_open"], "risk_reasons": rs["reasons"], "consecutive_losses": rs["consecutive_losses"]}

    def scanner() -> list[dict[str, Any]]:
        rows = db.query("SELECT e.* FROM evaluations e JOIN (SELECT mint, MAX(id) id FROM evaluations WHERE ts>? GROUP BY mint) m "
                        "ON m.id=e.id ORDER BY e.ts DESC LIMIT 60", (time.time() - 6 * 3600,))
        out = []
        for r in rows:
            snap = json.loads(r["snapshot_json"] or "{}")
            sec = json.loads(r["security_json"] or "{}")
            br = json.loads(r["breakdown_json"] or "{}")
            plan = json.loads(r["decision_json"] or "{}")
            cats = {c["name"]: c for c in br.get("categories", [])}
            tx = (snap.get("txns") or {}).get("h1") or {}
            sm = cats.get("smart_money", {})
            img = str(snap.get("image_url") or "")
            out.append({"image": img if img.startswith("https://") else "",
                        "eval_id": r["id"], "mint": r["mint"], "symbol": r["symbol"], "name": snap.get("name"), "ts": r["ts"],
                        "market_cap": r["market_cap"], "liquidity_usd": r["liquidity_usd"], "volume_h1": (snap.get("volume") or {}).get("h1"),
                        "chg_h1": (snap.get("price_change") or {}).get("h1"), "buys_h1": tx.get("buys"), "sells_h1": tx.get("sells"),
                        "age_min": r["age_min"], "score": r["total_score"], "classification": r["classification"],
                        "decision": r["decision"], "outcome": plan.get("outcome"), "outcome_text": plan.get("outcome_text"),
                        "coverage": r["coverage"], "security": sec.get("verdict"),
                        "security_points": cats.get("security", {}).get("points"),
                        "smart_money": None if sm.get("status") == "unavailable" else sm.get("points"), "via": r["discovered_via"]})
        return out

    icon_cache: dict[str, tuple[float, str]] = {}

    def icon(mint: str) -> str:
        """The coin's profile picture address, as last reported by the price feed ('' if it has none)."""
        hit = icon_cache.get(mint)
        if hit and (hit[1] or time.time() - hit[0] < 300):
            return hit[1]
        r = db.one("SELECT snapshot_json FROM evaluations WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,))
        try:
            url = str(json.loads(r["snapshot_json"] or "{}").get("image_url") or "") if r else ""
        except (ValueError, TypeError):
            url = ""
        if len(icon_cache) > 5000:
            icon_cache.clear()
        icon_cache[mint] = (time.time(), url if url.startswith("https://") else "")
        return icon_cache[mint][1]

    def spark(mint: str, t0: float, t1: float | None, head: list, tail: list, n: int = 40) -> list[float]:
        """Recorded prices (in SOL) for one coin between two times, thinned to about n points."""
        rows = db.query("SELECT price_sol p FROM snapshots WHERE mint=? AND ts>=? AND ts<=? AND price_sol>0 ORDER BY ts",
                        (mint, t0, t1 or time.time()))
        pts = [r["p"] for r in rows]
        pts = pts[::max(1, len(pts) // n)]
        return [v for v in head + pts + tail if v]

    def finished() -> list[dict[str, Any]]:
        """Every coin the bot has completely sold, newest first, with the final result of each."""
        rows = db.query("SELECT * FROM positions WHERE status='closed' AND mode=? ORDER BY closed_at DESC LIMIT 100", (engine.mode,))
        out = []
        for i, p in enumerate(rows):
            cost = p["cost_sol"] or 0
            out.append({"image": icon(p["mint"]),
                        "id": p["id"], "symbol": p["symbol"], "mint": p["mint"], "opened_at": p["opened_at"], "closed_at": p["closed_at"],
                        "cost_sol": cost, "proceeds_sol": p["proceeds_sol"], "fees_sol": p["fees_sol"],
                        "pnl_sol": p["realised_pnl_sol"], "pnl_pct": p["realised_pnl_sol"] / cost * 100 if cost else 0,
                        "entry_price": p["entry_price_sol"], "exit_price": p["last_price_sol"],
                        "entry_reason": p["entry_reason"], "exit_reason": p["exit_reason"], "eval_id": p["evaluation_id"],
                        "spark": spark(p["mint"], p["opened_at"], p["closed_at"], [p["entry_price_sol"]], [p["last_price_sol"]], 30)
                        if i < 12 else []})
        return out

    def rules() -> dict[str, Any]:
        """The settings that decide what the bot does, for display only (they are changed in config.yaml)."""
        st, ex, rk = cfg.strategy, cfg.exits, cfg.risk
        return {"entry_score": st.entry_score, "min_confirmations": st.min_confirmations, "manual_approval": bool(st.manual_approval),
                "min_stop_pct": ex.min_stop_pct, "max_stop_pct": ex.max_stop_pct,
                "take_profit": [{"r": t["r"], "fraction": t["fraction"]} for t in ex.take_profit],
                "max_hold_min": ex.max_hold_min, "risk_per_trade_pct": rk.risk_per_trade_pct, "max_position_pct": rk.max_position_pct,
                "max_positions": rk.max_positions, "max_exposure_pct": rk.max_exposure_pct, "max_daily_loss_pct": rk.max_daily_loss_pct,
                "max_weekly_drawdown_pct": rk.max_weekly_drawdown_pct, "max_slippage_pct": rk.max_slippage_bps / 100}

    def positions() -> list[dict[str, Any]]:
        out = []
        for p in engine.portfolio.open_positions():
            tokens = p["tokens_remaining_raw"] / 10 ** p["decimals"]
            cost_left = p["cost_sol"] * p["tokens_remaining_raw"] / p["tokens_raw"]
            value = tokens * (p["last_price_sol"] or 0)
            out.append({"image": icon(p["mint"]),
                        "spark": spark(p["mint"], p["opened_at"], None, [p["entry_price_sol"]], [p["last_price_sol"]]),
                        "id": p["id"],"symbol": p["symbol"], "mint": p["mint"], "status": p["status"], "entry_price": p["entry_price_sol"],
                        "price": p["last_price_sol"], "size_sol": cost_left, "value_sol": value, "pnl_sol": value - cost_left,
                        "pnl_pct": (value / cost_left - 1) * 100 if cost_left else 0, "stop_price": p["stop_price"],
                        "stop_pct": (p["stop_price"] / p["entry_price_sol"] - 1) * 100, "trail": bool(p["trail_active"]),
                        "tp": [{"gain_pct": t["gain_pct"], "fraction": t["fraction"], "done": t.get("done")} for t in p["tp"]],
                        "opened_at": p["opened_at"], "eval_id": p["evaluation_id"], "realised_sol": p["realised_pnl_sol"],
                        "mc_buy": engine.mc_at(p["mint"], p["entry_price_sol"]), "mc_now": engine.mc_at(p["mint"], p["last_price_sol"])})
        return out

    async def state(req: Request) -> Response:
        trades = db.query("SELECT t.*, p.opened_at, p.strategy, p.entry_reason FROM trades t LEFT JOIN positions p ON p.id=t.position_id "
                          "WHERE t.mode=? ORDER BY t.id DESC LIMIT 80", (engine.mode,))
        for t in trades:
            t.pop("idempotency_key", None)
            t["image"] = icon(t["mint"])
            t["held_s"] = (t["ts"] - t["opened_at"]) if t["side"] == "sell" and t["opened_at"] else None
            cost_share = (t["sol_amount"] or 0) - (t["fee_sol"] or 0) - (t["pnl_sol"] or 0)
            t["pnl_pct"] = t["pnl_sol"] / cost_share * 100 if t["side"] == "sell" and t["pnl_sol"] is not None and cost_share > 0 else None
        now = time.time()
        eq = db.query("SELECT ts, equity_sol FROM equity WHERE ts>? ORDER BY ts", (now - 30 * 86400,))
        # keep the last day detailed so the 1-hour and 24-hour views still have enough points
        old, recent = [e for e in eq if e["ts"] <= now - 86400], [e for e in eq if e["ts"] > now - 86400]
        eq = old[::max(1, len(old) // 300)] + recent[::max(1, len(recent) // 500)]
        step = 1
        approvals = db.query("SELECT id, symbol, mint, created, expires, payload_json FROM approvals WHERE status='pending' AND expires>?", (time.time(),))
        for a in approvals:
            pl = json.loads(a.pop("payload_json"))
            a.update(image=icon(a["mint"]), size_sol=pl["size_sol"], score=pl.get("score"), stop_pct=pl["stop_pct"], confirmations=pl.get("confirmations", []))
        return JSONResponse({"now": time.time(), "overview": overview(), "scanner": scanner(), "positions": positions(),
                             "trades": trades, "equity": [[e["ts"], e["equity_sol"]] for e in eq[::step]], "approvals": approvals,
                             "alerts": db.query("SELECT ts, level, kind, message FROM alerts ORDER BY id DESC LIMIT 60"),
                             "finished": finished(), "rules": rules(),
                             "system": engine.system_status(),"manual_approval": bool(cfg.strategy.manual_approval),
                             "strategy": cfg.strategy.name})

    async def analysis(req: Request) -> Response:
        r = db.one("SELECT * FROM evaluations WHERE id=?", (int(req.path_params["eval_id"]),))
        if not r:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({"image": icon(r["mint"]), "eval_id": r["id"], "mint": r["mint"], "symbol": r["symbol"], "ts": r["ts"], "score": r["total_score"],
                             "classification": r["classification"], "decision": r["decision"], "coverage": r["coverage"],
                             "ml_prob": r["ml_prob"], "via": r["discovered_via"], "price_usd": r["price_usd"],
                             "breakdown": json.loads(r["breakdown_json"] or "{}"), "security": json.loads(r["security_json"] or "{}"),
                             "ta": json.loads(r["ta_json"] or "{}"), "plan": json.loads(r["decision_json"] or "{}"),
                             "exits": {k: cfg.exits[k] for k in ("max_hold_min", "liquidity_drop_exit_pct", "momentum_m5_drop_pct")}})

    def _wallet_row(r: Any, n: dict[str, Any]) -> dict[str, Any]:
        try:
            stats = json.loads(r["stats_json"] or "{}")
        except (ValueError, TypeError):
            stats = {}
        c = n.get(r["address"]) or {}
        return {"address": r["address"], "status": r["status"], "score": r["score"] or 0.0, "source": r["source"] or "",
                "checked_at": r["updated_at"] or None, "trades": c.get("n", 0), "last_trade": c.get("last"),
                "closed": stats.get("closed", 0), "win_rate": stats.get("win_rate"), "pnl_sol": stats.get("realised_pnl_sol"),
                "roi": stats.get("roi"), "profit_factor": stats.get("profit_factor"), "avg_hold_min": stats.get("avg_hold_min")}

    async def wallets(req: Request) -> Response:
        """Every trader the bot is watching, best first."""
        counts = {r["wallet"]: {"n": r["n"], "last": r["last"]} for r in db.query("SELECT wallet, COUNT(*) n, MAX(ts) last FROM wallet_trades GROUP BY wallet")}
        rows = db.query("SELECT * FROM wallets ORDER BY (source='you') DESC, score DESC, updated_at DESC LIMIT 300")
        total = db.one("SELECT COUNT(*) n, SUM(status='tracked') t, SUM(updated_at>0) c FROM wallets")
        sm = cfg.smart_money
        return JSONResponse({"on": engine.smart.available, "wallets": [_wallet_row(r, counts) for r in rows],
                             "total": total["n"] or 0, "proven": total["t"] or 0, "checked": total["c"] or 0,
                             "rules": {"good_score": sm.good_wallet_score, "min_closed": sm.min_closed_trades,
                                       "every_s": float(sm.get("poll_interval_s", POLL_INTERVAL_S)), "per_look": int(sm.wallets_per_cycle)}})

    async def wallet(req: Request) -> Response:
        """One trader: every coin they traded with its result, and their latest buys and sells."""
        address = req.path_params["address"]
        r = db.one("SELECT * FROM wallets WHERE address=?", (address,))
        if not r:
            return JSONResponse({"error": "not found"}, status_code=404)
        rows = db.query("SELECT * FROM wallet_trades WHERE wallet=? ORDER BY ts", (address,))
        trades = [WalletTrade(t["sig"], t["wallet"], t["mint"], t["ts"], t["side"], t["sol"], t["tokens"]) for t in rows]
        positions = wallet_positions(trades)[:150]
        mints = list({p["mint"] for p in positions} | {t.mint for t in trades[-60:]})
        names: dict[str, str] = {}
        for i in range(0, len(mints), 400):
            chunk = mints[i:i + 400]
            for t in db.query(f"SELECT mint, symbol FROM tokens WHERE mint IN ({','.join('?' * len(chunk))})", tuple(chunk)):
                names[t["mint"]] = t["symbol"] or ""
        sol_usd = engine.sol_usd
        for p in positions:
            p["symbol"], p["image"] = names.get(p["mint"], ""), icon(p["mint"])
            p["value_sol"] = p["unrealised_sol"] = None
            if p["status"] in ("holding", "part sold") and sol_usd:
                last = db.one("SELECT price_usd, ts FROM snapshots WHERE mint=? ORDER BY ts DESC LIMIT 1", (p["mint"],))
                if last and last["price_usd"] and time.time() - last["ts"] < 1800:      # only a recent price is worth showing
                    p["value_sol"] = p["tokens_left"] * last["price_usd"] / sol_usd
                    p["unrealised_sol"] = p["value_sol"] - p["cost_left"]
        counts = {address: {"n": len(trades), "last": trades[-1].ts if trades else None}}
        recent = [{"ts": t.ts, "side": t.side, "sol": t.sol, "mint": t.mint, "symbol": names.get(t.mint, ""), "sig": t.sig} for t in reversed(trades[-60:])]
        return JSONResponse({"wallet": _wallet_row(r, counts), "positions": positions, "recent": recent,
                             "open": sum(1 for p in positions if p["status"] in ("holding", "part sold")),
                             "unrealised_sol": sum(p["unrealised_sol"] or 0 for p in positions),
                             "priced": sum(1 for p in positions if p["unrealised_sol"] is not None)})

    async def act(req: Request) -> Response:
        action = req.path_params["action"]
        body = {}
        try:
            body = await req.json()
        except Exception:
            pass
        if action == "kill":
            engine.risk.kill("Stopped from dashboard")
            return JSONResponse({"ok": True})
        if action == "kill_and_close":
            engine.risk.kill("Stopped from dashboard (close all)")
            return JSONResponse({"ok": True, "closed": engine.close_all("Emergency stop: close all")})
        if action == "resume":
            engine.risk.resume()
            db.alert("info", "system", "Trading resumed from dashboard")
            return JSONResponse({"ok": True})
        if action in ("approve", "reject"):
            return JSONResponse({"ok": True, "message": engine.decide_approval(int(body.get("id", 0)), action == "approve")})
        if action == "close_position":
            pos = next((p for p in engine.portfolio.open_positions() if p["id"] == int(body.get("id", 0))), None)
            if not pos:
                return JSONResponse({"ok": False, "message": "Position not found"})
            from .models import ExitAction
            ok = engine.sell(pos, ExitAction(1.0, "Closed manually from dashboard", "manual"), pos["last_price_sol"] or 0.0)
            return JSONResponse({"ok": ok, "message": "Closed" if ok else "Sell did not fill; it will not retry automatically"})
        if action == "follow_wallet":
            address = str(body.get("address") or "").strip()
            try:
                ok_addr = 32 <= len(address) <= 44 and len(b58decode(address)) == 32
            except ValueError:
                ok_addr = False
            if not ok_addr:
                return JSONResponse({"ok": False, "message": "That is not a Solana wallet address. It should be 32 to 44 letters and numbers."})
            if not engine.smart.available:
                return JSONResponse({"ok": False, "message": "Trader tracking needs a Helius key in .env."})
            if db.one("SELECT COUNT(*) n FROM wallets WHERE source='you'")["n"] >= 25:
                return JSONResponse({"ok": False, "message": "You are already following 25 wallets. Remove one first."})
            engine.smart.add_wallet(address, "you")
            db.execute("UPDATE wallets SET source='you', updated_at=0 WHERE address=?", (address,))
            return JSONResponse({"ok": True, "message": "Following. Its trades appear here within a few minutes."})
        if action == "unfollow_wallet":
            return JSONResponse({"ok": engine.smart.remove_wallet(str(body.get("address") or ""))})
        if action == "set_style":
            ok, message = engine.set_style(str(body.get("style") or ""), "the dashboard")
            return JSONResponse({"ok": ok, "message": plain(message)})
        if action == "set_mode":
            target = str(body.get("mode") or "")
            if target == "live" and body.get("confirm") != "ARM LIVE TRADING":
                return JSONResponse({"ok": False, "message": "Type ARM LIVE TRADING exactly to confirm."})
            ok, message = engine.switch_mode(target, "the dashboard")
            return JSONResponse({"ok": ok, "message": plain(message)})
        if action == "arm_live":
            if engine.mode != "live":
                return JSONResponse({"ok": False, "message": "The bot is not running in live mode."})
            if body.get("confirm") != "ARM LIVE TRADING":
                return JSONResponse({"ok": False, "message": "Type ARM LIVE TRADING exactly to confirm."})
            db.set_setting("live_armed", True)
            db.alert("critical", "mode", "LIVE trading armed from dashboard: the bot can now spend real money")
            return JSONResponse({"ok": True})
        if action == "disarm_live":
            db.set_setting("live_armed", False)
            return JSONResponse({"ok": True})
        if action == "ml_train":
            return JSONResponse(engine.ml.train())
        if action == "ml_activate":
            return JSONResponse(engine.ml.activate(int(body.get("id", 0))))
        if action == "ml_deactivate":
            engine.ml.deactivate()
            return JSONResponse({"ok": True})
        if action == "backtest":
            r = run_backtest(cfg, db)
            r.pop("trade_list", None)
            r["curve"] = r["curve"][-200:]
            return JSONResponse(r)
        return JSONResponse({"error": "unknown action"}, status_code=404)

    async def logout(req: Request) -> Response:
        sessions.pop(req.cookies.get("mb_session", ""), None)
        return RedirectResponse("/login", status_code=302)

    return Starlette(routes=[
        Route("/", index), Route("/login", login, methods=["GET", "POST"]), Route("/logout", logout),
        Route("/api/state", guard(state)), Route("/api/analysis/{eval_id:int}", guard(analysis)),
        Route("/api/wallets", guard(wallets)), Route("/api/wallet/{address}", guard(wallet)),
        Route("/api/act/{action}", guard(act), methods=["POST"]),
    ])
