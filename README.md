# Memebot

A Solana memecoin trading bot that finds new tokens, checks them for scams, scores them out of 100,
and trades them with strict risk limits. It comes with a live dashboard.

**It starts in paper trading mode: real market data, pretend money.** Live trading is off until you
deliberately switch it on in three separate places.

> Honest warning: most memecoin traders and most trading bots lose money. This bot is built to be
> careful, not to be profitable by magic. Nobody has shown that this strategy makes money. Run it on
> paper for weeks and look at the results before you even think about real money.

---

## 1. Set it up (about 5 minutes)

You need a computer or server that stays on, with **Python 3.10 or newer**.

```
# 1. Unzip the folder, open a terminal inside it, then:
pip install -r requirements.txt

# 2. Start it
python run.py
```

Open **http://127.0.0.1:8787** in a browser on the same machine. That's the dashboard.

Give it a minute or two. The scanner table fills up as tokens are analysed. Most will say REJECT or
WATCH; that is normal. The bot only buys when many separate checks agree.

To stop the bot press `Ctrl+C`. Your paper balance, trades and history are saved in `data/memebot.db`.

### Running it on a server

1. Copy `.env.example` to `.env` and set `DASHBOARD_PASSWORD` to a long password.
2. In `config.yaml` change `dashboard.host` to `0.0.0.0`.
3. Start it with `python run.py` and visit `http://YOUR_SERVER_IP:8787`.

The bot refuses to start on a public address without a password.

---

## 2. Optional extras

All of these go in the `.env` file. None are needed for paper trading.

| Setting | What it unlocks | Cost |
|---|---|---|
| `HELIUS_API_KEY` | Smart-money wallet tracking, faster blockchain reads | Free tier at dashboard.helius.dev |
| `JUPITER_API_KEY` | Faster price quotes | Free tier at portal.jup.ag |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | Alerts on your phone, `/status` `/stop` `/resume`, approve/reject buttons | Free |
| `X_BEARER_TOKEN` | Social sentiment from X | Paid X API plan |

Without a key, that part of the score shows "no data" and is left out of the total. It is never
filled in with guesses.

To track specific wallets, add their addresses under `smart_money.watchlist` in `config.yaml`
(needs the Helius key). A wallet only counts as "smart" once its own trade history proves it.

---

## 3. Changing how it trades

Everything is in `config.yaml`, with a comment on each line. The ones that matter most:

- `strategy.entry_score` (default 80): how high a token must score before the bot buys.
- `strategy.manual_approval`: set to `true` and the bot asks you before every buy.
- `risk.risk_per_trade_pct` (default 1): how much of the account one losing trade can cost.
- `risk.max_daily_loss_pct` (default 4): after losing this much in a day, no new trades until tomorrow.
- `capital.starting_sol`: your paper balance. To reset paper trading, stop the bot and delete `data/memebot.db`.

Restart the bot after changing the file.

---

## 4. Testing a strategy

The bot records every token it scores and keeps following its price for six hours, including tokens
that later die. After it has run for a few days you can replay that record:

```
python -m memebot.engines.backtest            # how the current settings would have done
python -m memebot.engines.backtest --compare  # compare entry scores 70 to 90 side by side
```

There is also a **Test my settings on past data** button on the dashboard. Fewer than 30 trades tells you nothing,
and the report says so.

Once 300 outcomes are recorded, **Learn from results so far** on the dashboard fits a machine-learning
model and tests it on tokens it has never seen. It is only used if you press **Start using it**, and the
dashboard tells you plainly when a model is no better than guessing.

---

## 5. Live trading (read all of this first)

Live trading sends real swaps from a real wallet. You can lose everything in that wallet.

It only switches on when **all** of these are true:

1. Real-money mode is switched on: the switch on the dashboard's Health tab, `/live` in Telegram
   (both ask you to confirm), or `mode: live` in `config.yaml`
2. `LIVE_TRADING_CONFIRM=I_UNDERSTAND_I_CAN_LOSE_EVERYTHING` in `.env`
3. `WALLET_PRIVATE_KEY` in `.env`
4. `DASHBOARD_PASSWORD` in `.env`
5. You confirm: the switch does this for you; with `mode: live` in `config.yaml` you type
   `ARM LIVE TRADING` on the dashboard after the bot starts

Switch back any time with the dashboard switch or `/practice` in Telegram. The switch, once used, wins
over `config.yaml`. The wallet key and the confirmation phrase must still be put in `.env` by hand.

If any is missing the bot runs in paper mode and tells you why.

Rules to follow:

- **Use a brand-new wallet** made only for this bot. Never use your main wallet's key.
- Put in only an amount you could lose completely without it mattering.
- **The live trading code has never sent a real transaction.** It is tested against simulated
  responses only. Start with the smallest possible amounts and watch every trade.
- Keep `manual_approval: true` at first.

The **STOP ALL BUYING** button (or `/stop` in Telegram) blocks all new trades at once and stays on
after a restart.

---

## 6. What has and hasn't been tested

Tested here (88 automated tests, run with `python -m pytest`):

- Every scoring, security, strategy, risk and bookkeeping rule
- The whole pipeline end to end against a simulated market: scams rejected, entries, partial
  take-profits, trailing stops, stop losses, liquidity pulls, dead tokens, outages
- Wallet signing (signatures verified cryptographically), backtester, ML training, dashboard login

**Not** tested, because the build environment had no internet access:

- **The bot has never been run against the real APIs.** The DexScreener, RugCheck and Jupiter
  response formats were checked against their live documentation and sample responses. The
  GeckoTerminal, Helius and X formats come from documentation only. If a provider's format differs,
  the dashboard's System panel will show that feed in error and the bot will simply not trade.
- Real swaps (see above).
- The Dockerfile.

See `docs/ARCHITECTURE.md` for how it all fits together and what was left out on purpose.

---

## 7. Automatic updates and the Telegram dashboard button

**Updates.** Every 10 minutes the bot reads `memebot/VERSION` in its GitHub repository. If the number
there is higher than its own, it downloads the code, checks that every file is valid and that the new
bot can start with your settings, swaps it in and restarts itself. It only ever replaces the `memebot/`
folder and `requirements.txt`: never `.env`, `config.yaml` or the database. The version it replaced is
kept as `memebot.previous`. In real-money mode a running bot never replaces itself; the update goes in
the next time you restart the server. Write `UPDATE_REPO=off` in `.env` to switch updates off.

To publish a new version: raise the number in `memebot/VERSION` and push to the `main` branch.

**Dashboard button.** Send `/dashboard` (or press 🖥 Dashboard) in Telegram and the bot replies with a
button that opens the dashboard. Set `DASHBOARD_URL` in `.env` if the address it works out is wrong.

**Trading style.** Careful, Balanced or Aggressive: choose it on the dashboard's Health tab or with `/style` in
Telegram. A style only changes how picky the bot is about what it buys. Scam checks, the loss limit on every
trade and the daily and weekly loss limits are the same in every style.

**Wallets tab.** Lists every trader the bot is watching, with each one's banked profit, win rate and the result
of every coin they traded. Paste a wallet address there to follow it. Needs a Helius key.
