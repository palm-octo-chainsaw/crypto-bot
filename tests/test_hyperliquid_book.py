"""The book on Hyperliquid: longs on spot or a 1x perp, how it is read, priced and traded."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import constants
import data.balance as balance_module
import data.hyperliquid_book as book
import data.longs as longs_module
import data.prices as prices_module
import portfolio as pf
from data.balance import Balance
from data.hyperliquid_account import holdings
from data.hyperliquid_book import execute_legs
from data.longs import plan_longs, route
from tests.fake_account import account_answer


WTI = "XYZ-CL/USDC:USDC"


def _market(mid, min_cost=10.0):
    return {"info": {"midPx": str(mid), "markPx": str(mid)}, "limits": {"cost": {"min": min_cost}}}


class FakeHyperliquid:
    walletAddress = "0xabc"

    def __init__(self, positions=None, spot=None, free_usdc=10_000.0, mode="unifiedAccount"):
        self.markets = {
            "BTC/USDC": _market(100_000.0),
            "BTC/USDC:USDC": _market(100_000.0),
            "SUI/USDC:USDC": _market(2.0),
            "SOL/USDC:USDC": _market(100.0),
            "KSHIB/USDC:USDC": _market(0.01),
            WTI: _market(80.0),
        }
        self.positions = positions or []
        self.spot = spot or {}
        self.free_usdc = free_usdc
        self.mode = mode
        self.orders = []
        self.leverage = []

    def public_post_info(self, request):
        return account_answer(request, self, tokens=self.spot, mode=self.mode)

    def amount_to_precision(self, symbol, amount):
        return f"{float(amount):.6f}"

    def set_leverage(self, leverage, symbol, params):
        self.leverage.append((symbol, leverage, params))

    def milliseconds(self):
        return 1_000

    def create_order(self, symbol, type, side, amount, price, params):
        self.orders.append((symbol, side, amount, params))
        return {"id": f"o{len(self.orders)}", "status": "closed", "filled": amount,
                "average": price, "fee": {"cost": 0.01, "currency": "USDC"}}


def _position(symbol, side, contracts):
    return {"symbol": symbol, "side": side, "contracts": contracts}


@pytest.fixture(autouse=True)
def low_minimums(monkeypatch):
    monkeypatch.setattr(book, "SHORT_LEVERAGE", 1)
    monkeypatch.setattr(book, "MIN_TRADE_USD", 1.0)
    monkeypatch.setattr(longs_module, "MIN_TRADE_USD", 1.0)


PRICES = {"BTC": 100_000.0, "SUI": 2.0, "SHIB": 0.00001, "XMR": 300.0}


# --- routing and planning --------------------------------------------------

def test_deep_spot_coins_go_to_spot_and_the_rest_to_a_perp():
    ex = FakeHyperliquid()
    assert route(ex, "BTC") == ("BTC/USDC", False)
    assert route(ex, "SUI") == ("SUI/USDC:USDC", True)
    # SOL is a spot coin, but this exchange lists no SOL spot pair.
    assert route(ex, "SOL") == ("SOL/USDC:USDC", True)
    assert route(ex, "XMR") is None


def test_buys_are_sized_in_usd_on_their_route():
    exits, entries, skipped = plan_longs(FakeHyperliquid(), {}, {"BTC": 0.01, "SHIB": 10_000_000.0},
                                         PRICES, set())

    assert exits == []
    assert skipped == []
    btc, shib = entries
    assert (btc.symbol, btc.perp, btc.usd) == ("BTC/USDC", False, pytest.approx(1_000.0))
    # $100 of SHIB is 10,000 kSHIB contracts at $0.01.
    assert (shib.symbol, shib.perp, shib.contracts) == ("KSHIB/USDC:USDC", True, pytest.approx(10_000.0))
    assert not shib.reduce_only


def test_sells_are_capped_at_what_the_market_holds():
    ex = FakeHyperliquid(spot={"UBTC": 0.005}, positions=[_position("SUI/USDC:USDC", "long", 50.0)])

    exits, _, _ = plan_longs(ex, {"BTC": 0.01, "SUI": 20.0}, {}, PRICES, set())

    btc, sui = exits
    assert (btc.symbol, btc.contracts, btc.reduce_only) == ("BTC/USDC", pytest.approx(0.005), False)
    assert (sui.symbol, sui.contracts, sui.reduce_only) == ("SUI/USDC:USDC", pytest.approx(20.0), True)
    assert not sui.closes


def test_a_dropped_perp_long_is_closed_whole_even_under_the_minimum():
    ex = FakeHyperliquid(positions=[_position("SUI/USDC:USDC", "long", 2.0)])  # $4

    exits, _, skipped = plan_longs(ex, {"SUI": 1.9}, {}, PRICES, {"SUI"})

    assert [(leg.symbol, leg.contracts) for leg in exits] == [("SUI/USDC:USDC", 2.0)]
    assert exits[0].closes
    assert skipped == []


def test_a_spot_remnant_under_the_minimum_is_dust(monkeypatch):
    monkeypatch.setattr(longs_module, "MIN_TRADE_USD", 10.0)
    ex = FakeHyperliquid(spot={"UBTC": 0.00005})  # $5

    exits, _, skipped = plan_longs(ex, {"BTC": 0.00005}, {}, PRICES, {"BTC"})

    assert exits == []
    assert skipped[0]["dust"]
    assert skipped[0]["symbol"] == "BTC/USDC"


def test_a_coin_hyperliquid_does_not_list_is_skipped():
    _, entries, skipped = plan_longs(FakeHyperliquid(), {}, {"XMR": 1.0}, PRICES, set())

    assert entries == []
    assert skipped == [{"symbol": "XMR", "side": "buy", "amount": 1.0, "skipped": True}]


# --- execution -------------------------------------------------------------

def test_exits_go_first_and_only_perp_entries_set_leverage():
    ex = FakeHyperliquid(spot={"UBTC": 0.01})
    exits, entries, _ = plan_longs(ex, {"BTC": 0.01}, {"SUI": 100.0}, PRICES, set())

    execute_legs(ex, exits, entries, dry_run=False)

    assert [(o[0], o[1], o[3]) for o in ex.orders] == [
        ("BTC/USDC", "sell", {}),
        ("SUI/USDC:USDC", "buy", {}),
    ]
    assert ex.leverage == [("SUI/USDC:USDC", 1, {"marginMode": "cross"})]


def test_spot_buys_perp_longs_and_shorts_share_the_free_usdc():
    ex = FakeHyperliquid(free_usdc=303.0)  # $300 after the 1% headroom
    _, entries, _ = plan_longs(ex, {}, {"BTC": 0.002, "SUI": 100.0}, PRICES, set())  # $200 + $200
    short = book.Leg("SOL/USDC:USDC", "sell", 2.0, 100.0, perp=True, short=True)    # $200

    results, unfunded = execute_legs(ex, [], entries + [short], dry_run=False)

    placed = {o[0]: o[2] for o in ex.orders}
    assert placed["BTC/USDC"] == pytest.approx(0.001, rel=1e-3)
    assert placed["SUI/USDC:USDC"] == pytest.approx(50.0, rel=1e-3)
    assert placed["SOL/USDC:USDC"] == pytest.approx(1.0, rel=1e-3)
    assert unfunded == pytest.approx(300.0, rel=1e-3)
    assert [r["short"] for r in results] == [False, False, True]


def test_an_open_rounded_down_under_the_minimum_is_dust_not_an_order():
    ex = FakeHyperliquid()
    ex.markets["ZEC/USDC:USDC"] = _market(905.0)
    ex.amount_to_precision = lambda symbol, amount: f"{int(amount * 100) / 100:.2f}"
    short = book.Leg("ZEC/USDC:USDC", "sell", 0.0115, 905.0, perp=True, short=True)  # $10.41

    results, _ = execute_legs(ex, [], [short], dry_run=False)

    assert ex.orders == []
    assert results[0]["dust"]
    assert results[0]["amount"] == pytest.approx(0.01)
    assert results[0]["min_usd"] == 10.0


def test_a_reduce_only_trim_rounded_under_the_minimum_is_dust_not_an_order():
    # Hyperliquid rejected exactly this: a 0.01 ZEC cover trimming a short it left open.
    ex = FakeHyperliquid()
    ex.markets["ZEC/USDC:USDC"] = _market(905.0)
    ex.amount_to_precision = lambda symbol, amount: f"{int(amount * 100) / 100:.2f}"
    cover = book.Leg("ZEC/USDC:USDC", "buy", 0.0115, 905.0, perp=True, short=True, reduce_only=True)

    results, _ = execute_legs(ex, [cover], [], dry_run=False)

    assert ex.orders == []
    assert results[0]["dust"]
    assert results[0]["amount"] == pytest.approx(0.01)


def test_a_whole_position_close_under_the_minimum_is_still_placed():
    ex = FakeHyperliquid()
    ex.markets["ZEC/USDC:USDC"] = _market(905.0)
    ex.amount_to_precision = lambda symbol, amount: f"{int(amount * 100) / 100:.2f}"
    cover = book.Leg("ZEC/USDC:USDC", "buy", 0.01, 905.0, perp=True, short=True,
                     reduce_only=True, closes=True)

    execute_legs(ex, [cover], [], dry_run=False)

    assert [(o[0], o[2]) for o in ex.orders] == [("ZEC/USDC:USDC", 0.01)]


def test_dry_run_counts_the_usdc_a_spot_sell_would_free():
    ex = FakeHyperliquid(spot={"UBTC": 0.01}, free_usdc=0.0)
    exits, entries, _ = plan_longs(ex, {"BTC": 0.01}, {"SUI": 100.0}, PRICES, set())

    results, unfunded = execute_legs(ex, exits, entries, dry_run=True)

    assert ex.orders == []
    assert unfunded == 0.0
    assert [r["dry_run"] for r in results] == [True, True]


def _precision(answer):
    """amount_to_precision that answers `answer` for SUI and rounds everything else as usual."""
    def amount_to_precision(symbol, amount):
        if symbol != "SUI/USDC:USDC":
            return f"{float(amount):.6f}"
        if isinstance(answer, Exception):
            raise answer
        return answer
    return amount_to_precision


@pytest.mark.parametrize("answer, error", [
    (ValueError("must be greater than minimum amount precision"), "must be greater than minimum"),
    ("0", "size below precision"),
])
def test_a_leg_that_cannot_be_sized_is_reported_and_the_rest_still_trade(answer, error):
    ex = FakeHyperliquid()
    ex.amount_to_precision = _precision(answer)
    _, entries, _ = plan_longs(ex, {}, {"SUI": 100.0, "BTC": 0.01}, PRICES, set())

    results, _ = execute_legs(ex, [], entries, dry_run=False)

    assert [(r["symbol"], error in (r.get("error") or "")) for r in results] == [
        ("SUI/USDC:USDC", True), ("BTC/USDC", False)]
    assert [order[0] for order in ex.orders] == ["BTC/USDC"]


def test_a_failed_balance_read_keeps_the_exits_already_placed():
    """The sell filled before the read failed; losing it would hide a real fill."""
    ex = FakeHyperliquid(spot={"UBTC": 0.01})
    exits, entries, _ = plan_longs(ex, {"BTC": 0.01}, {"SUI": 100.0}, PRICES, set())
    ex.public_post_info = MagicMock(side_effect=RuntimeError("503"))

    results, unfunded = execute_legs(ex, exits, entries, dry_run=False)

    assert [order[0] for order in ex.orders] == ["BTC/USDC"]
    assert [(r["symbol"], r.get("error")) for r in results] == [
        ("BTC/USDC", None), ("SUI/USDC:USDC", "Hyperliquid error: 503")]
    assert unfunded == 0.0


# --- balances and prices ---------------------------------------------------

def test_holdings_count_spot_tokens_and_long_perps_and_leave_shorts_in_usdc():
    spot = {"balances": [{"coin": "USDC", "total": "1000.0", "hold": "300.0"},
                         {"coin": "UBTC", "total": "0.01", "hold": "0.0"},
                         {"coin": "PURR", "total": "50.0", "hold": "0.0"}]}
    perp = {"assetPositions": [
        {"position": {"coin": "SUI", "szi": "100.0", "positionValue": "200.0"}},
        {"position": {"coin": "kSHIB", "szi": "5000.0", "positionValue": "50.0"}},
        {"position": {"coin": "ETH", "szi": "-0.05", "positionValue": "100.0"}},
    ]}

    held = holdings("unifiedAccount", perp, spot, {})

    assert held == pytest.approx({"BTC": 0.01, "SUI": 100.0, "SHIB": 5_000_000.0, "USDC": 750.0})


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_holdings_name_every_tracked_symbol_held_or_not(monkeypatch):
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(balance_module.requests, "post", lambda url, json, timeout: FakeResponse({
        "userAbstraction": "unifiedAccount",
        "clearinghouseState": {"assetPositions": [
            {"position": {"coin": "SUI", "szi": "10.0", "positionValue": "20.0", "marginUsed": "20.0"}}]},
        "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "500.0", "hold": "20.0"},
                                                {"coin": "UBTC", "total": "0.002", "hold": "0.0"}]},
    }[json["type"]]))
    monkeypatch.setattr(balance_module, "hyperliquid_lists", lambda symbol: True)
    b = Balance()

    held = b.holdings({"XMR"})

    assert (held["BTC"], held["SUI"], held["USDC"], held["XMR"]) == (0.002, 10.0, 480.0, 0.0)
    assert list(held) == [*Balance.TRACKED_SYMBOLS, "XMR"]
    assert b.degraded is False


def test_a_failed_read_is_degraded_not_empty(monkeypatch):
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")

    def down(url, json, timeout):
        raise RuntimeError("down")
    monkeypatch.setattr(balance_module.requests, "post", down)
    b = Balance()

    assert b.holdings({}) == dict.fromkeys(Balance.TRACKED_SYMBOLS, 0.0)
    assert b.degraded is True


def test_prices_come_from_the_perp_mids(monkeypatch):
    monkeypatch.setattr(prices_module.requests, "post", lambda url, json, timeout: FakeResponse(
        {"BTC": "100000.5", "kSHIB": "0.012", "@142": "100001.0"}))

    assert prices_module.fetch_prices(["BTC", "SHIB", "USDC"]) == pytest.approx(
        {"BTC": 100_000.5, "SHIB": 0.000012, "USDC": 1.0})
    with pytest.raises(prices_module.PriceFetchError, match="XMR"):
        prices_module.fetch_prices(["XMR"])


def test_markets_are_kept_for_an_hour_and_prices_are_not(monkeypatch):
    def exchange(*_):
        loads.append(1)
        return SimpleNamespace(session=MagicMock(), markets={
            "BTC/USDC": {"info": {"name": "@142", "midPx": "90000", "markPx": "90000"}},
            "SUI/USDC:USDC": {"info": {"name": "SUI", "midPx": "2", "markPx": "2"}}})
    loads, now = [], 1_000.0
    monkeypatch.setattr(pf, "create_hyperliquid", exchange)
    monkeypatch.setattr(pf.time, "monotonic", lambda: now)
    monkeypatch.setattr(prices_module, "_all_mids",
                        lambda dex=None: {"xyz:CL": "80"} if dex else {"BTC": "1", "@142": "100000.5"})
    p = pf.Portfolio.__new__(pf.Portfolio)

    assert book.mid_price(p._hyperliquid(), "BTC/USDC") == 90_000.0
    now += pf.MARKETS_TTL_SECONDS
    ex = p._hyperliquid()
    assert book.mid_price(ex, "BTC/USDC") == 100_000.5
    assert book.mid_price(ex, "SUI/USDC:USDC") is None, "the price it was loaded with is an old one"
    assert len(loads) == 1
    ex.session.close.assert_called_once()

    now += 1
    p._hyperliquid()
    assert len(loads) == 2


def test_perps_missing_from_the_second_read_stop_the_rebalance(hl_portfolio, monkeypatch):
    """The account is read again to plan the orders, and a short missing there would be opened twice."""
    ex = FakeHyperliquid(positions=[_position("SOL/USDC:USDC", "short", 10.0)])
    complete = ex.public_post_info

    def without_perps(request):
        answer = complete(request)
        return {**answer, "assetPositions": []} if request["type"] == "clearinghouseState" else answer
    monkeypatch.setattr(ex, "public_post_info", without_perps)
    monkeypatch.setattr("data.hyperliquid_account.time.sleep", lambda seconds: None)
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)

    out = hl_portfolio.execute_rebalance(dry_run=False)

    assert ex.orders == []
    assert "Failed to reach Hyperliquid" in out


# --- portfolio wiring ------------------------------------------------------

@pytest.fixture
def hl_portfolio(monkeypatch):
    monkeypatch.setattr(constants, "SHORTS_ENABLED", True)
    monkeypatch.setattr(pf, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(pf, "HYPERLIQUID_PRIVATE_KEY", "0xkey")
    monkeypatch.setattr(pf, "get_latest_signal_id", lambda: 1)
    monkeypatch.setattr(pf, "get_latest_allocations",
                        lambda: {"BTC": 20.0, "SUI": 20.0, "USDC": 50.0, "SOL": -10.0})
    recorded = []
    monkeypatch.setattr(pf, "record_trade", lambda **kw: recorded.append(kw))

    p = pf.Portfolio.__new__(pf.Portfolio)
    p.holdings = {"BTC": 0.0, "SUI": 0.0, "USDC": 10_000.0}
    p.targets = {"BTC": 20.0, "SUI": 20.0, "USDC": 60.0}
    p.balance = MagicMock()
    p.balance.degraded = False
    p.recorded = recorded
    monkeypatch.setattr(p, "update_portfolio", lambda: None)
    prices = {"BTC": 100_000.0, "SUI": 2.0, "USDC": 1.0, "WTI OIL": 80.0}
    monkeypatch.setattr(p, "fetch_live_data", lambda: (
        prices, {s: a * prices[s] for s, a in p.holdings.items()}, 10_000.0))
    monkeypatch.setattr(pf, "REBALANCE_RESERVE_PCT", 0.0)
    return p


def test_rebalance_trades_longs_and_shorts_on_hyperliquid(hl_portfolio, monkeypatch):
    ex = FakeHyperliquid()
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)

    out = hl_portfolio.execute_rebalance(dry_run=False)

    assert [(o[0], o[1]) for o in ex.orders] == [
        ("BTC/USDC", "buy"), ("SUI/USDC:USDC", "buy"), ("SOL/USDC:USDC", "sell")]
    assert "✅ BUY `0.02` BTC/USDC" in out
    assert "✅ BUY `1000.0` SUI/USDC:USDC" in out
    assert "✅ SHORT `10.0` SOL/USDC:USDC" in out
    assert len(hl_portfolio.recorded) == 3


def test_a_spot_sell_reaches_the_trade_history(hl_portfolio, monkeypatch):
    ex = FakeHyperliquid(spot={"UBTC": 0.05})
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)
    monkeypatch.setattr(pf, "get_latest_allocations", lambda: {"BTC": 20.0, "USDC": 80.0})
    hl_portfolio.holdings = {"BTC": 0.05, "USDC": 5_000.0}
    hl_portfolio.targets = {"BTC": 20.0, "USDC": 80.0}

    hl_portfolio.execute_rebalance(dry_run=False)

    assert [order[1:] for order in ex.orders] == [("sell", pytest.approx(0.03), {})]
    [row] = hl_portfolio.recorded
    assert (row["symbol"], row["side"], row["status"]) == ("BTC/USDC", "sell", "filled")
    assert (row["direction"], row["perp"], row["usd_value"]) == ("long", False, pytest.approx(3_000.0))


def test_a_dry_run_places_and_records_nothing(hl_portfolio, monkeypatch):
    ex = FakeHyperliquid()
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)

    out = hl_portfolio.execute_rebalance(dry_run=True)

    assert "Rebalance DRY RUN" in out
    assert "📋 BUY `0.02` BTC/USDC" in out
    assert (ex.orders, ex.leverage, hl_portfolio.recorded) == ([], [], [])


def test_a_non_unified_account_trades_nothing(hl_portfolio, monkeypatch):
    ex = FakeHyperliquid(mode="default")
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)

    out = hl_portfolio.execute_rebalance(dry_run=False)

    assert ex.orders == []
    assert "Hyperliquid account is not Unified" in out


def test_unfunded_buys_ask_for_a_deposit(hl_portfolio, monkeypatch):
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: FakeHyperliquid(free_usdc=0.0))

    out = hl_portfolio.execute_rebalance(dry_run=True)

    assert "🚧 Buys and shorts — not all opened, Hyperliquid is $5000.00 USDC short (deposit USDC there)" in out


def test_missing_hyperliquid_credentials_refuse_to_trade(hl_portfolio, monkeypatch):
    monkeypatch.setattr(pf, "HYPERLIQUID_PRIVATE_KEY", "")

    assert hl_portfolio.execute_rebalance(dry_run=True) == (
        "⚠️ Hyperliquid credentials not set — cannot execute trades.")


def test_the_api_wallet_key_is_redacted_from_replies(monkeypatch):
    import utils.command_handlers as ch
    monkeypatch.setattr(constants, "HYPERLIQUID_PRIVATE_KEY", "0xdeadbeefcafe")

    assert "0xdeadbeefcafe" not in ch._redact("signing failed for 0xdeadbeefcafe")


def test_a_unified_account_answered_as_raw_json_text_is_unified():
    """ccxt hands back '"unifiedAccount"', quotes included; read unparsed it is not unified,
    and the free USDC comes off the perp side, which a unified account reports as 0."""
    ex = FakeHyperliquid(free_usdc=1_000.0)

    assert book.account_state(ex)[0] == "unifiedAccount"
    assert book.free_margin(ex) == pytest.approx(1_000.0)


# --- oil, which trades on an exchange of its own ---------------------------

def test_an_oil_long_is_bought_trimmed_and_closed_as_a_perp():
    ex = FakeHyperliquid(positions=[_position(WTI, "long", 10.0)])
    prices = {"WTI OIL": 80.0}

    _, buys, _ = plan_longs(ex, {}, {"WTI OIL": 2.0}, prices, set())
    trims, _, _ = plan_longs(ex, {"WTI OIL": 4.0}, {}, prices, set())
    closes, _, _ = plan_longs(ex, {"WTI OIL": 9.9}, {}, prices, {"WTI OIL"})

    assert [(leg.symbol, leg.side, leg.contracts, leg.reduce_only) for leg in buys + trims + closes] == [
        (WTI, "buy", 2.0, False), (WTI, "sell", 4.0, True), (WTI, "sell", 10.0, True)]


def test_holdings_count_an_oil_long_and_nothing_else_on_its_exchange():
    spot = {"balances": [{"coin": "USDC", "total": "1000.0", "hold": "300.0"}]}
    oil = {"assetPositions": [
        {"position": {"coin": "xyz:CL", "szi": "2.5", "positionValue": "200.0"}},
        {"position": {"coin": "xyz:BRENTOIL", "szi": "-1.0", "positionValue": "90.0"}},
        {"position": {"coin": "xyz:TSLA", "szi": "3.0", "positionValue": "900.0"}},
    ]}

    assert holdings("unifiedAccount", {}, spot, oil) == pytest.approx({"WTI OIL": 2.5, "USDC": 800.0})


@pytest.mark.parametrize("tracked, hold, asked, wti, usdc", [
    ({"WTI OIL"}, 200.0, [None, "xyz"], 2.5, 300.0),
    (set(), 0.0, [None], None, 500.0),  # an outage there cannot stop a book without oil
])
def test_oil_positions_are_read_only_while_oil_is_tracked(monkeypatch, tracked, hold, asked, wti, usdc):
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    exchanges = []

    def post(url, json, timeout):
        if json["type"] != "clearinghouseState":
            return FakeResponse({
                "userAbstraction": "unifiedAccount",
                "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "500.0", "hold": str(hold)}]},
            }[json["type"]])
        exchanges.append(json.get("dex"))
        oil = {"position": {"coin": "xyz:CL", "szi": "2.5", "positionValue": "200.0", "marginUsed": "200.0"}}
        return FakeResponse({"assetPositions": [oil] if json.get("dex") else []})
    monkeypatch.setattr(balance_module.requests, "post", post)
    monkeypatch.setattr(balance_module, "hyperliquid_lists", lambda symbol: True)

    held = Balance().holdings(tracked)

    assert exchanges == asked
    assert (held.get("WTI OIL"), held["USDC"]) == (wti, usdc)


def test_oil_is_priced_on_the_exchange_it_trades_on(monkeypatch):
    exchanges = []

    def post(url, json, timeout):
        exchanges.append(json.get("dex"))
        return FakeResponse({"xyz:CL": "80.5"} if json.get("dex") else {"BTC": "100000.0"})
    monkeypatch.setattr(prices_module.requests, "post", post)

    assert prices_module.fetch_prices(["BTC"]) == {"BTC": 100_000.0}
    assert exchanges == [None]
    assert prices_module.fetch_prices(["BTC", "WTI OIL"]) == {"BTC": 100_000.0, "WTI OIL": 80.5}
    assert exchanges == [None, None, "xyz"]
    assert prices_module.hyperliquid_lists("WTI OIL") is True
    assert prices_module.hyperliquid_lists("BRENT OIL") is False


@pytest.mark.parametrize("side, held, signal, orders", [
    ("short", 0.0, {"WTI OIL": 20.0}, [("buy", 10.0, {"reduceOnly": True}), ("buy", 25.0, {})]),
    ("long", 10.0, {"WTI OIL": -20.0}, [("sell", 10.0, {"reduceOnly": True}), ("sell", 25.0, {})]),
    ("long", 25.0, {"WTI OIL": 20.0}, []),
])
def test_oil_that_changes_side_is_closed_before_it_opens(hl_portfolio, monkeypatch, side, held, signal, orders):
    """A held short is no holding: its weight is in the USDC."""
    ex = FakeHyperliquid(positions=[_position(WTI, side, held or 10.0)])
    monkeypatch.setattr(pf, "create_hyperliquid", lambda *a: ex)
    monkeypatch.setattr(pf, "get_latest_allocations", lambda: {"USDC": 80.0, **signal})
    hl_portfolio.holdings = {"WTI OIL": held, "USDC": 10_000.0 - held * 80.0}
    hl_portfolio.targets = {"WTI OIL": max(signal["WTI OIL"], 0.0), "USDC": 80.0}

    hl_portfolio.execute_rebalance(dry_run=False)

    assert [order[1:] for order in ex.orders] == orders
    assert {order[0] for order in ex.orders} <= {WTI}
