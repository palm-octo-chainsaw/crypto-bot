"""Tests for signal-edit detection: same timestamp + different allocations should re-apply."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils import command_handlers as ch


def _make_update():
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    return update


def test_allocations_match_identical():
    assert ch._allocations_match({"BTC": 50.0, "ETH": 50.0}, {"BTC": 50.0, "ETH": 50.0})


def test_allocations_match_within_tolerance():
    assert ch._allocations_match({"BTC": 50.0}, {"BTC": 50.005})


def test_allocations_differ_when_value_changes():
    assert not ch._allocations_match(
        {"BTC": 50.0, "ETH": 33.3, "USDC": 16.7},
        {"BTC": 66.6, "ETH": 33.3, "USDC": 0.0},
    )


def test_allocations_match_treats_missing_key_as_zero():
    assert ch._allocations_match({"BTC": 100.0}, {"BTC": 100.0, "ETH": 0.0})


def test_allocations_differ_when_new_nonzero_key_appears():
    assert not ch._allocations_match({"BTC": 100.0}, {"BTC": 50.0, "ETH": 50.0})


def test_allocations_match_none_handling():
    assert ch._allocations_match(None, None)
    assert not ch._allocations_match(None, {"BTC": 100.0})
    assert not ch._allocations_match({"BTC": 100.0}, None)


@pytest.mark.asyncio
async def test_poll_signal_reapplies_on_edited_signal(monkeypatch, fake_context):
    """Same timestamp + changed allocations → treat as new signal."""
    new_allocs = {"BTC": 66.6, "ETH": 33.3, "USDC": 0.0}
    old_allocs = {"BTC": 50.0, "ETH": 33.3, "USDC": 16.7}
    timestamp = "2026-04-30 00:10"

    async def fake_scrape():
        return new_allocs, timestamp
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: timestamp)
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: old_allocs)

    recorded = {}
    monkeypatch.setattr(ch, "record_signal", lambda allocs, message_timestamp=None, pending=False: recorded.update(allocs=allocs, ts=message_timestamp) or 1)

    applied = {}
    monkeypatch.setattr(ch, "_apply_allocations", lambda allocs: applied.update(allocs=allocs))

    def fake_listener():
        ch.portfolio.send_rebalance = True
        return "drift summary"
    monkeypatch.setattr(ch.portfolio, "listener", fake_listener)

    rebalanced = {"called": False}
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", lambda dry_run=False: rebalanced.update(called=True) or "ok")

    await ch.poll_signal(fake_context)

    assert recorded.get("allocs") == new_allocs
    assert applied.get("allocs") == new_allocs
    assert rebalanced["called"] is True


@pytest.mark.asyncio
async def test_poll_signal_skips_when_unchanged(monkeypatch, fake_context):
    """Same timestamp + same allocations → no re-apply."""
    allocs = {"BTC": 50.0, "ETH": 33.3, "USDC": 16.7}
    timestamp = "2026-04-30 00:10"

    async def fake_scrape():
        return allocs, timestamp
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: timestamp)
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: dict(allocs))

    def boom(*a, **kw):
        raise AssertionError("should not be called when allocations unchanged")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", boom)

    await ch.poll_signal(fake_context)

    assert "unchanged" in ch._last_poll_status


@pytest.mark.asyncio
async def test_poll_signal_skips_when_scrape_has_no_timestamp(monkeypatch, fake_context):
    """Page-body fallback returns no timestamp → same allocations still count as unchanged."""
    allocs = {"ETH": 83.3, "USDC": 16.7}

    async def fake_scrape():
        return allocs, None
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-08-05 00:12")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: dict(allocs))

    def boom(*a, **kw):
        raise AssertionError("should not be called when only the timestamp is missing")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", boom)

    await ch.poll_signal(fake_context)

    assert "unchanged" in ch._last_poll_status


@pytest.mark.asyncio
async def test_poll_signal_skips_when_stored_timestamp_is_unknown(monkeypatch, fake_context):
    """Baseline has no timestamp (earlier fallback scrape) → matching allocations stay unchanged."""
    allocs = {"ETH": 83.3, "USDC": 16.7}

    async def fake_scrape():
        return allocs, "2026-08-05 00:12"
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: None)
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: dict(allocs))

    def boom(*a, **kw):
        raise AssertionError("should not be called when only the baseline timestamp is missing")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", boom)

    await ch.poll_signal(fake_context)

    assert "unchanged" in ch._last_poll_status


@pytest.mark.asyncio
async def test_poll_signal_applies_when_timestamp_missing_but_allocations_changed(monkeypatch, fake_context):
    """No timestamp but different allocations → still a new signal."""
    new_allocs = {"BTC": 66.6, "ETH": 33.4}

    async def fake_scrape():
        return new_allocs, None
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-08-05 00:12")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: {"ETH": 83.3, "USDC": 16.7})

    recorded = {}
    monkeypatch.setattr(ch, "record_signal", lambda allocs, message_timestamp=None, pending=False: recorded.update(allocs=allocs, ts=message_timestamp) or 1)
    applied = {}
    monkeypatch.setattr(ch, "_apply_allocations", lambda allocs: applied.update(allocs=allocs))

    def fake_listener():
        ch.portfolio.send_rebalance = False
        return "within threshold"
    monkeypatch.setattr(ch.portfolio, "listener", fake_listener)

    await ch.poll_signal(fake_context)

    assert recorded.get("allocs") == new_allocs
    assert applied.get("allocs") == new_allocs


@pytest.mark.asyncio
async def test_fetch_signal_reports_unchanged_on_same_timestamp(monkeypatch, fake_context):
    """Manual /fetch_signal on an already-known signal reports it, without re-applying."""
    allocs = {"ETH": 83.3, "USDC": 16.7}
    timestamp = "2026-08-05 00:12"

    async def fake_scrape():
        return allocs, timestamp
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: timestamp)
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: dict(allocs))

    def boom(*a, **kw):
        raise AssertionError("should not re-apply an unchanged signal")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)

    update = _make_update()
    await ch.fetch_signal(update, fake_context)

    sent = update.message.reply_text.call_args[0][0]
    assert "unchanged" in sent
    assert timestamp in sent


@pytest.mark.asyncio
async def test_fetch_signal_reports_unchanged_without_timestamp(monkeypatch, fake_context):
    """Page-body fallback gives no timestamp → report unchanged by allocations instead."""
    allocs = {"ETH": 83.3, "USDC": 16.7}

    async def fake_scrape():
        return allocs, None
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-08-05 00:12")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: dict(allocs))

    def boom(*a, **kw):
        raise AssertionError("should not re-apply when only the timestamp is missing")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)

    update = _make_update()
    await ch.fetch_signal(update, fake_context)

    sent = update.message.reply_text.call_args[0][0]
    assert "unchanged" in sent
    assert "same allocations" in sent


@pytest.mark.asyncio
async def test_poll_signal_skips_rebalance_when_within_drift(monkeypatch, fake_context):
    """New signal applied but portfolio already within 3% drift → no rebalance."""
    new_allocs = {"BTC": 51.0, "ETH": 33.0, "USDC": 16.0}
    timestamp = "2026-04-30 00:25"

    async def fake_scrape():
        return new_allocs, timestamp
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-04-30 00:10")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: {"BTC": 50.0, "ETH": 33.3, "USDC": 16.7})
    monkeypatch.setattr(ch, "record_signal", lambda allocs, message_timestamp=None, pending=False: 1)
    monkeypatch.setattr(ch, "_apply_allocations", lambda allocs: None)

    def fake_listener():
        ch.portfolio.send_rebalance = False
        return "within threshold"
    monkeypatch.setattr(ch.portfolio, "listener", fake_listener)

    def boom(*a, **kw):
        raise AssertionError("execute_rebalance should not run when drift is within threshold")
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", boom)

    await ch.poll_signal(fake_context)

    assert "within drift threshold" in ch._last_poll_status


def test_older_signal_by_time_of_day():
    assert ch._is_older_signal("2026-09-19 00:05", "2026-09-19 00:12")
    assert not ch._is_older_signal("2026-09-19 00:12", "2026-09-19 00:12")
    assert not ch._is_older_signal("2026-09-20 00:12", "2026-09-19 00:12")


def test_older_signal_compares_dates_when_one_side_is_date_only():
    """TRW shows only a date past yesterday; same-day pairs can't be ordered."""
    assert ch._is_older_signal("2026-09-12", "2026-09-19 00:12")
    assert not ch._is_older_signal("2026-09-19", "2026-09-19 00:12")
    assert not ch._is_older_signal("2026-09-19 00:12", "2026-09-12")


