"""Snapshots and trades taken while Hyperliquid could not be read.

A failed read falls back to 0.0, which is indistinguishable from an empty account,
so a snapshot taken during an outage is marked partial and a rebalance is refused
outright rather than sizing trades against holdings that look sold.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import data.balance as balance_module
import data.database as database
import data.hyperliquid_account as hyperliquid_account
import portfolio as pf
from data.balance import Balance
from utils import command_handlers as ch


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
    monkeypatch.setattr(Balance, "_hyperliquid_state", lambda self: ("unifiedAccount", {}, {}, {}))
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


# --- answers that leave the account out without an error -----------------------

def _perp(coin, size, margin):
    return {"position": {"coin": coin, "szi": str(size), "marginUsed": str(margin), "positionValue": str(margin)}}


SUI_LONG, SOL_SHORT, OIL_SHORT = _perp("SUI", 500.0, 1000.0), _perp("SOL", -10.0, 1000.0), _perp("xyz:CL", -3.0, 240.0)


class Account:
    """Answers for a unified account: `main` and `oil` are the positions it lists, `hold` the USDC they tie up."""
    def __init__(self, monkeypatch, main=(), oil=(), hold=0.0, usdc=10_000.0, orders=()):
        self.main, self.oil, self.hold, self.usdc, self.orders = list(main), list(oil), hold, usdc, list(orders)
        self.asked = []
        monkeypatch.setattr(hyperliquid_account.time, "sleep", lambda seconds: self.asked.append("wait"))

    def ask(self, request_type, dex=None):
        self.asked.append((request_type, dex))
        return {
            "userAbstraction": "unifiedAccount",
            "clearinghouseState": {"assetPositions": self.oil if dex else self.main},
            "spotClearinghouseState": {"balances": [
                {"coin": "USDC", "total": str(self.usdc), "hold": str(self.hold)}] if self.usdc or self.hold else []},
            "openOrders": self.orders,
        }[request_type]


@pytest.mark.parametrize("listed", [
    {"main": [SUI_LONG], "usdc": 0.0},                 # no USDC behind an open position
    {"oil": [OIL_SHORT], "usdc": 0.0},
    {"hold": 100.0, "usdc": 0.0},
    {"main": [], "oil": [], "hold": 1000.0},           # no position for the USDC on hold
    {"main": [], "oil": [OIL_SHORT], "hold": 1240.0},  # only the main exchange's are missing
    {"main": [SOL_SHORT], "oil": [], "hold": 1240.0},  # only oil's
    {"main": [SOL_SHORT], "hold": 2000.0},             # one of several
])
def test_an_answer_whose_parts_do_not_fit_is_not_traded_on(monkeypatch, listed):
    """Taken as it is, positions would be closed that are fine, or opened a second time."""
    account = Account(monkeypatch, **listed)
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(balance_module, "hyperliquid_lists", lambda symbol: True)
    monkeypatch.setattr(Balance, "_hyperliquid_info", lambda self, request_type, **params: account.ask(request_type, **params))
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.balance, p.targets = Balance(), {"USDC": 100.0, "WTI OIL": 0.0}
    p.fetch_live_data = lambda: pytest.fail("must not price a portfolio it cannot read")

    reply = p.execute_rebalance(dry_run=False)
    assert "Hyperliquid lists" in reply
    assert "refusing to trade" in reply
    assert account.asked.count(("clearinghouseState", None)) == 2, "it is read again before giving up"


def test_an_answer_that_fits_the_second_time_is_used(monkeypatch):
    account = Account(monkeypatch, hold=1000.0)
    monkeypatch.setattr(hyperliquid_account.time, "sleep", lambda seconds: account.main.append(SOL_SHORT))

    perp_state, _, _ = hyperliquid_account.read_states(account.ask, oil=False)

    assert perp_state["assetPositions"] == [SOL_SHORT]


@pytest.mark.parametrize("listed, asks_twice", [
    ({"main": [SOL_SHORT], "hold": 1000.0}, False),
    ({"main": [SOL_SHORT], "hold": 1090.0}, False),              # prices moved between the two reads
    ({"main": [SOL_SHORT], "hold": 0.0}, False),                 # older account modes hold it elsewhere
    ({"usdc": 0.0}, False),                                      # nothing there at all
    ({"oil": [OIL_SHORT], "hold": 240.0}, True),                 # opened by hand: the bot tracks no oil
    ({"hold": 500.0, "orders": [{"coin": "HYPE"}]}, True),       # an order placed by hand
])
def test_a_complete_answer_is_not_mistaken_for_one_that_lacks_something(monkeypatch, listed, asks_twice):
    account = Account(monkeypatch, **listed)

    perp_state, _, oil_state = hyperliquid_account.read_states(account.ask, oil=False)

    assert (perp_state["assetPositions"], oil_state) == (list(listed.get("main", ())), {})
    assert ("wait" in account.asked) is asks_twice


def _reading(total: float) -> pf.Portfolio:
    """A portfolio whose account reads as worth `total`, all of it in BTC and to be sold."""
    p = _portfolio(degraded=False)
    p.holdings, p.targets = {"BTC": total, "USDC": 0.0}, {"BTC": 0.0, "USDC": 100.0}
    p.fetch_live_data = lambda: ({"BTC": 1.0, "USDC": 1.0}, {"BTC": total, "USDC": 0.0}, total)
    p._execute_hyperliquid = MagicMock(return_value=([], None))
    p._persist_trades = MagicMock()
    return p


@pytest.fixture
def last_snapshot(monkeypatch):
    """A clean snapshot of 1000, an hour old unless the test ages it."""
    row = {"timestamp": datetime.now(timezone.utc) - timedelta(hours=1), "total_value_usd": 1000.0}
    monkeypatch.setattr(database, "get_latest_snapshot", lambda: row)
    monkeypatch.setattr(pf, "has_collapsed", database.has_collapsed)
    return row


@pytest.mark.parametrize("total, hours, trades", [
    (900.0, 1, True),
    (150.0, 1, False),
    (150.0, 49, True),  # a withdrawal, not a failed read: it must not block trading for good
    (0.0, 49, False),
    (-3.0, 49, False),
])
def test_a_total_that_cannot_be_real_is_not_traded_on(last_snapshot, total, hours, trades):
    last_snapshot["timestamp"] = datetime.now(timezone.utc) - timedelta(hours=hours)
    p = _reading(total)

    reply = p.execute_rebalance(dry_run=False)

    assert p._execute_hyperliquid.called is trades
    assert ("refusing to trade" in reply) is not trades


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [ch.get_total, ch.get_spot_balance, ch.performance])
async def test_commands_say_the_account_is_unreadable_rather_than_empty(
        monkeypatch, fake_update, fake_context, command):
    """Shown as zeros, it read as $0.00 and a loss of 100%."""
    monkeypatch.setattr(ch, "portfolio", _portfolio(degraded=True))

    await command(fake_update, fake_context)

    assert fake_update.message.replies == ["⚠️ Hyperliquid could not be read. Try again in a minute."]


def test_a_total_that_cannot_be_real_is_not_shown_or_recorded(monkeypatch, last_snapshot):
    p = _reading(150.0)
    monkeypatch.setattr(ch, "portfolio", p)

    with pytest.raises(pf.AccountUnreadable, match="far below its last snapshot"):
        p.read_total()
    assert "unavailable (Hyperliquid shows" in "\n".join(ch._format_portfolio_section())


@patch("portfolio.record_snapshot")
@patch("portfolio.get_latest_signal_id", return_value=7)
def test_the_hourly_snapshot_records_only_what_was_read(_sid, record):
    _reading(900.0).snapshot()
    assert record.call_args.kwargs["total_value_usd"] == pytest.approx(900.0)
    assert record.call_args.kwargs["partial"] is False

    unreadable = _portfolio(degraded=True)
    with pytest.raises(pf.AccountUnreadable):
        unreadable.snapshot()
    record.assert_called_once()


def test_the_total_is_trusted_when_the_last_snapshot_cannot_be_read(monkeypatch):
    """The database is no reason to keep the user from trading."""
    monkeypatch.setattr(pf, "has_collapsed", MagicMock(side_effect=RuntimeError("database down")))
    p = _reading(900.0)

    p.execute_rebalance(dry_run=False)

    p._execute_hyperliquid.assert_called_once()


# --- degraded-flag lifecycle ---------------------------------------------------

def test_degraded_clears_once_hyperliquid_answers_again(monkeypatch):
    """A stuck flag would mark every later snapshot partial forever."""
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    answers = iter([RuntimeError("read timed out"), ("unifiedAccount", {}, {}, {})])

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
