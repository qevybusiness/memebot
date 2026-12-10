"""SQLite storage. One file, no server to install. Each thread gets its own connection."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens(
  mint TEXT PRIMARY KEY, symbol TEXT, name TEXT, pair_address TEXT, decimals INTEGER,
  first_seen REAL, discovered_via TEXT, tracked_until REAL DEFAULT 0, last_eval REAL DEFAULT 0,
  first_price_usd REAL);
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, ts REAL NOT NULL,
  price_usd REAL, price_sol REAL, liquidity_usd REAL, fdv REAL, market_cap REAL,
  vol_m5 REAL, vol_h1 REAL, vol_h6 REAL, vol_h24 REAL,
  buys_m5 INTEGER, sells_m5 INTEGER, buys_h1 INTEGER, sells_h1 INTEGER,
  chg_m5 REAL, chg_h1 REAL, chg_h6 REAL, chg_h24 REAL, source TEXT);
CREATE INDEX IF NOT EXISTS ix_snap_mint_ts ON snapshots(mint, ts);
CREATE TABLE IF NOT EXISTS evaluations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, symbol TEXT, ts REAL NOT NULL,
  total_score REAL, classification TEXT, coverage REAL, decision TEXT,
  price_usd REAL, price_sol REAL, liquidity_usd REAL, market_cap REAL, age_min REAL,
  breakdown_json TEXT, security_json TEXT, ta_json TEXT, decision_json TEXT,
  features_json TEXT, snapshot_json TEXT, ml_prob REAL, discovered_via TEXT, strategy TEXT);
CREATE INDEX IF NOT EXISTS ix_eval_ts ON evaluations(ts);
CREATE INDEX IF NOT EXISTS ix_eval_mint ON evaluations(mint, ts);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, symbol TEXT, status TEXT NOT NULL,
  mode TEXT, opened_at REAL, closed_at REAL, entry_price_sol REAL, decimals INTEGER,
  tokens_raw TEXT, tokens_remaining_raw TEXT, cost_sol REAL, proceeds_sol REAL DEFAULT 0,
  fees_sol REAL DEFAULT 0, stop_price REAL, initial_stop_pct REAL, trail_active INTEGER DEFAULT 0,
  peak_price REAL, tp_json TEXT, entry_liquidity_usd REAL, last_price_sol REAL, last_seen REAL,
  evaluation_id INTEGER, strategy TEXT, entry_reason TEXT, exit_reason TEXT, realised_pnl_sol REAL DEFAULT 0,
  atr_pct REAL, last_security_check REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_pos_status ON positions(status);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER, mint TEXT, symbol TEXT, ts REAL,
  side TEXT, sol_amount REAL, tokens_raw TEXT, price_sol REAL, fee_sol REAL, slippage_pct REAL,
  tx_sig TEXT, reason TEXT, mode TEXT, pnl_sol REAL, idempotency_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS equity(ts REAL PRIMARY KEY, equity_sol REAL, cash_sol REAL, sol_usd REAL);
CREATE TABLE IF NOT EXISTS wallets(
  address TEXT PRIMARY KEY, label TEXT, status TEXT, score REAL, stats_json TEXT,
  updated_at REAL DEFAULT 0, source TEXT, last_sig TEXT);
CREATE TABLE IF NOT EXISTS wallet_trades(
  sig TEXT, wallet TEXT, mint TEXT, ts REAL, side TEXT, sol REAL, tokens REAL,
  PRIMARY KEY(sig, wallet, mint));
CREATE INDEX IF NOT EXISTS ix_wt_mint ON wallet_trades(mint, ts);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT, symbol TEXT, created REAL, expires REAL,
  status TEXT, payload_json TEXT);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, kind TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS model_versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, status TEXT, n_train INTEGER, n_test INTEGER,
  metrics_json TEXT, features_json TEXT, path TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS strategy_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, description TEXT, params_json TEXT);
CREATE TABLE IF NOT EXISTS labels(
  evaluation_id INTEGER PRIMARY KEY, label INTEGER, ret_pct REAL, outcome TEXT, computed_at REAL);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._wlock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if path == ":memory:":
            self._memory_conn = self._connect()
        with self._wlock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        if self.path != ":memory:":
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        return c

    @property
    def conn(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = self._connect()
        return c

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._wlock:
            cur = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cur.lastrowid or 0

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._wlock:
            return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def insert(self, table: str, row: dict[str, Any]) -> int:
        cols = ",".join(row)
        q = ",".join("?" for _ in row)
        return self.execute(f"INSERT INTO {table}({cols}) VALUES({q})", list(row.values()))

    def update(self, table: str, row_id: int, row: dict[str, Any]) -> None:
        sets = ",".join(f"{k}=?" for k in row)
        self.execute(f"UPDATE {table} SET {sets} WHERE id=?", [*row.values(), row_id])

    # ---- settings (kill switch, live arm, etc. survive restarts) ----
    def get_setting(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_setting(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    def alert(self, level: str, kind: str, message: str) -> int:
        return self.insert("alerts", {"ts": time.time(), "level": level, "kind": kind, "message": message[:500]})

    def save_snapshot(self, s: Any) -> int:
        return self.insert("snapshots", {
            "mint": s.mint, "ts": s.fetched_at, "price_usd": s.price_usd, "price_sol": s.price_sol,
            "liquidity_usd": s.liquidity_usd, "fdv": s.fdv, "market_cap": s.market_cap,
            "vol_m5": s.volume.get("m5"), "vol_h1": s.volume.get("h1"), "vol_h6": s.volume.get("h6"),
            "vol_h24": s.volume.get("h24"), "buys_m5": s.buys("m5"), "sells_m5": s.sells("m5"),
            "buys_h1": s.buys("h1"), "sells_h1": s.sells("h1"), "chg_m5": s.price_change.get("m5"),
            "chg_h1": s.price_change.get("h1"), "chg_h6": s.price_change.get("h6"),
            "chg_h24": s.price_change.get("h24"), "source": s.source})
