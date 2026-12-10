# Architecture and plan

## 1. Technical architecture

```
                 ┌────────────── data providers (memebot/providers) ──────────────┐
                 │ DexScreener   GeckoTerminal   RugCheck   Solana RPC   Jupiter  │
                 │ Helius (optional)   X API (optional)   Telegram (optional)     │
                 └───────────────────────────┬────────────────────────────────────┘
                                             │  every call goes through http.py:
                                             │  rate limit, retry, validation, health status
┌──────────────────────────── orchestrator.py (Engine) ────────────────────────────────┐
│ scanner loop   discover → snapshot → cheap filters → SECURITY → candles+TECHNICAL    │
│                → SMART MONEY → SOCIAL → SCORE → STRATEGY → RISK → (approval) → EXEC  │
│ monitor loop   open positions: price, liquidity, security re-check → exits           │
│ tracker loop   keeps recording prices of scored tokens → labels → ML / backtest data │
│ telegram loop  commands and approval buttons                                         │
└───────────────┬───────────────────────────────────────────────┬──────────────────────┘
                │                                               │
        SQLite (db.py)                                 web.py + static/index.html
   tokens, snapshots, evaluations,                     dashboard (polls every 3 s)
   positions, trades, equity, wallets ...
```

The 15 modules asked for, and where each lives:

| # | Module | File |
|---|---|---|
| 1 | Market data collector | `providers/dexscreener.py`, `providers/geckoterminal.py`, `http.py` |
| 2 | Token discovery engine | `orchestrator.py` → `discover()`, `prefilter()` |
| 3 | Blockchain analytics | `providers/chain.py` (`SolanaRPC`, `RugCheck`) |
| 4 | Smart money tracker | `engines/smart_money.py` |
| 5 | Social intelligence | `engines/scoring.py` → `SocialEngine` |
| 6 | Security scanner | `engines/security.py` |
| 7 | Technical analysis | `engines/technical.py` |
| 8 | AI scoring engine | `engines/scoring.py` → `ScoringEngine`; `engines/ml.py` |
| 9 | Strategy engine | `engines/strategy.py` |
| 10 | Risk management | `engines/risk.py` → `RiskManager` |
| 11 | Trade execution | `engines/execution.py`, `engines/signer.py` |
| 12 | Portfolio manager | `engines/risk.py` → `Portfolio` |
| 13 | Notification service | `notify.py` |
| 14 | Dashboard | `web.py`, `static/index.html` |
| 15 | Backtesting engine | `engines/backtest.py` |

Modules talk to each other only through the data types in `models.py`
(`TokenSnapshot`, `SecurityReport`, `ScoreResult`, `Decision`, `Fill`, `ExitAction`).

### Design rules that run through everything

- **No data is not good data.** Each fact is tagged verified, estimated or unavailable. A token
  whose safety can't be verified is rejected. A score category with no data is excluded and the
  dashboard says so.
- **Never trade on a stale price.** The market is re-read immediately before every buy, and the
  DexScreener price is cross-checked against a Jupiter quote. If they disagree, no trade.
- **One veto is enough.** A critical security finding, a risk limit or the emergency stop each
  block a trade on their own, whatever the score.
- **Failures are contained.** A provider outage or a bug in one loop is logged and retried; it
  never stops the other loops or the exits on open positions.

## 2. APIs and data providers

| Provider | Used for | Key needed | Limit respected |
|---|---|---|---|
| DexScreener `api.dexscreener.com` | Price, liquidity, volume, buy/sell counts, SOL price | No | 120/min (allowed 300) |
| GeckoTerminal `api.geckoterminal.com/api/v2` | New and trending pools, OHLCV candles, unique buyer counts | No | 20/min |
| RugCheck `api.rugcheck.xyz` | Authorities, holders, insiders, LP lock, risk flags | No | 30/min |
| Solana RPC | Mint/freeze authority straight from chain, balances, simulation | No (public RPC) or Helius | 60/min |
| Jupiter Swap V2 `api.jup.ag/swap/v2` | Quotes, honeypot sell test, paper fills, live swaps | No (0.5 req/s) or free key | 25/min keyless |
| Helius | Wallet swap history for smart-money tracking | Free key | 60/min |
| X API v2 | Hourly mention counts | Paid plan | 10/min |
| Telegram Bot API | Alerts, commands, approvals | Free bot token | 25/min |

## 3. Recommended chain and DEX integration

**Solana, routed through Jupiter.** Most memecoin launches happen on Solana, fees are a fraction
of a cent, and Jupiter finds the best route across Raydium, Orca, Meteora, Pump.fun AMM and others
with one API. Its `/order` + `/execute` flow also handles transaction landing.

Another chain or DEX is added by writing one class with `buy()` and `sell()` (see
`BaseExecutor` in `engines/execution.py`) and matching provider classes.

