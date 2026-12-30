# crypto-telegram-bot

A Telegram bot for tracking a crypto portfolio on Hyperliquid, executing rebalancing trades there, and automatically fetching signal allocations.

## Features

- **Portfolio tracking** — combines a Hyperliquid account's spot coins, perps and USDC into a single portfolio view
- **Portfolio rebalancing** — computes per-asset deltas against target allocations and executes market orders on Hyperliquid
- **Signal scraping** — fetches RSPS signal allocations via headless browser with a session you log in to by hand, with timestamp-based deduplication
- **Stale signal detection** — reads each message's posting time from its ID and auto-clicks "See present" to ensure the latest signal is fetched
- **Shutdown notifications** — sends a Telegram message when the bot stops
- **Dry-run mode** — preview trades before executing anything real
- **Dust filtering** — skips trades below a configurable USD minimum to avoid exchange errors
- **Telegram interface** — all commands available via bot

## Supported Assets

| Asset | A long is held as |
|-------|-------------------|
| BTC, ETH, SOL, HYPE | Spot |
| SUI, XRP, DOGE, LINK, BNB, NEAR, PAXG | 1x perp |
| WTI OIL, BRENT OIL | 1x perp on trade.xyz |
| Any other coin a signal names | 1x perp, when Hyperliquid lists one |
| USDC | Spot balance, which also margins the perps |

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure environment

Create a `.env` file:

```env
# Telegram
BOT_TOKEN=your_telegram_bot_token
CHAT_ID=your_chat_id
# Who may run commands (optional, comma-separated Telegram user ids).
# When set, these users can also use the bot in a private chat.
ALLOWED_USER_IDS=123456789

# Hyperliquid — see "The Hyperliquid account" below
HYPERLIQUID_ACCOUNT_ADDRESS=your_hyperliquid_main_address
HYPERLIQUID_PRIVATE_KEY=your_hyperliquid_api_wallet_private_key

# Currency values are shown in (optional, default EUR; /currency changes it)
DISPLAY_CURRENCY=EUR

# Discord (optional) — new signals are also posted to this channel webhook
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Trade settings (optional)
MIN_TRADE_USD=1.0

# Shorts (optional, default false) — see "Shorts in signals" below
SHORTS_ENABLED=false
SHORT_LEVERAGE=1
```

### 3. Set target allocations

Edit `config/targets.json`:

```json
{
    "BTC": 50,
    "ETH": 30,
    "USDC": 20
}
```

Percentages do not need to sum to 100 — any unallocated portion is treated as no target.

### 4. Run

```bash
python run.py
```

#### Docker

```bash
docker build -t crypto-telegram-bot .
docker run --env-file .env crypto-telegram-bot
```

## Deployment

