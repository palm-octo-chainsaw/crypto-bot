import asyncio
import html
import logging
import math
import os
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from telegram import Update, BotCommand
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import Application, ApplicationHandlerStop, ContextTypes, ExtBot, JobQueue

from utils import discord
from utils.helpers import format_message, split_shorts, write_json
from portfolio import AccountUnreadable, Portfolio, STABLE
import constants
from constants import CHAT_ID
from data.scraper import fetch_signal as scrape_signal, TRWRateLimitError, TRWInvalidCredentialsError
from data.prices import hyperliquid_lists
from data import fx
from data.database import (
    DisplayRate, record_signal, get_latest_message_timestamp, get_latest_allocations,
    get_recent_trades, get_snapshot_at_or_before, get_earliest_snapshot,
    get_setting, mark_signal_traded, set_setting, signal_is_pending,
)

logger = logging.getLogger(__name__)

portfolio = Portfolio()

TARGETS_FILE = "config/targets.json"
GENERIC_ERROR_REPLY = "⚠️ Something went wrong."
COMMAND_FAILED_LOG = "Command failed: %s"
LIVE_REBALANCE_ERROR_REPLY = ("⚠️ Live rebalance failed partway — some trades may already "
                              "have executed. Check the exchange before retrying.")
FETCH_SIGNAL_ERROR_REPLY = "⚠️ Error fetching signal."
AUTO_REBALANCE_ERROR_REPLY = "⚠️ Auto-rebalance failed."
UNTRADED_SIGNAL_NOTE = "\n\n🔁 Every signal check tries again until it works."

# Telegram rejects messages over 4096 characters; leave room for the headline.
ERROR_DETAIL_MAX_CHARS = 3500
REDACTED = "[redacted]"

SIGNAL_POLL_INTERVAL_SECONDS = 900  # 15 minutes
SIGNAL_POLL_JOB_NAME = "signal_poll"
# Where /puller keeps its choice. Nothing stored means running.
PULLER_SETTING = "puller"
PULLER_STOPPED = "stopped"

# A /performance window starts at the last snapshot before it, so this is how far off it can be.
SNAPSHOT_INTERVAL_SECONDS = 3600
SNAPSHOT_JOB_NAME = "snapshot"

# Telegram keeps what is sent while the bot is down and hands it over at the next start.
COMMAND_MAX_AGE = timedelta(minutes=5)

# Lives beside the logs (a volume the container owns) rather than in /tmp, which
# is world-writable: anything else in the image could keep the stamp fresh and
# hide a dead loop from the probe.
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "logs/heartbeat")
HEARTBEAT_INTERVAL_SECONDS = 60
HEARTBEAT_JOB_NAME = "heartbeat"

SEND_ATTEMPTS = 3
SEND_RETRY_BASE_DELAY_SECONDS = 2.0

_last_poll_time: datetime | None = None
_last_poll_status: str = "not yet run"
_poll_success_count: int = 0
_poll_failure_count: int = 0
_started_at: datetime = datetime.now(timezone.utc)
_discord_status: str = "not yet posted"
# Strong references to in-flight Discord posts: asyncio only keeps weak ones,
# so an unreferenced task can be garbage-collected mid-post.
_discord_tasks: set[asyncio.Task] = set()
# Messages Telegram could not take, oldest first. What cuts off TRW or Hyperliquid often
# cuts off Telegram too, just when there is something to report.
_outbox: list[dict] = []

# Everything that works on the account runs in this one thread. Not on the event loop,
# which a rebalance would hold up for half a minute, and never two things at once: they
# share `portfolio`, and a second rebalance has to see what the first one did.
_account_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="account")
_account_busy_since: float | None = None
# Nothing takes this long there. What does hangs, and only a restart gets the bot going again.
ACCOUNT_STUCK_SECONDS = 300


async def _on_account(function, *args, **kwargs):
    """Run `function` in the account thread, after whatever is waiting there already."""
    def job():
        global _account_busy_since
        _account_busy_since = time.monotonic()
        try:
            return function(*args, **kwargs)
        finally:
            _account_busy_since = None
    return await asyncio.get_running_loop().run_in_executor(_account_thread, job)


async def _send_with_retry(send, *args, **kwargs):
    """Call a Telegram send coroutine, retrying transient network failures.

    The long-poll connection and the one used for outgoing calls are separate
    pools, so a resolver hiccup breaks replies while `get_updates` keeps
    succeeding on its already-open socket: commands are received and answers
    vanish, with nothing on screen to say why. Retrying turns a short blip into
    a late reply instead of silence.

    BadRequest subclasses NetworkError in PTB but means the message itself is
    wrong (bad Markdown, empty text) — resending it fails identically.
    """
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            return await send(*args, **kwargs)
        except BadRequest:
            raise
        except NetworkError as err:
            if attempt == SEND_ATTEMPTS:
                logger.exception("Telegram send failed after %d attempts", attempt)
                raise
            delay = SEND_RETRY_BASE_DELAY_SECONDS * attempt
            logger.warning(
                "Telegram send failed (attempt %d/%d): %s — retrying in %.0fs",
                attempt, SEND_ATTEMPTS, err, delay,
            )
            await asyncio.sleep(delay)


