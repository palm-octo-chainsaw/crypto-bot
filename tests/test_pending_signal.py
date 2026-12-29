"""A signal the poller could not trade stays pending, and every poll tries it again until it works."""
from unittest.mock import MagicMock

import pytest
from telegram.error import NetworkError

import portfolio as pf
from data.balance import Balance
from utils import command_handlers as ch

SIGNAL = {"BTC": 70.0, "USDC": 30.0}
REFUSAL = "⚠️ Hyperliquid balance fetch failed — refusing to trade on incomplete holdings."


@pytest.fixture
def stored(monkeypatch):
    """The newest row of the signals table. TRW already shows SIGNAL, which is newer."""
    row = {"allocations": {"USDC": 100.0}, "time": "2026-12-28 10:00", "pending": False}

    async def scrape():
        return dict(SIGNAL), "2026-12-29 10:00"

    def record(allocations, message_timestamp=None, pending=False):
        row.update(allocations=allocations, time=message_timestamp, pending=pending)

    monkeypatch.setattr(ch, "scrape_signal", scrape)
    monkeypatch.setattr(ch, "record_signal", record)
    monkeypatch.setattr(ch, "_apply_allocations", lambda allocations: None)
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: row["allocations"])
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: row["time"])
    monkeypatch.setattr(ch, "signal_is_pending", lambda: row["pending"])
    monkeypatch.setattr(ch, "mark_signal_traded", lambda: row.update(pending=False))
    return row


@pytest.fixture
def book(monkeypatch, stored):
    """A portfolio off its targets, whose live rebalance works."""
    def trade(dry_run):
        stored["pending"] = False
        return "rebalance result"

    fake = MagicMock(send_rebalance=True, placed=False, unfinished=False)
    fake.listener.return_value = "check summary"
    fake.execute_rebalance.side_effect = trade
    monkeypatch.setattr(ch, "portfolio", fake)
    return fake


@pytest.mark.asyncio
async def test_a_signal_is_traded_by_the_next_poll_when_the_first_cannot_read_prices(book, stored, fake_context):
    book.listener.side_effect = [RuntimeError("prices down"), "check summary"]

    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_not_called()
    assert stored["pending"]
    assert "not fully traded yet" in ch._last_poll_status
    announcement, alert = fake_context.bot.sent
    assert "New RSPS Signal" in announcement
    assert "Auto-rebalance failed" in alert
    assert "tries again" in alert

    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_called_once_with(dry_run=False)
    assert "rebalance result" in fake_context.bot.sent[2]
    assert ch._last_poll_status == "pending signal traded"

    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_called_once()
    assert len(fake_context.bot.sent) == 3
    assert "unchanged" in ch._last_poll_status


@pytest.mark.asyncio
async def test_a_refused_rebalance_is_tried_again_but_reported_once(book, stored, fake_context):
    trade = book.execute_rebalance.side_effect
    book.execute_rebalance.side_effect = lambda dry_run: REFUSAL
    for _ in range(3):
        await ch.poll_signal(fake_context)

    assert book.execute_rebalance.call_count == 3
    assert [REFUSAL in text for text in fake_context.bot.sent] == [False, True]

    book.execute_rebalance.side_effect = trade
    await ch.poll_signal(fake_context)

    assert "rebalance result" in fake_context.bot.sent[-1]


@pytest.mark.asyncio
async def test_what_failed_is_finished_alone_and_every_trade_is_reported(book, stored, fake_context):
    """The first try and one more fail in part, a third trades nothing, and the fourth does the rest."""
    def attempt(placed, pending, reply):
        def trade(**kwargs):
            book.placed, book.unfinished, stored["pending"] = placed, pending, pending
            return reply
        return trade
    book.execute_rebalance.side_effect = attempt(True, True, "BTC filled, ETH and SOL failed")
    tries = iter([attempt(False, True, "ETH and SOL failed"), attempt(True, True, "ETH filled, SOL failed"),
                  attempt(True, False, "SOL filled")])
    book.finish_rebalance.side_effect = lambda: next(tries)()
    statuses = []
    for _ in range(5):
        await ch.poll_signal(fake_context)
        statuses.append(ch._last_poll_status)

    book.execute_rebalance.assert_called_once_with(dry_run=False)
    assert book.finish_rebalance.call_count == 3
    _, first, second, last = fake_context.bot.sent
    assert "ETH and SOL failed" in first
    assert "tries again" in first
    assert "ETH filled, SOL failed" in second
    assert "tries again" in second
    assert "SOL filled" in last
    assert "tries again" not in last
    assert statuses[:4] == ["signal not fully traded yet, trying again at every poll"] * 3 + ["pending signal traded"]
    assert "unchanged" in statuses[4]


