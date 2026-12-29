"""Which symbols data/balance reads, and the leverage tokens /leverage shows off Arbitrum."""
import pytest

import data.balance as balance_module
from data.balance import Balance

ADDRESS = "0x0000000000000000000000000000000000000001"


# --- symbols a signal adds -------------------------------------------------

@pytest.fixture
def xmr_account(monkeypatch):
    """An account holding 3 XMR, which is in no static list."""
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(Balance, "_hyperliquid_state", lambda self: ("unifiedAccount", {"assetPositions": [
        {"position": {"coin": "XMR", "szi": "3.0", "positionValue": "900.0"}}]},
        {"balances": [{"coin": "USDC", "total": "1000.0", "hold": "900.0"}]}))
    return Balance()


def test_a_signal_token_is_tracked_once_hyperliquid_lists_it(monkeypatch, xmr_account):
    asked = []
    monkeypatch.setattr(balance_module, "hyperliquid_lists",
                        lambda symbol: asked.append(symbol) or symbol == "XMR")

    held = xmr_account.holdings({"XMR": 20.0, "FOMC": 3.0, "BTC": 50.0, "USDC": 27.0})

    assert asked == ["FOMC", "XMR"], "static symbols are never checked"
    assert held["XMR"] == pytest.approx(3.0)
    assert "FOMC" not in held, "an unlisted token is left to the untracked-target notice"
    assert list(held) == [*Balance.TRACKED_SYMBOLS, "XMR"]

    assert "XMR" in xmr_account.holdings({"XMR": 0.0, "FOMC": 3.0}), "a 0% target is still held until sold"
    assert asked == ["FOMC", "XMR"], "listings are cached"


def test_a_failed_listing_check_is_degraded_and_retried(monkeypatch, xmr_account):
    """Dropping a held token on a network blip would size every other leg against a
    smaller portfolio, so the read is flagged incomplete instead."""
    answers = iter([None, True])
    monkeypatch.setattr(balance_module, "hyperliquid_lists", lambda symbol: next(answers))

    assert "XMR" not in xmr_account.holdings({"XMR": 20.0})
    assert xmr_account.degraded

    assert xmr_account.holdings({"XMR": 20.0})["XMR"] == pytest.approx(3.0)
    assert not xmr_account.degraded


# --- leverage tokens on Arbitrum -------------------------------------------

class FakeCall:
    def __init__(self, value):
        self._value = value

    def call(self):
        return self._value


class FakeContract:
    def __init__(self, balance=2_500_000, decimals=6):
        self.functions = self
        self._balance = balance
        self._decimals = decimals

    def balanceOf(self, address):
        return FakeCall(self._balance)

    def decimals(self):
        return FakeCall(self._decimals)


class FakeWeb3Instance:
    def __init__(self):
        self.eth = self

    def is_connected(self):
        return True

    def contract(self, address=None, abi=None):
        return FakeContract()


TOKEN = Balance.LEVERAGE_TOKENS["BTCBULL2X"]


def test_an_unreachable_arbitrum_never_blocks_a_rebalance(monkeypatch):
    """Only /leverage reads it; the book is on Hyperliquid."""
    class UnreachableWeb3:
        def __init__(self, provider):
            pass

        @staticmethod
        def HTTPProvider(url, request_kwargs=None):
            return url

        @staticmethod
        def to_checksum_address(address):
            return address

        def is_connected(self):
            return False

    monkeypatch.setattr(balance_module, "Web3", UnreachableWeb3)
    balance = Balance()

    assert balance.get_leverage_balance() == dict.fromkeys(Balance.LEVERAGE_TOKENS, 0.0)
    assert not balance.degraded


def test_w3_reuses_a_connected_instance():
    balance = Balance()
    balance._w3 = connected = FakeWeb3Instance()

    assert balance.w3 is connected


def test_leverage_balance_reads_every_tracked_token(monkeypatch):
    seen = []
    monkeypatch.setattr(Balance, "_get_erc20_balance",
                        lambda self, address: seen.append(address) or 1.5)

    result = Balance().get_leverage_balance()

    assert set(result) == set(Balance.LEVERAGE_TOKENS)
    assert seen == list(Balance.LEVERAGE_TOKENS.values())
    assert all(value == 1.5 for value in result.values())


def test_erc20_balance_scales_by_decimals_and_caches_the_contract(monkeypatch):
    monkeypatch.setattr(balance_module, "META_MASK", ADDRESS)
    balance = Balance()
    balance._w3 = FakeWeb3Instance()

    assert balance._get_erc20_balance(TOKEN) == 2.5
    assert balance._get_erc20_balance(TOKEN) == 2.5
    assert len(balance._contracts) == 1


def test_a_failed_token_read_counts_as_zero(monkeypatch):
    def boom(self, token_contract):
        raise RuntimeError("rpc timeout")
    monkeypatch.setattr(Balance, "_get_contract", boom)

    assert Balance()._get_erc20_balance(TOKEN) == 0.0
