"""Trading styles: how picky the bot is about what it buys.

A style is a named set of changes laid over config.yaml when the bot starts. It is chosen from the
dashboard or Telegram and remembered in the database, so nobody has to edit a file.

What a style NEVER changes: the scam checks (mint/freeze authority, locked liquidity, holder
concentration, honeypot test), the loss limit on every trade, the daily and weekly loss limits,
and how much is risked per trade. "Aggressive" means buying earlier and on weaker evidence;
it does not mean buying coins that fail a scam check.
"""
from __future__ import annotations

from typing import Any

DEFAULT_STYLE = "aggressive"

STYLES: dict[str, dict[str, Any]] = {
    "careful": {
        "label": "Careful", "icon": "🛡",
        "blurb": "Buys only when almost everything lines up. Very few trades: often none for days.",
        "set": {},                                   # exactly what config.yaml says
    },
    "balanced": {
        "label": "Balanced", "icon": "⚖️",
        "blurb": "Buys good-looking coins without waiting for a perfect score. A few trades on a normal day.",
        "set": {
            "strategy.entry_score": 68, "strategy.min_confirmations": 4, "strategy.min_reward_risk": 1.3,
            "strategy.max_h1_pump_pct": 180, "strategy.max_m5_pump_pct": 45, "strategy.cooldown_min": 60,
            "scoring.thresholds.strong": 68, "scoring.thresholds.potential": 55, "scoring.thresholds.weak": 40,
            "filters.min_liquidity_usd": 15000, "filters.min_volume_h1_usd": 6000, "filters.min_txns_h1": 60,
        },
    },
    "aggressive": {
        "label": "Aggressive", "icon": "🔥",
        "blurb": "Buys early, on fewer good signs, including coins too new to have a price chart. Many more trades, and more of them will lose.",
        "set": {
            "strategy.entry_score": 55, "strategy.min_confirmations": 3, "strategy.min_reward_risk": 1.0,
            "strategy.max_h1_pump_pct": 300, "strategy.max_m5_pump_pct": 60, "strategy.cooldown_min": 30,
            "strategy.require_price_history": False,
            "scoring.thresholds.strong": 55, "scoring.thresholds.potential": 45, "scoring.thresholds.weak": 35,
            "scoring.min_coverage": 50,
            "filters.min_liquidity_usd": 8000, "filters.min_volume_h1_usd": 3000, "filters.min_txns_h1": 40,
            "filters.min_age_min": 10,
            "risk.max_positions": 6,
        },
    },
}
# Nothing under these may ever be touched by a style (checked by a test).
PROTECTED = ("security.", "exits.", "risk.risk_per_trade_pct", "risk.max_position_pct", "risk.max_exposure_pct",
             "risk.max_daily_loss_pct", "risk.max_weekly_drawdown_pct", "risk.max_consecutive_losses", "risk.loss_pause_hours",
             "risk.max_slippage_bps", "risk.max_price_impact_pct", "risk.max_pool_share_pct", "execution.", "mode", "capital.")


def valid(name: Any) -> bool:
    return isinstance(name, str) and name in STYLES


def apply(cfg: Any, name: str) -> str:
    """Lay the style over the loaded settings (in place). Returns the style actually used."""
    name = name if valid(name) else DEFAULT_STYLE
    for path, value in STYLES[name]["set"].items():
        node, parts = cfg, path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return name


def describe(name: str) -> dict[str, str]:
    s = STYLES[name]
    return {"name": name, "label": s["label"], "icon": s["icon"], "blurb": s["blurb"]}
