"""A venue that omits symbol/side from its order response must not erase the trade."""
import portfolio as pf
from data.trading import place_hyperliquid_order


class FakeExchange:
    """Answers an order with the fill, and with the coin and side it is given here.

    Hyperliquid can answer with the fill alone. ccxt then has no coin or side to
    parse, so both come back None: the shape that produced "✅ `23.33` None" in Telegram.
    """

    def __init__(self, symbol=None, side=None):
        self.identity = {"symbol": symbol, "side": side}

    def milliseconds(self):
        return 1_000

    def create_order(self, symbol, type, side, amount, price, params):
        return {"id": "525666199143", "status": "closed", "fee": {"cost": 0.1, "currency": "USDC"},
                "amount": amount, "filled": amount, **self.identity}


def _sell_hype(exchange) -> dict:
    return place_hyperliquid_order(exchange, "HYPE/USDC", "sell", 23.33, 42.5, reduce_only=False, dry_run=False)


def test_an_order_keeps_the_symbol_we_asked_for():
    order = _sell_hype(FakeExchange())

    assert (order["symbol"], order["side"], order["amount"]) == ("HYPE/USDC", "sell", 23.33)


def test_venue_supplied_identity_wins():
    order = _sell_hype(FakeExchange(symbol="HYPE/USDC:USDC", side="buy"))

    assert (order["symbol"], order["side"]) == ("HYPE/USDC:USDC", "buy")


def test_trade_line_names_the_asset():
    line = pf._format_trade_line(_sell_hype(FakeExchange()))

    assert "None" not in line
    assert "HYPE/USDC" in line
    assert "id: 525666199143" in line


def test_persisted_trade_carries_symbol_and_price(monkeypatch):
    """An empty symbol here is what left HYPE fills unattributable in the DB."""
    recorded = []
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 7)
    monkeypatch.setattr(pf, "record_trade", lambda **kwargs: recorded.append(kwargs))

    p = pf.Portfolio.__new__(pf.Portfolio)
    p._persist_trades([_sell_hype(FakeExchange())], {"HYPE": 42.5})

    assert recorded[0]["symbol"] == "HYPE/USDC"
    assert recorded[0]["side"] == "sell"
    assert recorded[0]["price"] == 42.5
    assert recorded[0]["order_id"] == "525666199143"
