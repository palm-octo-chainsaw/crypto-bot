"""A rebalance some of whose orders fail is finished later, on an account that changes with every order."""
import pytest

import constants
import data.balance as balance_module
import portfolio as pf
from data.balance import Balance
from tests.fake_account import account_answer
from tests.test_hyperliquid_book import FakeHyperliquid

SUI, SOL = "SUI/USDC:USDC", "SOL/USDC:USDC"


class Account(FakeHyperliquid):
    """Refuses the orders in `refused` and fills `share` of every other."""
    refused = frozenset()
    share = 1.0
    equity = 10_000.0

    def _price(self, symbol):
        return float(self.markets[symbol]["info"]["midPx"])

    def create_order(self, symbol, type, side, amount, price, params):
        if symbol in self.refused:
            raise RuntimeError("could not immediately match")
        filled = amount * self.share
        held = {p["symbol"]: p["contracts"] * (1 if p["side"] == "long" else -1) for p in self.positions}
        held[symbol] = held.get(symbol, 0.0) + (filled if side == "buy" else -filled)
        self.positions = [{"symbol": s, "side": "long" if size > 0 else "short", "contracts": abs(size)}
                          for s, size in held.items() if abs(size) > 1e-9]
        self._free_the_rest()
        return super().create_order(symbol, type, side, filled, price, params)

    def _free_the_rest(self):
        self.free_usdc = self.equity - sum(p["contracts"] * self._price(p["symbol"]) for p in self.positions)

    def move(self, symbol, factor):
        """Move the price of a long, and the account's equity with it."""
        before = self._price(symbol)
        self.markets[symbol]["info"]["midPx"] = str(before * factor)
        self.equity += sum(p["contracts"] * before * (factor - 1) for p in self.positions if p["symbol"] == symbol)
        self._free_the_rest()


@pytest.fixture
def account():
    return Account()


@pytest.fixture
def portfolio(monkeypatch, account):
    """20% long in SUI and 10% short in SOL to trade, from an account in USDC."""
    monkeypatch.setattr(constants, "SHORTS_ENABLED", True)
    for module in (pf, balance_module):
        monkeypatch.setattr(module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(pf, "HYPERLIQUID_PRIVATE_KEY", "0xkey")
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 0.0)
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 1)
    monkeypatch.setattr(pf, "record_trade", lambda **row: None)
    monkeypatch.setattr(pf, "get_latest_allocations", lambda: {"SUI": 20.0, "SOL": -10.0, "USDC": 70.0})
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *args: account)
    monkeypatch.setattr(pf, "refresh_prices", lambda exchange: None)
    account.session = type("Session", (), {"close": lambda self: None})()
    monkeypatch.setattr(pf, "fetch_prices", lambda symbols, required: {
        s: 1.0 if s == "USDC" else float(account.markets[f"{s}/USDC:USDC"]["info"]["midPx"]) for s in symbols})
    monkeypatch.setattr(Balance, "_hyperliquid_info", lambda self, request_type, **params: {
        "userAbstraction": "unifiedAccount"}.get(request_type) or account_answer({"type": request_type, **params}, account))
    settled = []
    monkeypatch.setattr(pf, "mark_signal_traded", lambda: settled.append(True))
    p = pf.Portfolio.__new__(pf.Portfolio)
    p.balance, p.settled = Balance(), settled
    p.targets = dict.fromkeys(Balance.TRACKED_SYMBOLS, 0.0) | {"SUI": 20.0, "USDC": 80.0}
    return p


def _orders(account):
    orders, account.orders = [(symbol, side, round(amount, 3)) for symbol, side, amount, _ in account.orders], []
    return orders


def test_only_the_order_that_failed_is_tried_again(portfolio, account):
    account.refused = {SOL}
    reply = portfolio.execute_rebalance(dry_run=False)
    assert _orders(account) == [(SUI, "buy", 1000.0)]
    assert "❌ SHORT SOL" in reply
    assert (portfolio.placed, portfolio.unfinished, portfolio.settled) == (True, True, [])

    account.move(SUI, 1.05)  # one point off its target by now, which is drift and no missing order
    portfolio.finish_rebalance()
    assert _orders(account) == []
    assert (portfolio.placed, portfolio.unfinished, portfolio.settled) == (False, True, [])

    account.refused = frozenset()
    reply = portfolio.finish_rebalance()
    [(symbol, side, _)] = _orders(account)
    assert (symbol, side) == (SOL, "sell")
    assert "SUI" not in reply
    assert (portfolio.placed, portfolio.unfinished, portfolio.settled) == (True, False, [True])


def test_an_order_filled_in_part_is_completed(portfolio, account):
    account.share = 0.4
    reply = portfolio.execute_rebalance(dry_run=False)
    assert "🟡 BUY `400.0` of `1000.0` SUI/USDC:USDC — partly filled" in reply
    assert "🟡 SHORT `4.0` of `10.0` SOL/USDC:USDC — partly filled" in reply
    assert portfolio.unfinished
    _orders(account)

    account.share = 1.0
    portfolio.finish_rebalance()

    assert _orders(account) == [(SUI, "buy", 600.0), (SOL, "sell", 6.0)]
    assert portfolio.settled == [True]


def test_a_position_that_could_not_be_closed_is_closed_later(portfolio, account, monkeypatch):
    portfolio.execute_rebalance(dry_run=False)
    monkeypatch.setattr(pf, "get_latest_allocations", lambda: {"USDC": 100.0})
    portfolio.targets.update(SUI=0.0, USDC=100.0)
    account.refused = {SUI}
    portfolio.execute_rebalance(dry_run=False)
    assert portfolio.unfinished

    account.refused = frozenset()
    portfolio.finish_rebalance()

    assert account.positions == []
    assert not portfolio.unfinished


def test_nothing_is_unfinished_while_every_order_fails(portfolio, account):
    """Then the whole of it is still to be done, drift included."""
    account.refused = {SUI, SOL}
    portfolio.execute_rebalance(dry_run=False)

    assert (portfolio.placed, portfolio.unfinished, portfolio.settled) == (False, False, [])