def test_older_signal_is_false_without_a_comparable_timestamp():
    assert not ch._is_older_signal(None, "2026-09-19 00:12")
    assert not ch._is_older_signal("2026-09-12", None)
    assert not ch._is_older_signal("Last Monday at 3:09 AM", "2026-09-19 00:12")


@pytest.mark.asyncio
async def test_poll_signal_ignores_an_older_signal(monkeypatch, fake_context):
    """Page still on old history → older signal with other allocations must not be applied."""
    async def fake_scrape():
        return {"ETH": 75.0, "PAXG": 25.0, "USDC": 0.0}, "2026-09-12"
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-09-19 00:12")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: {"SOL": 66.7, "HYPE": 33.3, "USDC": 0.0})

    def boom(*a, **kw):
        raise AssertionError("should not apply a signal older than the current one")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)
    monkeypatch.setattr(ch.portfolio, "execute_rebalance", boom)

    await ch.poll_signal(fake_context)

    assert "ignored older signal" in ch._last_poll_status


@pytest.mark.asyncio
async def test_fetch_signal_ignores_an_older_signal(monkeypatch, fake_context):
    async def fake_scrape():
        return {"ETH": 75.0, "PAXG": 25.0, "USDC": 0.0}, "2026-09-12"
    monkeypatch.setattr(ch, "scrape_signal", fake_scrape)
    monkeypatch.setattr(ch, "get_latest_message_timestamp", lambda: "2026-09-19 00:12")
    monkeypatch.setattr(ch, "get_latest_allocations", lambda: {"SOL": 66.7, "HYPE": 33.3, "USDC": 0.0})

    def boom(*a, **kw):
        raise AssertionError("should not apply a signal older than the current one")
    monkeypatch.setattr(ch, "record_signal", boom)
    monkeypatch.setattr(ch, "_apply_allocations", boom)

    update = _make_update()
    await ch.fetch_signal(update, fake_context)

    sent = update.message.reply_text.call_args[0][0]
    assert "older" in sent
    assert "2026-09-12" in sent
