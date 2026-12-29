"""Snapshots and trades taken while Hyperliquid could not be read.

A failed read falls back to 0.0, which is indistinguishable from an empty account,
so a snapshot taken during an outage is marked partial and a rebalance is refused
outright rather than sizing trades against holdings that look sold.
"""
from unittest.mock import MagicMock, patch

import pytest

import data.balance as balance_module
import portfolio as pf
from data.balance import Balance


def _portfolio(degraded: bool) -> pf.Portfolio:
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.summary = MagicMock()
    p.balance = MagicMock()
    p.balance.degraded = degraded
    p.holdings = {"BTC": 0.1}
    p.update_portfolio = lambda: None
    p.targets = {"BTC": 100.0}
    return p


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setattr(pf, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(pf, "HYPERLIQUID_PRIVATE_KEY", "0xkey")
    monkeypatch.setattr(pf.constants, "SHORTS_ENABLED", False)


# --- snapshot recording --------------------------------------------------------

@patch("portfolio.record_snapshot")
@patch("portfolio.get_latest_signal_id", return_value=7)
@patch("portfolio.fetch_prices", return_value={"BTC": 60000.0})
def test_listener_marks_snapshot_partial_when_balances_are_degraded(_prices, _sid, record):
    p = _portfolio(degraded=True)
    p.listener()

    assert record.call_args.kwargs["partial"] is True
    warnings = [c.args[0] for c in p.summary.add_summary.call_args_list]
    assert any("Partial snapshot" in w for w in warnings)


@patch("portfolio.record_snapshot")
@patch("portfolio.get_latest_signal_id", return_value=7)
@patch("portfolio.fetch_prices", return_value={"BTC": 60000.0})
def test_listener_records_clean_snapshot_when_balances_were_read(_prices, _sid, record):
    p = _portfolio(degraded=False)
    p.listener()

    assert record.call_args.kwargs["partial"] is False
    assert record.call_args.kwargs["total_value_usd"] == pytest.approx(6000.0)
    warnings = [c.args[0] for c in p.summary.add_summary.call_args_list]
    assert not any("Partial snapshot" in w for w in warnings)


# --- trading -------------------------------------------------------------------

def test_rebalance_refuses_to_trade_on_degraded_balances():
    """An account read as 0.0 looks like its holdings were already sold."""
    p = _portfolio(degraded=True)
    p.fetch_live_data = lambda: pytest.fail("must not price a portfolio it cannot read")

    assert "refusing to trade" in p.execute_rebalance(dry_run=False)


def test_rebalance_refuses_to_trade_when_a_listing_check_failed(monkeypatch):
    """The account was read, but a coin it may hold is missing from the total."""
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(balance_module, "hyperliquid_lists", lambda symbol: None)
    monkeypatch.setattr(Balance, "_hyperliquid_state", lambda self: ("unifiedAccount", {}, {}))
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.balance = Balance()
    p.targets = dict.fromkeys(Balance.TRACKED_SYMBOLS, 0.0) | {"XMR": 20.0, "USDC": 80.0}
    p.fetch_live_data = lambda: pytest.fail("must not price a portfolio it cannot read")

    assert "refusing to trade" in p.execute_rebalance(dry_run=False)


def test_rebalance_proceeds_when_balances_were_read(monkeypatch):
    """The guard must not block the normal path."""
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 0.0)
    p = _portfolio(degraded=False)
    p.holdings = {"BTC": 0.1, "USDC": 0.0}
    p.targets = {"BTC": 100.0, "USDC": 0.0}
    p.fetch_live_data = lambda: (
        {"BTC": 60000.0, "USDC": 1.0}, {"BTC": 6000.0, "USDC": 0.0}, 6000.0,
    )

    assert p.execute_rebalance(dry_run=True) == "✅ Portfolio is balanced — no trades needed."


# --- degraded-flag lifecycle ---------------------------------------------------

def test_degraded_clears_once_hyperliquid_answers_again(monkeypatch):
    """A stuck flag would mark every later snapshot partial forever."""
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    answers = iter([RuntimeError("read timed out"), ("unifiedAccount", {}, {})])

    def state(self):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(Balance, "_hyperliquid_state", state)
    balance = Balance()

    balance.holdings({})
    assert balance.degraded is True

    balance.holdings({})
    assert balance.degraded is False
