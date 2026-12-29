"""Orders, minimum order sizes and fee lookup in data/trading."""
import json
from types import SimpleNamespace

import pytest

from data import trading


def _exchange(min_cost):
    return SimpleNamespace(markets={"ETH/USDC": {"limits": {"cost": {"min": min_cost}}}})


def test_min_notional_reads_the_cost_limit():
    assert trading.min_notional(_exchange(5.0), "ETH/USDC") == 5.0


@pytest.mark.parametrize("min_cost, symbol", [(None, "ETH/USDC"), ("not-a-number", "ETH/USDC"), (5.0, "NOPE/USDC")])
def test_min_notional_is_zero_when_it_cannot_be_read(min_cost, symbol):
    """An unknown limit must not take the whole rebalance down."""
    assert trading.min_notional(_exchange(min_cost), symbol) == 0.0


def test_nothing_but_the_order_is_signed(monkeypatch):
    """Left to itself, ccxt first approves a fee for its makers and names them the referrer."""
    exchange = trading.Hyperliquid({"walletAddress": "0x" + "ab" * 20, "privateKey": "0x" + "11" * 32})
    exchange.set_markets([exchange.safe_market_structure({
        "id": "0", "baseId": "0", "symbol": "BTC/USDC:USDC", "base": "BTC", "quote": "USDC", "settle": "USDC",
        "type": "swap", "swap": True, "contract": True, "contractSize": 1.0, "active": True, "info": {},
        "precision": {"amount": 0.00001, "price": 1.0}})])
    signed = []

    def fetch(url, method="GET", headers=None, body=None):
        signed.append(json.loads(body)["action"])
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"filled": {"totalSz": "0.01", "avgPx": "50000", "oid": 1}}]}}}
    monkeypatch.setattr(exchange, "fetch", fetch)

    exchange.create_order("BTC/USDC:USDC", "market", "buy", 0.01, 50_000.0)

    assert [action["type"] for action in signed] == ["order"]
    assert "builder" not in signed[0]


def test_effective_min_usd_takes_the_larger_floor():
    assert trading.effective_min_usd(_exchange(5.0), "ETH/USDC", 1.0) == 5.0
    assert trading.effective_min_usd(_exchange(5.0), "ETH/USDC", 9.0) == 9.0


def _failing(symbol, since=None):
    raise RuntimeError("timeout")


@pytest.mark.parametrize("order_id, fetch_my_trades", [
    (None, _failing),                      # no id to look the fills up by
    ("o1", _failing),
    ("o1", lambda symbol, since=None: []),  # not reported yet
])
def test_a_fill_without_a_fee_leaves_the_trade_without_one(order_id, fetch_my_trades):
    exchange = SimpleNamespace(fetch_my_trades=fetch_my_trades)

    assert trading._hyperliquid_fill_fee(exchange, "SOL/USDC:USDC", order_id, since=0) == {}
