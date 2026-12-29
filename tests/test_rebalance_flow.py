"""Rebalance orchestration: trade classification, reporting lines and failure paths."""
from unittest.mock import MagicMock

import pytest

import constants
import portfolio as pf
from data.database import DisplayRate
from data.prices import PriceFetchError


def _portfolio(holdings: dict) -> pf.Portfolio:
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.holdings = holdings
    return p


@pytest.fixture
def live_portfolio(monkeypatch):
    """A Portfolio wired for execute_rebalance without touching Hyperliquid or the database."""
    monkeypatch.setattr(pf, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(pf, "HYPERLIQUID_PRIVATE_KEY", "0xkey")
    monkeypatch.setattr(constants, "SHORTS_ENABLED", False)
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 1)
    monkeypatch.setattr(pf, "record_trade", lambda **kwargs: None)

    p = _portfolio({"BTC": 0.02, "USDC": 1000.0})
    p.targets = {"BTC": 50.0, "USDC": 50.0}
    p.balance = MagicMock()
    p.balance.degraded = False
    monkeypatch.setattr(p, "update_portfolio", lambda: None)
    monkeypatch.setattr(p, "fetch_live_data",
                        lambda: ({"BTC": 50_000.0, "USDC": 1.0},
                                 {"BTC": 1000.0, "USDC": 1000.0}, 2000.0))
    return p


def test_trade_status_precedence():
    assert pf._trade_status({"dust": True, "error": "boom"}) == "dust"
    assert pf._trade_status({"skipped": True}) == "skipped"
    assert pf._trade_status({"unfunded": True}) == "unfunded"
    assert pf._trade_status({"error": "boom"}) == "error"
    assert pf._trade_status({"dry_run": True}) == "dry_run"
    assert pf._trade_status({"id": "1"}) == "filled"


def test_format_trade_line_dust_names_the_minimum():
    line = pf._format_trade_line({"symbol": "ETH/USDC", "side": "sell", "amount": 0.0001,
                                  "usd_value": 0.25, "min_usd": 5.0, "dust": True})
    assert "DUST ETH/USDC ($0.25)" in line
    assert "below $5.00 minimum" in line


def test_format_trade_line_skipped_and_error():
    assert "SKIP HYPE/USDC" in pf._format_trade_line(
        {"symbol": "HYPE/USDC", "side": "sell", "skipped": True})
    assert "SELL ETH/USDC: trade failed" in pf._format_trade_line(
        {"symbol": "ETH/USDC", "side": "sell", "error": "boom"})


def test_format_trade_line_dry_run_and_filled():
    assert pf._format_trade_line({"symbol": "ETH/USDC", "side": "sell", "amount": 1.5,
                                  "dry_run": True}) == "📋 SELL `1.5` ETH/USDC"
    assert "id: ord2" in pf._format_trade_line(
        {"symbol": "BTC/USDC", "side": "buy", "amount": 0.01, "id": "ord2"})


def test_plan_trades_splits_sells_buys_and_dust(monkeypatch):
    monkeypatch.setattr(pf, "MIN_TRADE_USD", 1.0)
    p = _portfolio({})
    prices = {"BTC": 50_000.0, "ETH": 2500.0, "SOL": 100.0}

    sells, buys, skipped = p._plan_trades(
        {"BTC": 0.02, "ETH": -0.4, "SOL": 0.000001, "USDC": 500.0, "DOGE": 100.0},
        prices,
    )

    assert sells == {"ETH": 0.4}
    assert buys == {"BTC": 0.02}
    statuses = {t["symbol"]: pf._trade_status(t) for t in skipped}
    assert statuses == {"SOL": "dust"}
    # USDC is the stable itself and DOGE has no price — neither is planned.
    assert "DOGE" not in sells
    assert "DOGE" not in buys


def test_calculate_rebalance_lists_buy_and_sell_legs():
    from summary import Summary

    p = _portfolio({"BTC": 0.02, "ETH": 1.0, "USDC": 0.0})
    p.summary = Summary()
    p.targets = {"BTC": 60.0, "ETH": 40.0, "USDC": 0.0}
    prices = {"BTC": 50_000.0, "ETH": 2500.0, "USDC": 1.0}
    values = {"BTC": 1000.0, "ETH": 2500.0, "USDC": 0.0}

    p.calculate_rebalance(prices, values, 3500.0)

    plan = "\n".join(p.summary.rebalances)
    assert "Rebalance Plan" in plan
    assert "Buy [" in plan
    assert "$BTC" in plan
    assert "Sell [" in plan
    assert "$ETH" in plan