## 4. Project folder structure

```
memebot/
├── run.py                  start here
├── config.yaml             all settings
├── .env.example            template for secrets
├── requirements.txt
├── Dockerfile              optional, untested
├── README.md
├── docs/ARCHITECTURE.md
├── memebot/
│   ├── config.py           loads + validates settings, live-trading safeguards
│   ├── models.py           shared data types
│   ├── http.py             rate-limited retrying HTTP client
│   ├── db.py               SQLite schema + helpers
│   ├── notify.py           Telegram
│   ├── orchestrator.py     the engine and its loops
│   ├── web.py              dashboard API
│   ├── static/index.html   dashboard UI
│   ├── providers/          dexscreener.py, geckoterminal.py, chain.py
│   └── engines/            security, technical, smart_money, scoring, strategy,
│                           risk, execution, signer, ml, backtest
└── tests/                  88 tests; fakes.py is a simulated market for offline testing
```

## 5. Roadmap

| Stage | Status |
|---|---|
| 1. Data layer, validation, storage | Built and unit tested |
| 2. Security scanner, technicals, scoring | Built and unit tested |
| 3. Strategy, risk, portfolio, paper execution | Built, tested end to end on simulated data |
| 4. Dashboard, Telegram, backtester, ML | Built and tested |
| 5. **First run on real data (paper)** | **Next step, on your machine.** Watch the System panel for feed errors |
| 6. Two to four weeks of paper trading | Collects the data the backtester and ML need |
| 7. Review results, tune `config.yaml`, backtest changes | After stage 6 |
| 8. Live with tiny size and manual approval | Only if paper results justify it |

## 6. Database schema

SQLite file at `data/memebot.db`. Full definitions are at the top of `memebot/db.py`.

| Table | Holds |
|---|---|
| `tokens` | Every token seen: mint, pool, decimals, first price, how it was found |
| `snapshots` | Price, liquidity, volume, buy/sell counts over time |
| `evaluations` | Every scoring decision with its full breakdown, security report and features |
| `positions` | Open and closed positions: entry, stop, take-profit ladder, P&L |
| `trades` | Every buy and sell with price, fees, slippage, reason (unique key stops duplicates) |
| `equity` | Portfolio value once a minute |
| `wallets`, `wallet_trades` | Tracked wallets, their swaps and evidence-based scores |
| `approvals` | Trades waiting for manual approval |
| `labels` | Outcome of each evaluation (hit target, stopped, vanished) for ML |
| `model_versions`, `strategy_changes` | Every trained model and every activation |
| `alerts`, `settings` | Log, emergency stop state, risk anchors |

## 7. What differs from the original brief, and why

**Different technology, same job**

| Brief suggested | Built with | Reason |
|---|---|---|
| FastAPI | Starlette (what FastAPI is built on) | Could be tested in the build environment; FastAPI could not be installed there |
| PostgreSQL + Redis | SQLite | No database server to install or secure. Rate limits, not storage, are the bottleneck |
| React / Next.js | One HTML file | No build step, nothing to compile |
| WebSockets | 3-second polling | Simpler, and the data sources update more slowly than that anyway |
| Async engine | Threads | Four slow loops limited by API rate limits; threads are easier to reason about |

**Not built, with the practical alternative**

- **Reddit and Telegram monitoring.** No reliable free API; scraping breaks often and is easy to
  fake. Social sentiment uses X counts only, and only if you supply a token.
- **Bot and fake-engagement detection on social posts.** Needs post-level data. Instead, paid
  DexScreener boosts are labelled as promotion, mentions that appear from nowhere are flagged, and
  social can never be more than 10 of 100 points.
- **Bundled-buy and wallet-cluster detection from raw transactions.** Needs heavy on-chain
  indexing. The bot relies on RugCheck's insider-graph flags plus holder concentration limits.
- **Wash-trading detection** is heuristic only (volume vs liquidity, trades vs unique wallets) and
  is labelled as an estimate.
- **Hardware wallet signing.** Not practical for an unattended bot. Use a dedicated wallet instead.
- **Historical backtests on downloaded data.** Deliberately left out: history only exists for
  tokens that survived, which makes every strategy look good. The backtester replays the bot's own
  recordings, dead tokens included.
- **Automatic wallet discovery** is basic: early buyers of tokens that tripled become candidates,
  then have to earn a score from their own history.

**Known weak spots**

- Never run against the real APIs (see README section 6).
- The scoring formulas and thresholds are reasoned starting points. They have not been calibrated
  on real outcomes because no real outcomes exist yet. That is what stages 6 and 7 are for.
- Paper fills use real Jupiter quotes plus a penalty, but real memecoin execution can be worse
  (failed transactions, sandwich attacks, fast-moving pools).
- Exits are checked every 12 seconds. A token can fall much further than the stop in that time.
