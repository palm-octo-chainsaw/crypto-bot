"""Work on the account runs in one thread of its own: the bot keeps answering, and no two jobs overlap."""
import asyncio
import threading
import time

import pytest

from utils import command_handlers as ch


@pytest.mark.asyncio
async def test_the_bot_answers_while_a_signal_is_traded(monkeypatch, fake_context, fake_update):
    started, finish = threading.Event(), threading.Event()

    def slow_rebalance(dry_run):
        started.set()
        finish.wait(5)
        return "traded"
    monkeypatch.setattr(ch.portfolio, "listener", lambda: "check summary")
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", slow_rebalance)
    trade = asyncio.create_task(ch._trade_pending_signal(fake_context, must_trade=True))
    assert await asyncio.to_thread(started.wait, 5)

    await ch.status(fake_update, fake_context)

    assert "Poller Status" in fake_update.message.replies[0]
    assert not trade.done()
    finish.set()
    await trade
    assert "traded" in fake_context.bot.sent[0]


@pytest.mark.asyncio
async def test_account_jobs_run_one_at_a_time_in_order():
    """Two rebalances at once would both buy what is missing."""
    running, done = [], []

    def job(name):
        running.append(name)
        time.sleep(0.01)
        done.append((name, len(running)))
        running.remove(name)

    await asyncio.gather(*(ch._on_account(job, name) for name in "abcd"))

    assert done == [("a", 1), ("b", 1), ("c", 1), ("d", 1)]


@pytest.mark.asyncio
async def test_a_failing_account_job_raises_and_frees_the_thread():
    def broken():
        raise RuntimeError("hyperliquid down")
    with pytest.raises(RuntimeError, match="hyperliquid down"):
        await ch._on_account(broken)

    assert ch._account_busy_since is None
    assert await ch._on_account(lambda: "next") == "next"
