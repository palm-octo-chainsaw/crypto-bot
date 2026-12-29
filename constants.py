from os import getenv
from dotenv import load_dotenv


load_dotenv()
BOT_TOKEN = getenv("BOT_TOKEN", "")
CHAT_ID = getenv("CHAT_ID")
# Telegram user ids allowed to run commands, comma-separated. Empty means anyone
# in CHAT_ID may; set it once CHAT_ID is a group whose members should not trade.
ALLOWED_USER_IDS = frozenset(
    int(uid) for uid in getenv("ALLOWED_USER_IDS", "").split(",") if uid.strip()
)
DATABASE_URL = getenv("DATABASE_URL", "")
# The EVM wallet whose leverage tokens on Arbitrum /leverage shows.
META_MASK = getenv("META_MASK", "")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
MIN_TRADE_USD = float(getenv("MIN_TRADE_USD", "1.0"))
# Currency values are shown in until /currency picks another. The bot still counts
# in USD; only what reaches the chat is converted.
DISPLAY_CURRENCY = getenv("DISPLAY_CURRENCY", "EUR").strip().upper()
# ECB reference rates, no key needed.
FX_RATES_URL = "https://api.frankfurter.dev/v1/latest"
REBALANCE_RESERVE_PCT = float(getenv("REBALANCE_RESERVE_PCT", "0.5"))
# Opt-in to trading a signal's shorts as Hyperliquid perps. Off, a short's weight
# is held in USDC. On, that USDC is the shorts' margin, and each short is opened
# against it at SHORT_LEVERAGE.
SHORTS_ENABLED = getenv("SHORTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
# The main Hyperliquid account, and the private key of an API wallet approved for
# it (app.hyperliquid.xyz → More → API). The API wallet can trade but not withdraw.
HYPERLIQUID_ACCOUNT_ADDRESS = getenv("HYPERLIQUID_ACCOUNT_ADDRESS", "")
HYPERLIQUID_PRIVATE_KEY = getenv("HYPERLIQUID_PRIVATE_KEY", "")
# Cross-margin leverage set on each shorted coin. At 1x the margin equals the
# position, so a coin has to roughly double before the account is at risk.
SHORT_LEVERAGE = max(int(getenv("SHORT_LEVERAGE", "1")), 1)
# Backstop for the degraded-venue check in Balance.degraded: an account worth
# less than this fraction of the last clean snapshot is treated as a failed read
# rather than a real drawdown. Its snapshot is marked partial and no rebalance
# trades on it. Must be between 0 and 1 — a ratio of 1 or more would reject every
# read, including gains.
SNAPSHOT_GATE_MIN_RATIO = min(max(float(getenv("SNAPSHOT_GATE_MIN_RATIO", "0.2")), 0.0), 0.99)
# Only apply that gate against a recent baseline, so a genuine collapse cannot
# lock snapshots and trades out forever: once the last clean row ages past this,
# both resume.
SNAPSHOT_GATE_MAX_AGE_HOURS = float(getenv("SNAPSHOT_GATE_MAX_AGE_HOURS", "48"))
# Optional: new signals are also posted here. Empty disables Discord.
DISCORD_WEBHOOK_URL = getenv("DISCORD_WEBHOOK_URL", "")
TRW_EMAIL = getenv("TRW_EMAIL")
TRW_PASSWORD = getenv("TRW_PASSWORD")
TRW_TOTP_SECRET = getenv("TRW_TOTP_SECRET")
TRW_SIGNAL_URL = "https://app.jointherealworld.com/chat/01GGDHGV32QWPG7FJ3N39K4FME/01H83QAX979K9R7QTMH74ATR8C"
