"""Which symbols data/balance reads."""
import pytest

import data.balance as balance_module
from data.balance import Balance


# --- symbols a signal adds -------------------------------------------------

@pytest.fixture
def xmr_account(monkeypatch):
    """An account holding 3 XMR, which is in no static list."""
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(Balance, "_hyperliquid_state", lambda self: ("unifiedAccount", {"assetPositions": [
        {"position": {"coin": "XMR", "szi": "3.0", "positionValue": "900.0"}}]},
        {"balances": [{"coin": "USDC", "total": "1000.0", "hold": "900.0"}]}, {}))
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