@pytest.mark.asyncio
async def test_a_new_signal_is_traded_in_full_though_the_last_was_never_finished(book, stored, fake_context, fake_update):
    """Finishing leaves alone what is almost right, which a small change of the signal is, too."""
    book.unfinished = True

    await ch.fetch_signal(fake_update, fake_context)
    await ch.poll_signal(fake_context)

    book.finish_rebalance.assert_not_called()
    book.execute_rebalance.assert_called_once_with(dry_run=False)


@pytest.mark.asyncio
async def test_the_next_signal_is_reported_again_when_it_fails_too(book, stored, fake_context, monkeypatch):
    book.execute_rebalance.side_effect = lambda dry_run: REFUSAL
    await ch.poll_signal(fake_context)

    async def scrape():
        return {"ETH": 50.0, "USDC": 50.0}, "2026-12-30 10:00"
    monkeypatch.setattr(ch, "scrape_signal", scrape)
    await ch.poll_signal(fake_context)

    assert [REFUSAL in text for text in fake_context.bot.sent] == [False, True, False, True]


@pytest.mark.asyncio
async def test_a_signal_is_traded_and_reported_late_while_telegram_is_down(book, stored, fake_context, monkeypatch):
    async def down(**kwargs):
        raise NetworkError("telegram down")
    monkeypatch.setattr(ch, "SEND_RETRY_BASE_DELAY_SECONDS", 0)
    send, fake_context.bot.send_message = fake_context.bot.send_message, down

    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_called_once_with(dry_run=False)
    fake_context.bot.send_message = send
    await ch._deliver_outbox(fake_context.bot)
    announcement, result = fake_context.bot.sent
    assert "New RSPS Signal" in announcement
    assert "rebalance result" in result


