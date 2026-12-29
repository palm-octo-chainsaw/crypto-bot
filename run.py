import asyncio

from telegram.ext import ApplicationBuilder, CommandHandler

from constants import BOT_TOKEN, CHAT_ID, ALLOWED_USER_IDS
from utils.access import build_command_filter
from utils.command_handlers import (
    post_init, post_stop, check, set_target,
    get_targets, get_total, currency, get_spot_balance,
    get_leverage_balance, rebalance, fetch_signal, poll_signal, status, info,
    performance, puller, error_handler, heartbeat,
    SIGNAL_POLL_INTERVAL_SECONDS, SIGNAL_POLL_JOB_NAME,
    HEARTBEAT_INTERVAL_SECONDS, HEARTBEAT_JOB_NAME,
)


if __name__ == "__main__":
    from data.database import init_db
    init_db()

    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).post_stop(post_stop).build()
    allowed = build_command_filter(CHAT_ID, ALLOWED_USER_IDS)

    app.add_handler(CommandHandler("check", check, filters=allowed))
    app.add_handler(CommandHandler("balance", get_spot_balance, filters=allowed))
    app.add_handler(CommandHandler("leverage", get_leverage_balance, filters=allowed))
    app.add_handler(CommandHandler("get_targets", get_targets, filters=allowed))
    app.add_handler(CommandHandler("set_target", set_target, filters=allowed))
    app.add_handler(CommandHandler("total", get_total, filters=allowed))
    app.add_handler(CommandHandler("currency", currency, filters=allowed))
    app.add_handler(CommandHandler("rebalance", rebalance, filters=allowed))
    app.add_handler(CommandHandler("fetch_signal", fetch_signal, filters=allowed))
    app.add_handler(CommandHandler("status", status, filters=allowed))
    app.add_handler(CommandHandler("info", info, filters=allowed))
    app.add_handler(CommandHandler("performance", performance, filters=allowed))
    app.add_handler(CommandHandler("puller", puller, filters=allowed))

    app.add_error_handler(error_handler)

    app.job_queue.run_repeating(
        poll_signal, interval=SIGNAL_POLL_INTERVAL_SECONDS, first=SIGNAL_POLL_INTERVAL_SECONDS, name=SIGNAL_POLL_JOB_NAME
    )

    # Runs on the same event loop the handlers use, so the file only stays fresh
    # while that loop is actually processing work.
    app.job_queue.run_repeating(
        heartbeat, interval=HEARTBEAT_INTERVAL_SECONDS, first=0, name=HEARTBEAT_JOB_NAME
    )

    # run_polling() takes the thread's event loop, and since Python 3.14 there is none
    # until someone sets it.
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling()