async def _notify(bot: ExtBot, text: str, parse_mode: str | None = "Markdown") -> None:
    """Send `text` to the chat, or leave it to the heartbeat when Telegram can't be reached.

    An outage of Telegram then neither loses the message nor stops the job that sends it.
    """
    if not _outbox:  # else it queues up behind the others
        try:
            await _send_with_retry(bot.send_message, chat_id=CHAT_ID, text=text, parse_mode=parse_mode)
            return
        except BadRequest:
            raise
        except NetworkError:
            pass  # logged by _send_with_retry
    late = f"🕐 Sent late, from {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC\n\n{text}"
    _outbox.append({"chat_id": CHAT_ID, "text": late, "parse_mode": parse_mode})


async def _deliver_outbox(bot: ExtBot) -> None:
    """Send the waiting messages, up to the first that Telegram still can't take."""
    while _outbox:
        try:
            await bot.send_message(**_outbox[0])
        except BadRequest as err:
            logger.exception("Telegram refused a late message, dropping it: %s", err)
        except TelegramError as err:
            logger.warning("%d messages are waiting for Telegram: %s", len(_outbox), err)
            return
        _outbox.pop(0)


def _secret_values() -> list[str]:
    """Credentials that must never reach the chat, longest first so a secret
    containing another is replaced whole."""
    values = [
        constants.HYPERLIQUID_PRIVATE_KEY,
        constants.BOT_TOKEN, constants.DATABASE_URL, constants.META_MASK,
        constants.TRW_PASSWORD, constants.TRW_TOTP_SECRET,
        constants.DISCORD_WEBHOOK_URL,
    ]
    if constants.DATABASE_URL:
        values.append(urlsplit(constants.DATABASE_URL).password)
    return sorted({v for v in values if v}, key=len, reverse=True)


def _redact(text: str) -> str:
    for secret in _secret_values():
        text = text.replace(secret, REDACTED)
    return text


def format_error_reply(headline: str, error: BaseException) -> str:
    """The headline plus the exception's traceback, as Telegram HTML.

    Keeps the tail of the traceback when it is too long — the raising frame
    and the exception message are what the reader needs.
    """
    detail = _redact("".join(traceback.format_exception(error)).rstrip())
    limit = ERROR_DETAIL_MAX_CHARS
    while True:
        clipped = detail if len(detail) <= limit else "…" + detail[-limit:]
        body = html.escape(clipped)
        # Escaping can lengthen the text (& -> &amp;), so trim until it fits.
        if len(body) <= ERROR_DETAIL_MAX_CHARS:
            break
        limit = limit * ERROR_DETAIL_MAX_CHARS // len(body)
    return f"{html.escape(headline)}\n\n<pre>{body}</pre>"


async def _reply_error(update: Update, headline: str, error: BaseException) -> None:
    if isinstance(error, AccountUnreadable):
        # Says all there is to say, and a traceback would only bury it.
        await _reply(update, f"⚠️ {error}", formatted=False)
        return
    await _send_with_retry(
        update.message.reply_text, format_error_reply(headline, error), parse_mode="HTML",
    )


def _write_heartbeat() -> None:
    with open(HEARTBEAT_FILE, "w") as file:
        file.write(str(int(datetime.now(timezone.utc).timestamp())))


