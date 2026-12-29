"""Tests for data.prices error semantics."""
import pytest
import requests

from data.prices import PriceFetchError, fetch_prices, hyperliquid_lists


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload or {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _answer(monkeypatch, response):
    """Make every price request answer `response`, or raise it."""
    def post(url, json, timeout):
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr("data.prices.requests.post", post)


UNREADABLE = [
    requests.ConnectionError("network down"),
    FakeResponse(status_code=429),
    FakeResponse(status_code=500),
    FakeResponse(ValueError("not JSON")),
    FakeResponse({}),
    FakeResponse({"BTC": "n/a"}),
]


@pytest.mark.parametrize("response", UNREADABLE[:5])
def test_fetch_prices_raises_when_hyperliquid_cannot_be_read(monkeypatch, response):
    _answer(monkeypatch, response)

    with pytest.raises(PriceFetchError, match="Hyperliquid price request failed"):
        fetch_prices(["BTC"])


def test_fetch_prices_raises_when_a_symbol_has_no_price(monkeypatch):
    _answer(monkeypatch, FakeResponse({"BTC": "100.0"}))

    with pytest.raises(PriceFetchError, match="missing prices for: ETH"):
        fetch_prices(["BTC", "ETH"])


@pytest.mark.parametrize("response", UNREADABLE)
def test_a_listing_is_unknown_not_denied_when_hyperliquid_cannot_be_read(monkeypatch, response):
    """Taken for "not listed", a coin the account holds would drop out of the total."""
    _answer(monkeypatch, response)

    assert hyperliquid_lists("BTC") is None
