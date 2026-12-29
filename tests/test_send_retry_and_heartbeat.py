"""Tests for Telegram send retries, the liveness heartbeat, and the error handler."""
import time
from datetime import datetime, timedelta, timezone

import pytest
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import ApplicationHandlerStop

from portfolio import AccountUnreadable
from utils import command_handlers as ch


@pytest.fixture(autouse=True)
def no_backoff_sleep(monkeypatch):
    async def instant(_seconds):
        return None
    monkeypatch.setattr(ch.asyncio, "sleep", instant)


@pytest.mark.asyncio
async def test_send_retries_until_it_succeeds():
    attempts = []

    async def flaky(text):
        attempts.append(text)
        if len(attempts) < 3:
            raise NetworkError("httpx.ConnectError: [Errno -3] Temporary failure in name resolution")
        return "sent"

    assert await ch._send_with_retry(flaky, "hello") == "sent"
    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_send_gives_up_after_configured_attempts():
    attempts = []

    async def always_failing(text):
        attempts.append(text)
        raise NetworkError("name resolution failed")

    with pytest.raises(NetworkError):
        await ch._send_with_retry(always_failing, "hello")
    assert len(attempts) == ch.SEND_ATTEMPTS


@pytest.mark.asyncio
async def test_bad_request_is_not_retried():
    """BadRequest subclasses NetworkError, but resending the same bad message
    fails the same way — retrying only delays the error."""
    attempts = []

    async def bad_markdown(text):
        attempts.append(text)
        raise BadRequest("Can't parse entities")

    with pytest.raises(BadRequest):
        await ch._send_with_retry(bad_markdown, "*unclosed")
    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_heartbeat_writes_current_timestamp(tmp_path, monkeypatch, fake_context):
    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(ch, "HEARTBEAT_FILE", str(beat))

    await ch.heartbeat(fake_context)

    assert abs(int(beat.read_text()) - int(time.time())) < 5


@pytest.mark.asyncio
async def test_heartbeat_survives_unwritable_path(tmp_path, monkeypatch, fake_context):
    monkeypatch.setattr(ch, "HEARTBEAT_FILE", str(tmp_path / "missing-dir" / "heartbeat"))

    await ch.heartbeat(fake_context)  # must not raise into the job queue


class FlakyBot:
    """Raises `failure` while it is set."""
    def __init__(self, failure=None):
        self.failure = failure
        self.sent = []

    async def send_message(self, chat_id, text, parse_mode=None):
        if self.failure:
            raise self.failure
        self.sent.append(text)


@pytest.mark.asyncio
async def test_messages_wait_for_telegram_and_go_out_in_order():
    bot = FlakyBot(NetworkError("name resolution failed"))
    await ch._notify(bot, "first")
    await ch._deliver_outbox(bot)
    bot.failure = None
    await ch._notify(bot, "second")
    assert bot.sent == [], "the second must not overtake the first"

    await ch._deliver_outbox(bot)
    await ch._notify(bot, "third")

    assert [text.splitlines()[-1] for text in bot.sent] == ["first", "second", "third"]
    assert ["Sent late" in text for text in bot.sent] == [True, True, False]


@pytest.mark.asyncio
async def test_a_late_message_telegram_refuses_does_not_hold_up_the_rest():
    bot = FlakyBot(NetworkError("name resolution failed"))
    await ch._notify(bot, "*unclosed")
    await ch._notify(bot, "fine")
    bot.failure = BadRequest("can't parse entities")
    send = bot.send_message

    async def refuse_once(**kwargs):
        try:
            await send(**kwargs)
        finally:
            bot.failure = None
    bot.send_message = refuse_once

    await ch._deliver_outbox(bot)

    assert ch._outbox == []
    assert [text.splitlines()[-1] for text in bot.sent] == ["fine"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, NetworkError("name resolution failed")])
async def test_a_command_sent_while_the_bot_was_down_is_not_run(fake_context, fake_update, failure):
    fake_update.message.failure = failure
    fake_update.message.text = "/rebalance live"
    fake_update.message.date = datetime.now(timezone.utc) - timedelta(minutes=9)

    with pytest.raises(ApplicationHandlerStop):
        await ch.drop_late_command(fake_update, fake_context)

    if not failure:
        [reply] = fake_update.message.replies
        assert "/rebalance live was not run: it was sent 9m ago" in reply


@pytest.mark.asyncio
async def test_a_fresh_command_is_run(fake_context, fake_update):
    fake_update.message.date = datetime.now(timezone.utc) - timedelta(seconds=40)

    await ch.drop_late_command(fake_update, fake_context)  # raises when it stops the command

    assert fake_update.message.replies == []


@pytest.mark.asyncio
async def test_an_hour_without_a_snapshot_is_skipped(monkeypatch, fake_context):
    def unreadable():
        raise AccountUnreadable("Hyperliquid could not be read")
    monkeypatch.setattr(ch.portfolio, "snapshot", unreadable)

    await ch.hourly_snapshot(fake_context)  # must not raise into the job queue


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_for, stamped", [(None, True), (60, True), (ch.ACCOUNT_STUCK_SECONDS + 1, False)])
async def test_a_hanging_account_thread_ends_the_heartbeat(monkeypatch, fake_context, busy_for, stamped):
    """The loop runs on without it, but nothing would be traded until the pod restarts."""
    stamps = []
    monkeypatch.setattr(ch, "_write_heartbeat", lambda: stamps.append(1))
    monkeypatch.setattr(ch, "_account_busy_since", busy_for and time.monotonic() - busy_for)

    await ch.heartbeat(fake_context)

    assert bool(stamps) is stamped


@pytest.mark.asyncio
async def test_error_handler_tells_the_chat(fake_context, fake_update):
    fake_context.error = ValueError("boom")

    await ch.error_handler(fake_update, fake_context)

    assert len(fake_update.message.replies) == 1
    assert fake_update.message.replies[0].startswith(ch.GENERIC_ERROR_REPLY)
    assert "ValueError: boom" in fake_update.message.replies[0]


@pytest.mark.asyncio
async def test_error_handler_stays_quiet_on_network_errors(fake_context, fake_update):
    """The reply would travel the same broken path the failed call just did."""
    fake_context.error = TimedOut()

    await ch.error_handler(fake_update, fake_context)

    assert fake_update.message.replies == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error, traceback", [
    (NetworkError("name resolution failed"), False), (BadRequest("can't parse entities"), True)])
async def test_an_outage_of_telegram_is_one_line_in_the_log(fake_context, caplog, error, traceback):
    """Polling reports every failed try here: 2379 tracebacks since September."""
    fake_context.error = error

    await ch.error_handler(None, fake_context)

    [record] = caplog.records
    assert bool(record.exc_info) is traceback


@pytest.mark.asyncio
async def test_error_handler_handles_update_without_message(fake_context):
    fake_context.error = ValueError("boom")

    await ch.error_handler(object(), fake_context)  # nothing to reply to


@pytest.mark.asyncio
async def test_error_handler_swallows_a_failed_notice(fake_context, fake_update):
    fake_update.message.failure = BadRequest("chat not found")
    fake_context.error = ValueError("boom")

    await ch.error_handler(fake_update, fake_context)