async def heartbeat(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Stamp the liveness file from inside the event loop.

    A hung loop keeps the process alive and the container "Running", so nothing
    outside can tell the bot stopped working. The liveness probe on the
    Deployment reads this file's age and restarts the pod once it goes stale.
    A hung account thread leaves the loop running, so that ends the stamps too.
    Being the job that runs every minute, it also delivers late messages.
    """
    busy_since = _account_busy_since
    if busy_since is not None and time.monotonic() - busy_since > ACCOUNT_STUCK_SECONDS:
        logger.error("The account thread hangs — no heartbeat, so that the liveness probe restarts the bot")
    else:
        try:
            await asyncio.to_thread(_write_heartbeat)
        except OSError as err:
            logger.warning("Could not write heartbeat file %s: %s", HEARTBEAT_FILE, err)
    await _deliver_outbox(context.bot)


async def hourly_snapshot(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record the account's value for /performance, or skip the hour when it can't be read."""
    try:
        await _on_account(portfolio.snapshot)
    except Exception as err:
        logger.warning("No snapshot this hour: %s", err)


async def drop_late_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Refuse a command that waited while the bot was down or busy.

    A /rebalance live from an hour ago would otherwise trade as soon as the bot is back.
    """
    age = datetime.now(timezone.utc) - update.message.date
    if age <= COMMAND_MAX_AGE:
        return
    try:
        await _send_with_retry(
            update.message.reply_text,
            f"⏭️ {update.message.text} was not run: it was sent {_format_uptime(age)} ago, "
            "while the bot was down or busy. Send it again if you still want it.",
        )
    except TelegramError as err:
        logger.warning("Could not say that a late command was not run: %s", err)
    raise ApplicationHandlerStop


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log whatever a handler raised, then say so in the chat.

    Without a registered handler PTB only logs "No error handlers are
    registered" and the sender is left staring at an unanswered command.
    """
    logger.error("Unhandled exception while processing update: %s", context.error, exc_info=context.error)

    message = getattr(update, "effective_message", None)
    if message is None or isinstance(context.error, NetworkError):
        # A network error has already been through _send_with_retry — the notice
        # would fail exactly the same way.
        return
    try:
        await _send_with_retry(
            message.reply_text, format_error_reply(GENERIC_ERROR_REPLY, context.error), parse_mode="HTML",
        )
    except TelegramError as err:
        logger.warning("Could not deliver the error notice: %s", err)


async def set_bot_commands(bot: ExtBot) -> None:
    await bot.set_my_commands([
        BotCommand("check", "Check portfolio rebalance status"),
        BotCommand("balance", "Get current portfolio spot balance"),
        BotCommand("leverage", "Get current portfolio leverage balance"),
        BotCommand("get_targets", "Show current target allocations"),
        BotCommand("set_target", "Set target % for a token (e.g. /set_target BTC 40)"),
        BotCommand("total", "Get total portfolio value"),
        BotCommand("currency", "Show or change the display currency (e.g. /currency USD)"),
        BotCommand("rebalance", "Dry-run rebalance (/rebalance live to execute real trades)"),
        BotCommand("fetch_signal", "Fetch latest RSPS signal from TRW and update targets"),
        BotCommand("status", "Show scheduled poller status"),
        BotCommand("puller", "Start or stop automatic TRW polling (/puller start|stop)"),
        BotCommand("info", "Show app version, poller, signal, portfolio, connectivity"),
        BotCommand("performance", "Show portfolio performance over 24h/7d/30d/all"),
    ])


async def post_init(application: Application) -> None:
    await set_bot_commands(application.bot)
    if not (constants.HYPERLIQUID_ACCOUNT_ADDRESS and constants.HYPERLIQUID_PRIVATE_KEY):
        logger.warning("Hyperliquid credentials are missing — rebalances will not trade")
    if CHAT_ID:
        polling = "polling TRW every 15 min" if _get_poll_jobs(application) else (
            "the puller is still stopped, /puller start resumes it")
        await _send_with_retry(
            application.bot.send_message,
            chat_id=CHAT_ID,
            text=f"🟢 *Bot online* — {polling}",
            parse_mode="Markdown",
        )


async def post_stop(application: Application) -> None:
    if CHAT_ID:
        await _send_with_retry(
            application.bot.send_message,
            chat_id=CHAT_ID,
            text="🔴 *Bot stopped*",
            parse_mode="Markdown",
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(timezone.utc)
    last = _last_poll_time.strftime("%Y-%m-%d %H:%M:%S UTC") if _last_poll_time else "never"
    running = bool(_get_poll_jobs(context))
    lines = [
        "📡 *Poller Status*",
        "",
        f"Puller: {'🟢 running' if running else '🛑 stopped'}",
        "Schedule: every 15 min",
        f"Last poll: {last}",
        f"Last result: {_last_poll_status}",
        f"Discord: {_discord_status if constants.DISCORD_WEBHOOK_URL else 'off'}",
    ]
    if _credentials_invalid:
        lines.append("⚠️ Paused — TRW credentials invalid (update TRW_PASSWORD and restart)")
    remaining = _cooldown_remaining(now)
    if remaining is not None and _rate_limit_until is not None:
        mins = int(remaining.total_seconds() // 60)
        lines.append(
            f"Next poll: {_rate_limit_until:%Y-%m-%d %H:%M UTC} "
            f"(rate-limit cooldown, {mins} min remaining)"
        )
    lines.append(f"Successes: {_poll_success_count}")
    lines.append(f"Failures: {_poll_failure_count} (consecutive: {_scrape_failure_count})")
    await _reply(update, "\n".join(lines))


def _get_poll_jobs(context: ContextTypes.DEFAULT_TYPE | Application) -> tuple:
    job_queue = context.job_queue
    if job_queue is None:
        return ()
    return tuple(job_queue.get_jobs_by_name(SIGNAL_POLL_JOB_NAME))


def puller_enabled() -> bool:
    """Whether to poll. /puller stop holds until /puller start, also across restarts."""
    return get_setting(PULLER_SETTING) != PULLER_STOPPED


def schedule_polling(job_queue: JobQueue, first: int) -> None:
    job_queue.run_repeating(
        poll_signal, interval=SIGNAL_POLL_INTERVAL_SECONDS, first=first, name=SIGNAL_POLL_JOB_NAME,
        # A check that is due while the bot is held up runs late. By default it is skipped.
        job_kwargs={"misfire_grace_time": None},
    )


def _remember_puller(state: str) -> str:
    """Store the puller's state for the next start. Returns what to add to the reply if that fails."""
    try:
        set_setting(PULLER_SETTING, state)
    except Exception as err:
        logger.exception("Could not store the puller's state: %s", err)
        return "\n⚠️ This could not be saved, so the next restart undoes it. Send it again later."
    return ""


async def puller(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    action = context.args[0].lower() if context.args else None
    jobs = _get_poll_jobs(context)
    if action == "stop":
        for job in jobs:
            job.schedule_removal()
        message = "🛑 Puller stopped — automatic TRW polling paused." if jobs else "ℹ️ Puller is already stopped."
        await _reply(update, message + await asyncio.to_thread(_remember_puller, PULLER_STOPPED), formatted=False)
    elif action == "start":
        if not jobs:
            schedule_polling(context.job_queue, first=10)
        message = "ℹ️ Puller is already running." if jobs else "🟢 Puller started — polling TRW every 15 min."
        await _reply(update, message + await asyncio.to_thread(_remember_puller, "running"), formatted=False)
    else:
        await _send_with_retry(update.message.reply_text, "⚠️ Usage: /puller [start|stop]")


def _format_uptime(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _format_version_section(now: datetime) -> list[str]:
    version = os.environ.get("APP_VERSION") or "unknown"
    uptime = _format_uptime(now - _started_at)
    return [
        "🛠️ *Version & Uptime*",
        f"Version: `{version}`",
        f"Uptime: {uptime}",
        f"Started: {_started_at:%Y-%m-%d %H:%M UTC}",
    ]


def _format_poller_section(now: datetime) -> list[str]:
    last = _last_poll_time.strftime("%Y-%m-%d %H:%M:%S UTC") if _last_poll_time else "never"
    lines = [
        "📡 *Poller*",
        f"Last poll: {last}",
        f"Last result: {_last_poll_status}",
        f"Successes: {_poll_success_count}  Failures: {_poll_failure_count} (consecutive: {_scrape_failure_count})",
    ]
    if _credentials_invalid:
        lines.append("⚠️ Paused — TRW credentials invalid")
    remaining = _cooldown_remaining(now)
    if remaining is not None and _rate_limit_until is not None:
        mins = int(remaining.total_seconds() // 60)
        lines.append(f"Cooldown: {mins} min remaining (until {_rate_limit_until:%H:%M UTC})")
    return lines


def _format_signal_section() -> list[str]:
    lines = ["📨 *Latest Signal*"]
    try:
        allocations = get_latest_allocations()
        ts = get_latest_message_timestamp()
        if not allocations:
            lines.append("none recorded")
            return lines
        if ts:
            lines.append(f"Posted: {ts}")
        longs, shorts = split_shorts(allocations)
        for symbol, pct in longs.items():
            lines.append(f"{symbol}: {pct}%")
        for symbol, pct in shorts.items():
            lines.append(f"{symbol}: {pct}% short ({_shorts_where()})")
    except Exception as err:
        lines.append(f"⚠️ unavailable ({err})")
    return lines


def _format_portfolio_section() -> list[str]:
    lines = ["💰 *Portfolio*"]
    try:
        total = portfolio.read_total()
        non_zero = {s: v for s, v in portfolio.holdings.items() if v > 0}
        for symbol, value in non_zero.items():
            lines.append(f"{symbol}: {value}")
        lines.append(f"Total: {fx.money(total)}")
    except Exception as err:
        lines.append(f"⚠️ unavailable ({err})")
    return lines


def _ping_hyperliquid() -> str:
    try:
        return "Hyperliquid: ✅" if hyperliquid_lists("BTC") else "Hyperliquid: ❌"
    except Exception as err:
        return f"Hyperliquid: ❌ ({err})"


def _format_connectivity_section() -> list[str]:
    return ["🔌 *Connectivity*", _ping_hyperliquid()]


def _format_trades_section() -> list[str]:
    lines = ["📜 *Recent Trades*"]
    try:
        trades = get_recent_trades(limit=5)
        if not trades:
            lines.append("none recorded")
            return lines
        for t in trades:
            ts = t["timestamp"].strftime("%Y-%m-%d %H:%M:%S")
            marker = " (dry)" if t["dry_run"] else ""
            at = DisplayRate(t.get("fx_currency"), t.get("fx_rate"))
            value = fx.money(t["usd_value"], at) if t["usd_value"] is not None else "—"
            side = f"{t['side']} short" if t.get("direction") == "short" else t["side"]
            lines.append(
                f"{ts} {side} {t['symbol']} {t['amount']:.6f} → {value} [{t['status']}]{marker}"
            )
    except Exception as err:
        # Rendering is inside the try so a schema that failed to migrate degrades
        # this section instead of taking the whole /info command down.
        lines.append(f"⚠️ unavailable ({err})")
    return lines


def _format_info() -> str:
    now = datetime.now(timezone.utc)
    sections = [
        _format_version_section(now),
        _format_poller_section(now),
        _format_signal_section(),
        _format_portfolio_section(),
        _format_connectivity_section(),
        _format_trades_section(),
    ]
    blocks = ["\n".join(section) for section in sections]
    return "\n\n".join(blocks)


PERFORMANCE_WINDOWS: list[tuple[str, timedelta | None]] = [
    ("24h", timedelta(hours=24)),
    ("7d", timedelta(days=7)),
    ("30d", timedelta(days=30)),
    ("all", None),
]
PERFORMANCE_WINDOW_KEYS = [label for label, _ in PERFORMANCE_WINDOWS]
PERFORMANCE_USAGE = "⚠️ Usage: /performance [" + "|".join(PERFORMANCE_WINDOW_KEYS) + "]"


def _format_performance_line(label: str, delta: timedelta | None, end_value: float, now: datetime) -> str:
    if delta is None:
        snap = get_earliest_snapshot()
    else:
        snap = get_snapshot_at_or_before(now - delta)
    if snap is None:
        return f"{label}: insufficient history"
    start_value = snap["total_value_usd"]
    # A NaN baseline would slip through `<= 0` and render as "-nan%".
    if math.isnan(start_value) or start_value <= 0:
        return f"{label}: insufficient history"
    pnl = end_value - start_value
    pct = pnl / start_value * 100
    emoji = "📈" if pnl >= 0 else "📉"
    sign = "+" if pnl >= 0 else "-"
    return f"{label}: {sign}{abs(pct):.2f}% {emoji}{_actual_window(delta, snap['timestamp'], now)}"


def _actual_window(delta: timedelta | None, start: datetime, now: datetime) -> str:
    """What a performance line really covers, when its label does not say: there is no
    snapshot from the time the bot was down, and the window then starts at the one before."""
    if delta is None:
        return f" (since {start:%Y-%m-%d})"
    covered = now - start
    return f" (over {_format_uptime(covered)})" if covered > delta * 1.1 else ""


def _format_performance(arg: str | None) -> str:
    if arg is not None and arg.lower() not in PERFORMANCE_WINDOW_KEYS:
        return PERFORMANCE_USAGE
    total = portfolio.read_total()
    now = datetime.now(timezone.utc)
    selected = (
        PERFORMANCE_WINDOWS
        if arg is None
        else [w for w in PERFORMANCE_WINDOWS if w[0] == arg.lower()]
    )
    lines = ["📊 *Portfolio Performance*", ""]
    lines.extend(_format_performance_line(label, delta, total, now) for label, delta in selected)
    return "\n".join(lines)


async def performance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    arg = context.args[0] if context.args else None
    try:
        message = await _on_account(_format_performance, arg)
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)
        return
    await _reply(update, message)


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        message = await _on_account(_format_info)
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)
        return
    await _reply(update, message)


async def _reply(update: Update, message: str, *, formatted: bool = True) -> None:
    text = format_message(message) if formatted else message
    await _send_with_retry(update.message.reply_text, text, parse_mode="Markdown")


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        message = await _on_account(portfolio.listener)
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)
        return
    await _send_with_retry(update.message.reply_text, message, parse_mode="Markdown")


async def get_targets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    targets = dict(portfolio.targets)  # the account thread may be changing them
    message = "🎯 *Current Targets*\n\n"
    for symbol, percent in targets.items():
        message += f"{symbol}: {percent}%\n"
    message += f"\nTotal: {sum(targets.values())}%"
    await _reply(update, message)


def _change_target(symbol: str, percent: float) -> None:
    portfolio.set_target(symbol, percent)
    write_json(TARGETS_FILE, portfolio.get_targets())


async def set_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        symbol = context.args[0].upper()
        percent = float(context.args[1])
        if not 0.0 <= percent <= 100.0:
            raise ValueError("Target percentage must be between 0 and 100.")
        await _on_account(_change_target, symbol, percent)
        await _reply(update, f"✅ Target for {symbol} set to {percent}%", formatted=False)
    except (IndexError, ValueError):
        await _send_with_retry(update.message.reply_text, "⚠️ Usage: /set_target SYMBOL PERCENT")


async def get_total(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        total = await _on_account(lambda: fx.money(portfolio.read_total()))
        await _reply(update, f"💰 *Total Portfolio Value*:\n\n{total}")
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)


CURRENCY_USAGE = "Usage: /currency CODE (e.g. /currency USD)"


async def currency(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await _reply(update, f"💱 Values are shown in {fx.current()}.\n{CURRENCY_USAGE}", formatted=False)
        return
    code = context.args[0].upper()
    try:
        # Off the event loop: a cold rate fetch and the settings write both block.
        rate = await asyncio.to_thread(fx.select, code)
    except fx.UnknownCurrency:
        await _reply(update, f"⚠️ Unknown currency {code}. {CURRENCY_USAGE}", formatted=False)
        return
    except fx.FxUnavailable as error:
        logger.warning("currency: no rate for %s: %s", code, error)
        await _reply(update, f"⚠️ Could not fetch the {code} rate — still showing {fx.current()}.",
                     formatted=False)
        return
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)
        return
    await _reply(update, f"✅ Values now shown in {code} (1 {fx.BASE} = {rate:.4f} {code}).",
                 formatted=False)


def _format_balance() -> str:
    # Every target is tracked, so tokens the signal dropped long ago read 0.
    lines = [f"{symbol}: {value}" for symbol, value in portfolio.read_holdings().items() if value]
    message = "💰 *Portfolio Balance*:\n\n" + "\n".join(lines)
    perps = portfolio.perp_lines()
    if perps:
        message += "\n\n📉 *Perps*:\n\n" + "\n".join(perps)
    return message


async def get_spot_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _reply(update, await _on_account(_format_balance))
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)


async def get_leverage_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        balances = await _on_account(portfolio.balance.get_leverage_balance)
        lines = [f"{symbol}: {value}" for symbol, value in balances.items()]
        await _reply(update, "📈 *Leverage Portfolio Balance*:\n\n" + "\n".join(lines))
    except Exception as error:
        logger.exception(COMMAND_FAILED_LOG, error)
        await _reply_error(update, GENERIC_ERROR_REPLY, error)


async def rebalance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    live = context.args and context.args[0].lower() == "live"
    if live:
        await _send_with_retry(
            update.message.reply_text,
            "⚠️ *LIVE MODE* — executing real trades on Hyperliquid...", parse_mode="Markdown"
        )
    try:
        result = await _on_account(portfolio.execute_rebalance, dry_run=not live)
    except Exception as error:
        logger.exception("rebalance failed: %s", error)
        # Past the LIVE notice, the user cannot tell from a generic error whether
        # orders went out before the failure.
        headline = LIVE_REBALANCE_ERROR_REPLY if live else GENERIC_ERROR_REPLY
        await _reply_error(update, headline, error)
        return
    await _reply(update, result)


def _allocations_match(a: dict | None, b: dict | None, tol: float = 0.01) -> bool:
    if a is None or b is None:
        return a is b
    keys = set(a) | set(b)
    return all(abs(a.get(k, 0.0) - b.get(k, 0.0)) <= tol for k in keys)


def _is_same_signal(allocations: dict, signal_time: str | None) -> bool:
    """True when this scrape shows the signal we already recorded.

    A scrape that cannot tell when the message was posted returns
    ``signal_time=None``. Demanding a timestamp match there would report the
    signal we already hold as new. With no timestamp to compare we cannot tell
    the two apart, so fall back to the allocations — re-applying identical
    allocations is a no-op rebalance either way.
    """
    if not _allocations_match(allocations, get_latest_allocations()):
        return False
    last_ts = get_latest_message_timestamp()
    if signal_time and last_ts:
        return signal_time == last_ts
    return True


def _parse_signal_time(value: str | None) -> tuple[datetime, bool] | None:
    """Parse a scraped signal timestamp into (posted-at, has time of day)."""
    if not value:
        return None
    for fmt, has_time in (("%Y-%m-%d %H:%M", True), ("%Y-%m-%d", False)):
        try:
            return datetime.strptime(value, fmt), has_time
        except ValueError:
            continue
    return None


def _is_older_signal(signal_time: str | None, last_ts: str | None) -> bool:
    """True when the scraped signal was posted before the one we already hold.

    A scrape of a page still showing old history returns an older signal with a
    real timestamp, and its allocations differ from ours, so it reads as new.
    TRW shows only a date for messages older than yesterday; when either side
    lacks a time of day, compare dates alone, so a same-day pair is never called
    older. A timestamp that doesn't parse can't be ordered and isn't either.
    """
    new, last = _parse_signal_time(signal_time), _parse_signal_time(last_ts)
    if new is None or last is None:
        return False
    if new[1] and last[1]:
        return new[0] < last[0]
    return new[0].date() < last[0].date()


def _shorts_where() -> str:
    """Where a signal's shorts end up."""
    if constants.SHORTS_ENABLED:
        return f"shorted on Hyperliquid, margined in {STABLE}"
    return f"held in {STABLE}"


def _apply_allocations(allocations: dict) -> None:
    """Point the targets at a signal's longs, holding each short's weight in STABLE.

    The spot rebalancer must never see a short as a target. The coin a signal
    shorts is still zeroed, so any of it held is sold rather than kept long. With
    shorts enabled, that STABLE is the Hyperliquid shorts' margin.
    """
    longs, shorts = split_shorts(allocations)
    for symbol in portfolio.targets:
        portfolio.targets[symbol] = 0.0
    portfolio.targets.update(longs)
    if shorts:
        held = sum(shorts.values())
        portfolio.targets[STABLE] = portfolio.targets.get(STABLE, 0.0) + held
        logger.info("Shorts %s take %.2f%% of the book: %s", ", ".join(shorts), held,
                    _shorts_where())
    write_json(TARGETS_FILE, portfolio.targets)


def _format_signal_message(allocations: dict, signal_time: str | None) -> str:
    longs, shorts = split_shorts(allocations)
    lines = ["✅ *Targets updated from RSPS Signal*"]
    if signal_time:
        lines.append(f"🕐 Signal posted: {signal_time}")
    lines.append("")
    for symbol, pct in longs.items():
        lines.append(f"{symbol}: {pct}%")
    if shorts:
        # Sent as Markdown by the poller: no underscores or asterisks in these lines.
        lines.append(f"\n🔻 Shorts, {_shorts_where()}:")
        for symbol, pct in shorts.items():
            lines.append(f"{symbol}: {pct}% short")
    lines.append(f"\nTotal: {sum(longs.values()) + sum(shorts.values())}%")
    return "\n".join(lines)


async def _post_signal_to_discord(bot: ExtBot, allocations: dict, signal_time: str | None) -> None:
    global _discord_status
    posted = await discord.post_signal(allocations, signal_time)
    stamp = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}"
    if posted:
        _discord_status = f"posted {stamp}"
        return
    _discord_status = f"failed {stamp}"
    if not CHAT_ID:
        return
    try:
        await _notify(bot, "⚠️ Couldn't post the new signal to Discord. Targets were still updated.")
    except Exception:
        logger.exception("Telegram notice of the Discord failure also failed")


def _announce_signal_to_discord(bot: ExtBot, allocations: dict, signal_time: str | None) -> None:
    """Post the signal to Discord in the background, so a slow or down webhook
    never delays the rebalance that follows."""
    if not constants.DISCORD_WEBHOOK_URL:
        return
    task = asyncio.create_task(_post_signal_to_discord(bot, dict(allocations), signal_time))
    _discord_tasks.add(task)
    task.add_done_callback(_discord_tasks.discard)


def _when_traded(context: ContextTypes.DEFAULT_TYPE) -> str:
    """What becomes of a signal that is still to be traded."""
    if _get_poll_jobs(context):
        return "🔁 Not traded yet: the next signal check does that, within 15 min."
    return "⏸️ Not traded: the puller is stopped. /rebalance live trades it."


async def fetch_signal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _credentials_invalid, _untraded_alerted
    now = datetime.now(timezone.utc)
    if _credentials_invalid:
        await _send_with_retry(
            update.message.reply_text,
            "🔐 TRW credentials are invalid — scrape paused. Update TRW_PASSWORD and restart the container."
        )
        return
    remaining = _cooldown_remaining(now)
    if remaining is not None:
        mins = int(remaining.total_seconds() // 60)
        await _send_with_retry(
            update.message.reply_text,
            f"⏳ TRW rate-limit cooldown active — {mins} min remaining. Try again later."
        )
        return

    await _send_with_retry(update.message.reply_text, "🔍 Fetching latest RSPS signal from TRW...")

    try:
        allocations, signal_time = await scrape_signal()
        nothing_new, owed = await _on_account(_take_in, allocations, signal_time)
    except TRWRateLimitError as error:
        duration = _set_rate_limit_cooldown(now, error)
        logger.warning("fetch_signal: %s — cooling down for %s min", error, int(duration.total_seconds() // 60))
        await _send_with_retry(
            update.message.reply_text,
            f"⏳ TRW rate-limited — scrape paused for {int(duration.total_seconds() // 60)} min."
        )
        return
    except TRWInvalidCredentialsError as error:
        _credentials_invalid = True
        logger.exception("fetch_signal: %s", error)
        await _send_with_retry(
            update.message.reply_text,
            "🔐 TRW rejected credentials. Scrape paused — update TRW_PASSWORD and restart the container."
        )
        return
    except Exception as error:
        logger.exception("Failed to fetch signal: %s", error)
        await _reply_error(update, FETCH_SIGNAL_ERROR_REPLY, error)
        return

    if nothing_new:
        note = f"\n{_when_traded(context)}" if owed else ""
        await _reply(update, f"ℹ️ Nothing new: {nothing_new}.{note}", formatted=False)
        return

    _untraded_alerted = False
    _announce_signal_to_discord(context.bot, allocations, signal_time)
    await _reply(update, f"{_format_signal_message(allocations, signal_time)}\n\n{_when_traded(context)}")


SCRAPE_FAILURE_ALERT_THRESHOLD = 3
RATE_LIMIT_COOLDOWN = timedelta(minutes=40)
_scrape_failure_count = 0
_rate_limit_until: datetime | None = None
_credentials_invalid: bool = False
# Whether the chat already knows that the pending signal could not be traded.
_untraded_alerted: bool = False


def _cooldown_remaining(now: datetime) -> timedelta | None:
    if _rate_limit_until and now < _rate_limit_until:
        return _rate_limit_until - now
    return None


def _set_rate_limit_cooldown(now: datetime, error: TRWRateLimitError) -> timedelta:
    """Set _rate_limit_until to retry-after + 1 min (or default 40 min if no hint). Returns duration."""
    global _rate_limit_until
    default_minutes = int(RATE_LIMIT_COOLDOWN.total_seconds() // 60)
    if error.retry_after_minutes is not None:
        minutes = error.retry_after_minutes + 1
    else:
        minutes = default_minutes
    duration = timedelta(minutes=minutes)
    _rate_limit_until = now + duration
    return duration


def _why_not_new(allocations: dict, signal_time: str | None) -> str | None:
    """Why a scraped signal isn't applied, or None for a new one."""
    if not allocations:
        return "no allocations parsed"
    if _is_same_signal(allocations, signal_time):
        logger.info("poll_signal: signal unchanged (timestamp %s)", signal_time)
        return f"unchanged (timestamp {signal_time})"
    last_ts = get_latest_message_timestamp()
    if _is_older_signal(signal_time, last_ts):
        logger.warning("poll_signal: scraped signal (%s) is older than current (%s) — ignoring", signal_time, last_ts)
        return f"ignored older signal ({signal_time}, the current one is from {last_ts})"
    return None


def _take_in(allocations: dict, signal_time: str | None) -> tuple[str | None, bool]:
    """Store a scraped signal and point the targets at it, unless it is not a new one.

    Returns why it is not new, or None, and whether the book has to be traded. It is stored
    as pending, or the next check would find it there and never trade it.
    """
    # A signal that an earlier poll could not trade is still owed, whatever this one shows.
    owed = signal_is_pending()
    skip_status = _why_not_new(allocations, signal_time)
    if skip_status:
        if owed:
            # The targets file is older than the signal if the bot stopped between the two.
            _apply_allocations(get_latest_allocations())
        return skip_status, owed

    # A changed signal is traded however small the change: a whole position can be smaller
    # than the drift threshold, which only decides on a signal that repeats the last one.
    must_trade = owed or not _allocations_match(allocations, get_latest_allocations())
    record_signal(allocations, message_timestamp=signal_time, pending=True)
    _apply_allocations(allocations)
    return None, must_trade


async def _poll_failed(context: ContextTypes.DEFAULT_TYPE, error: Exception) -> None:
    """Count a check that failed, on TRW or the database, and tell the chat of the third in a row."""
    global _scrape_failure_count, _poll_failure_count, _last_poll_status
    _scrape_failure_count += 1
    _poll_failure_count += 1
    _last_poll_status = f"check failed: {type(error).__name__}"
    logger.error("poll_signal failed (%d consecutive): %s", _scrape_failure_count, error, exc_info=error)
    if _scrape_failure_count == SCRAPE_FAILURE_ALERT_THRESHOLD:
        await _notify(
            context.bot,
            format_error_reply(
                f"⚠️ Signal checks are failing — {_scrape_failure_count} in a row.\n"
                "No new signal is traded until one works. The bot tries again every 15 min.",
                error,
            ),
            parse_mode="HTML",
        )


async def _clear_scrape_failures(context: ContextTypes.DEFAULT_TYPE) -> None:
    """End a failure streak after a good check, telling the chat if it had been alerted."""
    global _scrape_failure_count
    failures, _scrape_failure_count = _scrape_failure_count, 0
    if failures >= SCRAPE_FAILURE_ALERT_THRESHOLD:
        await _notify(context.bot, f"✅ Signal checks work again, after {failures} failures.")


async def poll_signal(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Scheduled job: check TRW for a new signal; if found, update targets and live-rebalance."""
    global _last_poll_time, _last_poll_status, _poll_success_count, _poll_failure_count, _credentials_invalid, _untraded_alerted

    _last_poll_time = datetime.now(timezone.utc)

    if not CHAT_ID:
        logger.warning("CHAT_ID not set — poll_signal cannot send notifications")
        _last_poll_status = "skipped (no CHAT_ID)"
        return

    if _credentials_invalid:
        logger.info("poll_signal: credentials invalid, skipping")
        _last_poll_status = "paused (invalid credentials)"
        return

    remaining = _cooldown_remaining(_last_poll_time)
    if remaining is not None:
        mins = int(remaining.total_seconds() // 60)
        logger.info("poll_signal: in rate-limit cooldown (%d min remaining), skipping", mins)
        _last_poll_status = f"rate-limit cooldown ({mins} min remaining)"
        return

    try:
        allocations, signal_time = await scrape_signal()
        skip_status, must_trade = await _on_account(_take_in, allocations, signal_time)
    except TRWRateLimitError as error:
        duration = _set_rate_limit_cooldown(_last_poll_time, error)
        _poll_failure_count += 1
        _last_poll_status = f"rate-limited; cooldown until {_rate_limit_until:%H:%M UTC}"
        logger.warning("poll_signal: %s — cooling down until %s", error, _rate_limit_until)
        await _notify(
            context.bot,
            f"⏳ *TRW rate-limited* — pausing scrape for {int(duration.total_seconds() // 60)} min.",
        )
        return
    except TRWInvalidCredentialsError as error:
        _credentials_invalid = True
        _poll_failure_count += 1
        _last_poll_status = "paused (invalid credentials)"
        logger.exception("poll_signal: %s — pausing scrape until restart", error)
        await _notify(
            context.bot,
            "🔐 *TRW rejected credentials* — scrape paused.\nUpdate `TRW_PASSWORD` and restart the container.",
        )
        return
    except Exception as error:
        await _poll_failed(context, error)
        return

    await _clear_scrape_failures(context)
    _poll_success_count += 1

    if skip_status and not must_trade:
        _last_poll_status = skip_status
        return
    if skip_status:
        logger.info("poll_signal: trading the pending signal (this check: %s)", skip_status)
        _last_poll_status = "pending signal traded"
    else:
        logger.info("poll_signal: new signal detected (timestamp %s), applied and rebalancing", signal_time)
        _last_poll_status = "new signal detected"
        _untraded_alerted = False
        _announce_signal_to_discord(context.bot, allocations, signal_time)
        await _notify(
            context.bot,
            f"🆕 *New RSPS Signal detected*\n\n{_format_signal_message(allocations, signal_time)}",
        )

    await _trade_pending_signal(context, must_trade)


def _still_pending() -> bool:
    """Whether the newest signal is still to be traded. When the database can't say, it is:
    the mark could not have been cleared either."""
    try:
        return signal_is_pending()
    except Exception as err:
        logger.exception("Could not read whether the signal is traded: %s", err)
        return True


def _follow_signal(must_trade: bool) -> tuple[str, bool]:
    """Bring the book to the targets. Returns what to say, and whether the signal is still pending."""
    global _last_poll_status
    check_summary = portfolio.listener()
    if portfolio.send_rebalance or must_trade:
        text = format_message(portfolio.execute_rebalance(dry_run=False))
    else:
        mark_signal_traded()
        _last_poll_status = "new signal applied (within drift threshold)"
        text = f"✅ Allocations within 3% drift — skipping rebalance.\n\n{check_summary}"
    return text, _still_pending()


async def _trade_pending_signal(context: ContextTypes.DEFAULT_TYPE, must_trade: bool) -> None:
    """Bring the book to the newest signal and report it.

    Until that works the signal stays pending and every poll tries it again. Only the
    first failure goes to the chat.
    """
    global _last_poll_status, _untraded_alerted

    parse_mode = "Markdown"
    try:
        text, pending = await _on_account(_follow_signal, must_trade)
    except Exception as error:
        logger.exception("poll_signal rebalance failed: %s", error)
        text, parse_mode = format_error_reply(AUTO_REBALANCE_ERROR_REPLY, error), "HTML"
        pending = True

    if pending:
        _last_poll_status = "signal not traded yet, trying again at every poll"
        if _untraded_alerted:
            logger.warning("poll_signal: the signal is still not traded")
            return
        text += UNTRADED_SIGNAL_NOTE
    await _notify(context.bot, text, parse_mode=parse_mode)
    _untraded_alerted = pending