The bot runs on k3s as a single-replica Deployment. Its manifests are **not in
this repo** — the cluster is reconciled by ArgoCD from
[palm-octo-chainsaw/homelab-gitops](https://github.com/palm-octo-chainsaw/homelab-gitops),
under `manifests/crypto-bot/`. `secret.example.yaml` there documents every
environment variable the bot expects.

A `v*.*.*` tag push builds the image, commits the new tag into that repo, and
ArgoCD rolls it out; CI then waits for the rollout and fails the release if the
bot does not come up, or restarts within the next 90 seconds. Nothing runs
`kubectl set image` any more.

The container starts as root to hand its volumes to the user `bot`, and then runs the bot as that user.
The browser that reads TRW runs in Chromium's sandbox where the host allows one; the log says so if not.

Every start of the bot begins a new file in `logs/`, named after the day, and deletes those not written
to for 90 days.

## Telegram Commands

| Command | Description |
|---------|-------------|
| `/check` | Show current allocation vs targets, flag assets that need rebalancing |
| `/balance` | Show raw balances and open perps |
| `/total` | Show total portfolio value in the display currency |
| `/currency [CODE]` | Show the display currency, or change it (e.g. `/currency USD`) |
| `/get_targets` | Show current target allocations |
| `/set_target SYMBOL PCT` | Update a target (e.g. `/set_target BTC 40`) |
| `/rebalance` | Preview rebalancing trades (dry run) |
| `/rebalance live` | Execute real market orders on Hyperliquid |
| `/fetch_signal` | Fetch latest RSPS signal and update targets; the next signal check trades it |
| `/puller start\|stop` | Turn the signal checks on or off, also across restarts |
| `/status` | Show scheduled poller status |
| `/performance [24h\|7d\|30d\|all]` | Portfolio value change over a window |

A command that waited more than 5 minutes, because the bot was down or busy, is not run any more: the
bot says so instead. Editing a message does not run its command again.

The bot keeps answering while it trades a signal. A command that needs the account waits until the
rebalance is done, and so does what is sent after it.

`/performance` measures from hourly snapshots. When the last one before a window is much older than its
start, the line says how much time it really covers.

## Degraded balance reads

When Hyperliquid can't be read, `data/balance.py` falls back to `0.0`, which is indistinguishable
from an empty account. `Balance.degraded` records that, and three things follow from it:

- **Values are not shown.** `/total`, `/balance` and `/performance` say that the account can't be read.
- **Rebalancing is refused outright.** Holdings that read `0.0` look like they were already sold, and
  trading on that moves the rest of the book toward a portfolio that doesn't exist.
- **Snapshots** are marked `partial`. Partial rows are kept for the audit trail and excluded from
  every `/performance` baseline — an outage leaves a gap in the history rather than a false
  percentage. (An exchange outage once persisted a $2.64 total, which later became a 7d baseline and
  reported +442,768%.)

A missing `HYPERLIQUID_ACCOUNT_ADDRESS` counts as degraded too: nothing was read, which is not the
same as nothing held. So does an answer that leaves out part of the account: Hyperliquid holds back
the margin of every perp, so USDC on hold without a position to explain it, or a position without any
USDC, is read again and then refused.

As a backstop for failures that report a plausible-looking total, one below `SNAPSHOT_GATE_MIN_RATIO`
of the last clean snapshot is recorded as partial and not traded on. The gate disarms once that
baseline is older than `SNAPSHOT_GATE_MAX_AGE_HOURS`, so a genuine collapse, or a withdrawal that
large, cannot block the bot forever. An account that reads as empty is never traded on.

## Architecture

```
run.py                          # Entry point, registers Telegram handlers
├── portfolio.py                # Portfolio state, rebalance logic, trade execution
├── data/
│   ├── balance.py              # Hyperliquid holdings
│   ├── hyperliquid_account.py  # Reading the account's USDC, coins and perps
│   ├── hyperliquid_book.py     # Placing a rebalance's orders against the free USDC
│   ├── longs.py                # A signal's longs, on spot or a 1x perp
│   ├── shorts.py               # A signal's shorts, as perps
│   ├── trading.py              # Hyperliquid orders through ccxt
│   ├── database.py             # PostgreSQL signal/trade/snapshot storage
│   ├── prices.py               # Hyperliquid prices
│   ├── fx.py                   # Display currency (USD → EUR etc.)
│   └── scraper.py              # Signal scraper (Playwright)
├── utils/
│   ├── command_handlers.py     # Telegram command handlers
│   └── helpers.py              # JSON I/O, logging, formatting
├── summary.py                  # Message formatting
├── constants.py                # Environment variable loading
└── config/
    └── targets.json            # Target allocations
```

## Rebalancing

The bot computes the delta between each asset's current allocation and its target. Assets more than 3% off trigger a rebalance warning on `/check`.

`/rebalance` shows the exact trades needed. `/rebalance live` executes them as market orders on
Hyperliquid, each capped 1% through the mid:

- Longs in BTC, ETH, SOL and HYPE are bought on spot (UBTC, UETH and USOL are Unit-bridged tokens).
  Every other coin has no spot book there, or one too thin to trade, and is held as a 1x cross perp
  long, which pays funding. Oil (`WTI OIL`, `BRENT OIL`) is a perp too, on trade.xyz.
- Holdings are the spot tokens plus the long perps, valued at Hyperliquid mids. A long perp's
  notional comes out of the USDC, so the coins and USDC add up to the equity.
- Each rebalance places every sell and cover first, then the buys and opens, scaled down together
  to the free USDC. What the USDC could not carry is reported.
- A coin is traded when Hyperliquid lists a perp for it. Any other a signal names is reported, and its
  weight stays in USDC.

Trades below the minimum are skipped as dust. The minimum is the larger of `MIN_TRADE_USD`
(default $1) and Hyperliquid's own, read from ccxt market metadata ($10). Only an order that closes a
whole perp may be smaller.

### The Hyperliquid account

Use an API wallet, not the main key: create one at app.hyperliquid.xyz → More → API, approve it
for the main account, and set `HYPERLIQUID_PRIVATE_KEY` to its key. It can trade but not withdraw.
`HYPERLIQUID_ACCOUNT_ADDRESS` is the main account it trades for — the address you deposited to, not
the API wallet's own address.

An API wallet expires, and Hyperliquid then refuses every order. The bot checks its own at every start
and once a day, and warns in the chat from two weeks before. To renew it, create a new one the same way,
change `HYPERLIQUID_PRIVATE_KEY` and restart the bot.

The account must be in Unified mode (Hyperliquid → Settings), where spot and perps share one USDC
balance. In any other mode the rebalance trades nothing and says so: an API wallet cannot move USDC
between the two. Portfolio margin is refused outright.

## Signal Polling

The bot polls TRW for new RSPS signals every 15 minutes. Each signal is stored with the time its message was posted (`2026-04-18 03:09`, read from the message's ID), and one already stored is not processed again. If TRW opens the channel on older messages, the scraper clicks "See present" to jump to the latest.

When a new signal is detected, targets are updated. One that changes any weight, long or short, is traded however small the change; orders below the minimum are still skipped as dust. One that only repeats the last signal is traded if an asset has drifted more than 3% from its target.

A signal that could not be traded, because balances or prices could not be read or an order failed, stays pending. Each poll tries it again until it works, also after a restart. When only some orders failed or were filled in part, just those are tried again. The chat is told about the first failure and about every trade that goes out.

Three failed checks in a row, whether TRW or the database fails, are reported in the chat. A message that Telegram can't take waits in memory and is sent, marked as late, once it can.

### Logging in to TRW

The bot reads TRW with a session saved in `.trw_session/state.json`. TRW's login form asks to verify
a human, so only you can make one. It lasts for months; once it expires, scrapes fail with a message
saying so.

1. Run `python -m scripts.trw_login` on a machine with Chrome.
2. Log in, wait for the signal channel to load, and close the window.
3. Copy the saved file to the bot's `.trw_session/` and give it to the bot's user, with
   `chown bot .trw_session/state.json` in the container. No restart is needed.

The file grants access to the account, so treat it like a password.

### Long and short books

A signal can list its positions under `RSPS Long Signal` and `RSPS Short Signal`. Their weights are
taken as written, and whatever the two leave over goes to USDC: 10% long and 5% short is 85% USDC.
Only books above 100% together are scaled down.

The signal is rejected when a line can't be read, when a book doesn't add up to the gross it states,
when a coin is in both books, or when the net section below them lists positions.

### Shorts in signals

Signals can call shorts. The parser reads each one as a negative weight, in any of these forms:
`10% SOL Short`, `10% SOL (SHORT)`, `10% Short SOL`, `Short: 10% SOL`, `-10% SOL`, or lines under a
`Shorts:` heading (up to the next `Longs:` heading). Signals are stored exactly as written, shorts
included, so a signal that only changes its shorts still counts as new.

A short is never a spot target: its weight is added to the USDC target, and the coin it names gets a
0% target, so any of it already held is sold rather than kept as a long. Telegram, Discord, and
`/info` list shorts separately and say where they are held.

The parser never resolves a doubtful line toward a long, because reading a short as a long buys the
coin the signal is betting against. When it can't tell which side an allocation is on (e.g.
`80% BTC, 10% SOL short` on one line), when one coin is listed as both long and short, or when a
short names no coin, the whole signal is rejected and the targets stay as they were. The failure
counts as a failed scrape (alerted on the third in a row) and shows in `/fetch_signal`.

A signal under a single `RSPS Signal` title has to add up to 95–105%, longs and shorts together. Any
other total means that part of it was misread, or that the message only talks about a signal, and it is
rejected the same way.

With `SHORTS_ENABLED` off, that USDC just sits in the account. With it on, every rebalance (manual or
after a new signal) brings the shorts on Hyperliquid perps to the latest stored signal:

- Each short is sized as its % of the whole portfolio (less the rebalance reserve), at the
  Hyperliquid mid. Only the difference from the open position is traded, as a market order capped
  1% through the mid. A coin the signal no longer shorts is covered in full with a reduce-only buy.
- The USDC target that holds the shorts' weight is their margin. Shorts the free margin cannot carry
  are scaled down together, and the rest is reported.
- Positions are cross margin at `SHORT_LEVERAGE` (default 1x, where a coin has to roughly double
  before the account is at risk). Their unrealized PnL counts as USDC in the portfolio total.
- Coins Hyperliquid lists per thousand units (SHIB as kSHIB) are found automatically. A coin with
  no perp is skipped and its weight stays in USDC.
- Oil (`WTI OIL`, `BRENT OIL`) trades on trade.xyz, an exchange that runs on Hyperliquid and is
  margined from the same USDC, which needs a Unified account.
- Covers go first, so the margin they release can back the opens.
- A long perp is never covered as a short: it is one of the bot's longs.
- If the latest signal can't be read or Hyperliquid can't be reached, the positions are left as
  they are.