def test_persist_trades_only_stores_filled_and_error_legs(monkeypatch):
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 7)
    rows = []
    monkeypatch.setattr(pf, "record_trade", lambda **kwargs: rows.append(kwargs))
    p = _portfolio({})

    p._persist_trades(
        [
            {"symbol": "ETH/USDC", "side": "sell", "amount": 1.0, "id": "ord1",
             "fee_amount": 0.5, "fee_currency": "USDC", "fee_rate": 0.001},
            {"symbol": "BTC/USDC", "side": "buy", "amount": 0.01, "error": "boom"},
            {"symbol": "XMR", "side": "buy", "amount": 1.0, "skipped": True},
            {"symbol": "SOL/USDC", "side": "sell", "amount": 0.0001, "dust": True},
            {"symbol": "ETH/USDC", "side": "sell", "amount": 1.0, "dry_run": True},
        ],
        {"ETH": 2500.0, "BTC": 50_000.0},
    )

    assert [(r["symbol"], r["status"]) for r in rows] == [
        ("ETH/USDC", "filled"), ("BTC/USDC", "error")]
    assert rows[0]["signal_id"] == 7
    assert rows[0]["price"] == 2500.0
    assert rows[0]["fee"] == pf.Fee(0.5, "USDC", 0.001)
    assert (rows[0]["direction"], rows[0]["perp"]) == ("long", False)
    assert rows[0]["display_rate"] == DisplayRate("USD", 1.0)


def test_persist_trades_records_the_fill_not_the_snapshot(monkeypatch):
    """P&L history needs what the order actually got, not the rebalance-time quote."""
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 7)
    rows = []
    monkeypatch.setattr(pf, "record_trade", lambda **kwargs: rows.append(kwargs))

    _portfolio({})._persist_trades(
        [
            {"symbol": "ETH/USDC", "side": "sell", "amount": 1.0, "id": "a",
             "average": 2490.0, "cost": 2490.0},
            {"symbol": "BTC/USDC", "side": "buy", "amount": 0.0099, "id": "b",
             "average": 50_500.0, "cost": 500.0},
            {"symbol": "ETH/USDC", "side": "sell", "amount": 0.4, "id": "c"},
        ],
        {"ETH": 2500.0, "BTC": 50_000.0},
    )

    assert [(r["price"], r["usd_value"]) for r in rows] == [
        (2490.0, 2490.0),
        (50_500.0, 500.0),
        (2500.0, pytest.approx(1000.0)),  # no fill price reported; valued at the quote
    ]


def test_execute_rebalance_refuses_on_degraded_balances(live_portfolio):
    live_portfolio.balance.degraded = True

    out = live_portfolio.execute_rebalance(dry_run=True)

    assert "Hyperliquid balance fetch failed" in out
    assert "refusing to trade" in out


def test_execute_rebalance_names_a_symbol_missing_from_targets(live_portfolio):
    live_portfolio.targets = {"USDC": 100.0}

    out = live_portfolio.execute_rebalance(dry_run=True)

    assert "No target set for BTC" in out
    assert "refusing to rebalance" in out


def test_execute_rebalance_reports_a_balanced_portfolio(monkeypatch, live_portfolio):
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 0.0)  # holdings sit exactly on target
    assert live_portfolio.execute_rebalance(dry_run=True) == "✅ Portfolio is balanced — no trades needed."


def test_execute_rebalance_reports_nothing_executable(monkeypatch, live_portfolio):
    """Every leg is dust → report them instead of claiming balance."""
    monkeypatch.setattr(pf, "MIN_TRADE_USD", 20.0)
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 1.0)  # asks for a $10 sell

    out = live_portfolio.execute_rebalance(dry_run=True)

    assert "nothing executable" in out
    assert "DUST BTC ($10.00) — below $20.00 minimum" in out


def test_an_unreachable_hyperliquid_records_every_planned_leg(monkeypatch, live_portfolio):
    live_portfolio.targets = {"BTC": 90.0, "USDC": 10.0}

    def boom(*args):
        raise RuntimeError("dns failure")
    monkeypatch.setattr(pf, "create_hyperliquid", boom)
    rows = []
    monkeypatch.setattr(pf, "record_trade", lambda **kwargs: rows.append(kwargs))

    dry = live_portfolio.execute_rebalance(dry_run=True)
    assert "DRY RUN" in dry
    assert rows == []

    live = live_portfolio.execute_rebalance(dry_run=False)
    assert "Failed to reach Hyperliquid — positions left as they are" in live
    assert "BUY BTC/USDC: trade failed" in live
    assert [(r["symbol"], r["side"], r["status"]) for r in rows] == [("BTC/USDC", "buy", "error")]


def test_execute_rebalance_reports_a_target_on_an_untracked_symbol(monkeypatch, live_portfolio):
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 0.0)
    live_portfolio.targets = {"BTC": 50.0, "USDC": 30.0, "FOO": 20.0}

    out = live_portfolio.execute_rebalance(dry_run=True)

    assert "Not tracked by the bot, left in USDC: FOO 20.0%" in out


