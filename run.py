"""Start the bot and its dashboard:   python run.py"""
from __future__ import annotations

import sys

import uvicorn

from memebot.config import ConfigError, load
from memebot.orchestrator import Engine
from memebot.web import create_app


def main() -> None:
    try:
        cfg, secrets = load()
    except (ConfigError, FileNotFoundError) as e:
        sys.exit(f"Config problem: {e}")
    host, port = cfg.dashboard.host, int(cfg.dashboard.port)
    if host not in ("127.0.0.1", "localhost") and not secrets.dashboard_password:
        sys.exit("Refusing to start: the dashboard is exposed to the network (dashboard.host) but DASHBOARD_PASSWORD is not set in .env")
    engine = Engine(cfg, secrets)
    engine.start()
    print(f"\n  Memebot running in {engine.mode.upper()} mode")
    if engine.mode_notes:
        print("  Live mode was requested but is OFF because: " + "; ".join(engine.mode_notes))
    print(f"  Dashboard: http://{host}:{port}\n  Press Ctrl+C to stop.\n")
    try:
        uvicorn.run(create_app(engine), host=host, port=port, log_level="warning")
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