@pytest.mark.asyncio
async def test_a_signal_first_seen_by_fetch_signal_is_traded_by_the_next_check(book, stored, fake_context, fake_update):
    await ch.fetch_signal(fake_update, fake_context)
    await ch.fetch_signal(fake_update, fake_context)
    book.execute_rebalance.assert_not_called()
    assert "Nothing new" in fake_update.message.replies[-1]
    assert "Not traded" in fake_update.message.replies[-1]

    await ch.poll_signal(fake_context)
    await ch.fetch_signal(fake_update, fake_context)

    book.execute_rebalance.assert_called_once_with(dry_run=False)
    assert "Not traded" not in fake_update.message.replies[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("shown, posted", [(SIGNAL, "2026-12-29 10:00"), ({"ETH": 100.0}, "2026-12-01 10:00")])
async def test_a_retry_points_the_targets_at_the_pending_signal(
        book, stored, fake_context, monkeypatch, shown, posted):
    """They are older than it when the bot stopped between storing one and the other."""
    async def scrape():
        return dict(shown), posted
    applied = []
    monkeypatch.setattr(ch, "scrape_signal", scrape)
    monkeypatch.setattr(ch, "_apply_allocations", applied.append)
    stored.update(allocations=dict(SIGNAL), time="2026-12-29 10:00", pending=True)

    await ch.poll_signal(fake_context)

    assert applied == [SIGNAL]
    book.execute_rebalance.assert_called_once_with(dry_run=False)


@pytest.mark.asyncio
async def test_a_retry_trades_what_the_drift_check_cannot_see(book, stored, fake_context):
    """What a failed poll left undone can be smaller than the threshold."""
    stored.update(allocations=dict(SIGNAL), time="2026-12-29 10:00", pending=True)
    book.send_rebalance = False

    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_called_once_with(dry_run=False)


@pytest.mark.asyncio
async def test_a_repeated_signal_within_the_threshold_is_settled_without_a_trade(book, stored, fake_context):
    stored["allocations"] = dict(SIGNAL)
    book.send_rebalance = False

    await ch.poll_signal(fake_context)
    await ch.poll_signal(fake_context)

    book.execute_rebalance.assert_not_called()
    assert not stored["pending"]
    assert "within 3% drift" in fake_context.bot.sent[-1]


# --- what settles a signal ---------------------------------------------------

@pytest.fixture
def rebalancer(monkeypatch):
    """A Portfolio that can trade; `trades` and `notice` are what Hyperliquid made of it."""
    settled = []
    monkeypatch.setattr(pf, "mark_signal_traded", lambda: settled.append(True))
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.holdings, p.targets, p.settled = {"USDC": 100.0}, {"USDC": 100.0}, settled
    p.trades, p.notice, p.refusal = [], None, None
    p._refusal = lambda: p.refusal
    p.fetch_live_data = lambda: ({"USDC": 1.0}, {"USDC": 100.0}, 100.0)
    p._untracked_notice = lambda: None
    p._persist_trades = lambda results, prices: None
    p._execute_hyperliquid = lambda *args: (p.trades, p.notice)
    return p


FILLED = {"symbol": "BTC/USDC", "side": "buy", "amount": 1.0, "id": "1"}
FAILED = {"symbol": "ETH/USDC", "side": "buy", "amount": 1.0, "error": "rejected"}


@pytest.mark.parametrize("trades, notice, settles", [
    ([], None, True),
    ([FILLED], None, True),
    ([FILLED, FAILED], None, False),
    ([{**FILLED, "wanted": 2.0}], None, False),
    ([FAILED], None, False),
    ([FAILED], "⚠️ Failed to reach Hyperliquid", False),
    ([FILLED], "⚠️ Could not read the latest signal", False),
])
def test_a_live_rebalance_settles_the_signal_once_it_went_through(rebalancer, trades, notice, settles):
    rebalancer.trades, rebalancer.notice = trades, notice

    rebalancer.execute_rebalance(dry_run=False)

    assert rebalancer.settled == [True] * settles


@pytest.mark.asyncio
async def test_trades_are_reported_when_the_database_fails_after_them(
        rebalancer, stored, fake_context, monkeypatch):
    answers = iter([False])  # it still answers when the signal comes in
    monkeypatch.setattr(ch, "signal_is_pending", lambda: next(answers))
    monkeypatch.setattr(pf, "mark_signal_traded", MagicMock(side_effect=RuntimeError("database down")))
    rebalancer.trades, rebalancer.send_rebalance = [FILLED], True
    rebalancer.listener = lambda: "check summary"
    monkeypatch.setattr(ch, "portfolio", rebalancer)

    await ch.poll_signal(fake_context)

    assert "✅ BUY `1.0` BTC/USDC" in fake_context.bot.sent[-1]
    assert "missing from the history" in fake_context.bot.sent[-1]


def test_a_refusal_or_a_dry_run_settles_nothing(rebalancer):
    rebalancer.execute_rebalance(dry_run=True)
    rebalancer.refusal = REFUSAL
    rebalancer.execute_rebalance(dry_run=False)

    assert rebalancer.settled == []


def test_a_failed_read_asks_for_a_rebalance_instead_of_crashing(monkeypatch):
    """Everything reads 0.0 then. The rebalance itself refuses, which keeps the signal pending."""
    snapshots = []
    monkeypatch.setattr(pf, "record_snapshot", lambda **row: snapshots.append(row))
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 1)
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.balance, p.summary = Balance(), pf.Summary()
    p.balance._degraded = True
    p.holdings, p.targets = {"BTC": 0.0, "USDC": 0.0}, {"BTC": 2.0, "USDC": 2.0}
    p.update_portfolio = lambda: None
    p.fetch_live_data = lambda: ({"BTC": 100.0, "USDC": 1.0}, {"BTC": 0.0, "USDC": 0.0}, 0.0)
    p.evaluate_shorts = lambda total_value: None

    assert "Hyperliquid balance fetch failed" in p.listener()
    assert p.send_rebalance
    assert snapshots[0]["partial"]
