"""Loads config.yaml + .env and validates it. Secrets only ever come from the environment."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
LIVE_CONFIRM_PHRASE = "I_UNDERSTAND_I_CAN_LOSE_EVERYTHING"


class ConfigError(Exception):
    pass


class Cfg(dict):
    """dict with attribute access: cfg.risk.max_positions"""

    def __getattr__(self, k: str) -> Any:
        try:
            v = self[k]
        except KeyError as e:
            raise AttributeError(k) from e
        return v

    @staticmethod
    def wrap(o: Any) -> Any:
        if isinstance(o, dict):
            return Cfg({k: Cfg.wrap(v) for k, v in o.items()})
        if isinstance(o, list):
            return [Cfg.wrap(v) for v in o]
        return o


class Secrets:
    """Read from environment only. __repr__ never prints values."""

    def __init__(self) -> None:
        g = os.environ.get
        self.jupiter_api_key = g("JUPITER_API_KEY", "").strip()
        self.helius_api_key = g("HELIUS_API_KEY", "").strip()
        self.x_bearer_token = g("X_BEARER_TOKEN", "").strip()
        self.solana_rpc_url = g("SOLANA_RPC_URL", "").strip()
        self.telegram_bot_token = g("TELEGRAM_BOT_TOKEN", "").strip()
        self.telegram_chat_id = g("TELEGRAM_CHAT_ID", "").strip()
        self.dashboard_password = g("DASHBOARD_PASSWORD", "").strip()
        self.wallet_private_key = g("WALLET_PRIVATE_KEY", "").strip()
        self.live_confirm = g("LIVE_TRADING_CONFIRM", "").strip()

    def __repr__(self) -> str:  # never leak
        on = [k for k, v in self.__dict__.items() if v]
        return f"<Secrets set={on}>"


def validate(cfg: Cfg) -> None:
    if cfg.mode not in ("paper", "live"):
        raise ConfigError("mode must be 'paper' or 'live'")
    total = sum(cfg.scoring.weights.values())
    if abs(total - 100) > 1e-6:
        raise ConfigError(f"scoring.weights must add up to 100 (currently {total})")
    r = cfg.risk
    for k in ("risk_per_trade_pct", "max_position_pct", "max_exposure_pct", "max_daily_loss_pct",
              "max_weekly_drawdown_pct"):
        if not 0 < float(r[k]) <= 100:
            raise ConfigError(f"risk.{k} must be between 0 and 100")
    if r.max_positions < 1:
        raise ConfigError("risk.max_positions must be at least 1")
    if cfg.exits.min_stop_pct >= cfg.exits.max_stop_pct:
        raise ConfigError("exits.min_stop_pct must be below exits.max_stop_pct")
    frac = sum(t.fraction for t in cfg.exits.take_profit)
    if frac > 1.0 + 1e-9:
        raise ConfigError("exits.take_profit fractions must not exceed 1.0 in total")
    if cfg.capital.starting_sol <= 0:
        raise ConfigError("capital.starting_sol must be positive")


def load(path: str | os.PathLike | None = None, env_file: str | os.PathLike | None = None) -> tuple[Cfg, Secrets]:
    load_dotenv(env_file or ROOT / ".env")
    p = Path(path or ROOT / "config.yaml")
    with open(p, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    cfg = Cfg.wrap(raw)
    validate(cfg)
    db = Path(cfg.database)
    if not db.is_absolute():
        cfg["database"] = str(ROOT / db)
    return cfg, Secrets()


def live_allowed(cfg: Cfg, secrets: Secrets, requested: str | None = None) -> tuple[bool, list[str]]:
    """Live trading needs every one of these. Returns (ok, missing reasons).
    `requested` is the mode asked for (the switch on the dashboard / in Telegram, else config.yaml)."""
    missing = []
    if (requested or cfg.mode) != "live":
        missing.append("real-money mode has not been switched on")
    if secrets.live_confirm != LIVE_CONFIRM_PHRASE:
        missing.append(f"LIVE_TRADING_CONFIRM in .env is not '{LIVE_CONFIRM_PHRASE}'")
    if not secrets.wallet_private_key:
        missing.append("WALLET_PRIVATE_KEY is not set in .env")
    if not secrets.dashboard_password:
        missing.append("DASHBOARD_PASSWORD is not set (required for live)")
    return (not missing), missing