def test_get_and_set_target_round_trip():
    p = _portfolio({})
    p.targets = {"BTC": 60.0}

    assert p.get_targets() == {"BTC": 60.0}
    assert p.set_target("ETH", 40) == {"BTC": 60.0, "ETH": 40}


def test_listener_reports_drift_and_records_a_snapshot(monkeypatch):
    from summary import Summary

    p = _portfolio({"BTC": 0.02, "USDC": 1000.0})
    p.summary = Summary()
    p.targets = {"BTC": 50.0, "USDC": 50.0}
    p.balance = MagicMock()
    p.balance.degraded = False
    monkeypatch.setattr(p, "update_portfolio", lambda: None)
    monkeypatch.setattr(p, "fetch_live_data",
                        lambda: ({"BTC": 50_000.0, "USDC": 1.0},
                                 {"BTC": 1500.0, "USDC": 1000.0}, 2500.0))
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 3)
    snapshots = []
    monkeypatch.setattr(pf, "record_snapshot", lambda **kwargs: snapshots.append(kwargs))

    out = p.listener()

    assert p.send_rebalance is True
    assert "Rebalance Needed" in out
    assert "Rebalance Plan" in out
    assert snapshots[0]["signal_id"] == 3
    assert snapshots[0]["partial"] is False
    assert snapshots[0]["display_rate"] == DisplayRate("USD", 1.0)


def test_a_check_does_not_repeat_the_lines_of_one_that_failed(monkeypatch):
    from summary import Summary

    p = _portfolio({"BTC": 0.02, "USDC": 1000.0})
    p.summary, p.targets, p.balance = Summary(), {"BTC": 50.0, "USDC": 50.0}, MagicMock(degraded=False)
    p.update_portfolio = lambda: None
    p.fetch_live_data = lambda: ({"BTC": 50_000.0, "USDC": 1.0}, {"BTC": 1000.0, "USDC": 1000.0}, 2000.0)
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 3)
    monkeypatch.setattr(pf, "record_snapshot", MagicMock(side_effect=[RuntimeError("database down"), None]))
    with pytest.raises(RuntimeError):
        p.listener()

    assert p.listener().count("$BTC") == 1


def test_listener_flags_a_partial_snapshot_when_balances_are_degraded(monkeypatch):
    from summary import Summary

    p = _portfolio({"BTC": 0.02, "USDC": 1000.0})
    p.summary = Summary()
    p.targets = {"BTC": 50.0, "USDC": 50.0}
    p.balance = MagicMock()
    p.balance.degraded = True
    monkeypatch.setattr(p, "update_portfolio", lambda: None)
    monkeypatch.setattr(p, "fetch_live_data",
                        lambda: ({"BTC": 50_000.0, "USDC": 1.0},
                                 {"BTC": 1000.0, "USDC": 1000.0}, 2000.0))
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 3)
    snapshots = []
    monkeypatch.setattr(pf, "record_snapshot", lambda **kwargs: snapshots.append(kwargs))

    out = p.listener()

    assert "Partial snapshot — Hyperliquid balance fetch failed" in out
    assert snapshots[0]["partial"] is True


@pytest.mark.parametrize("wanted, reported", [(0.0, {}), (5.0, {"PAXG": 5.0})])
def test_a_delisted_coin_does_not_stop_the_other_trades(monkeypatch, wanted, reported):
    monkeypatch.setattr("data.prices._all_mids", lambda **params: {"BTC": "50000.0"})
    p = _portfolio({"BTC": 0.02, "PAXG": 0.0, "USDC": 1000.0})
    p.targets = {"BTC": 50.0, "PAXG": wanted, "USDC": 50.0 - wanted}

    prices, values, total = p.fetch_live_data()

    assert (values, total) == ({"BTC": 1000.0, "USDC": 1000.0}, 2000.0)
    assert set(p._compute_rebalance(prices, values, total)) == {"BTC", "USDC"}
    assert p.untracked_targets() == reported


def test_a_held_coin_without_a_price_stops_everything(monkeypatch):
    """The total is unknown then, and every other trade is sized from it."""
    monkeypatch.setattr("data.prices._all_mids", lambda **params: {"BTC": "50000.0"})
    p = _portfolio({"BTC": 0.02, "PAXG": 1.0, "USDC": 1000.0})
    p.targets = {"BTC": 50.0, "PAXG": 0.0, "USDC": 50.0}

    with pytest.raises(PriceFetchError, match="PAXG"):
        p.fetch_live_data()


def test_untracked_targets_ignore_zero_weights():
    p = _portfolio({"BTC": 0.02, "USDC": 1000.0})
    p.targets = {"BTC": 100.0, "USDC": 0.0, "FOO": 0.0, "BAR": 5.0}

    assert p.untracked_targets() == {"BAR": 5.0}
