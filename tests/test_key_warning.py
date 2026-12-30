"""The warning before the key the bot trades with expires."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import data.balance as balance_module
from data.balance import Balance
from utils import command_handlers as ch

# Private key 1, whose address is common knowledge.
KEY = "0x" + "1".zfill(64)
ADDRESS = "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf"


class Hyperliquid:
    """Answers for an account that also has a wallet the bot does not use, long expired."""

    def __init__(self):
        self.wallets = [{"name": "other", "address": "0x" + "ab" * 20, "validUntil": 0}]
        self.role = "missing"
        self.asked = []

    def add_the_bots_wallet(self, valid_for: timedelta):
        until = datetime.now(timezone.utc) + valid_for
        self.wallets.append({"name": "bot", "address": ADDRESS, "validUntil": int(until.timestamp() * 1000)})
        return f"{until:%Y-%m-%d %H:%M} UTC"

    def info(self, request_type, **params):
        self.asked.append((request_type, params))
        return {"extraAgents": self.wallets, "userRole": {"role": self.role}}[request_type]


@pytest.fixture
def hyperliquid(monkeypatch):
    fake = Hyperliquid()
    monkeypatch.setattr(Balance, "_hyperliquid_info", lambda self, *args, **params: fake.info(*args, **params))
    monkeypatch.setattr(balance_module, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xaccount")
    monkeypatch.setattr(balance_module, "HYPERLIQUID_PRIVATE_KEY", KEY)
    return fake


def test_a_key_is_fine_until_two_weeks_before_it_expires(hyperliquid):
    hyperliquid.add_the_bots_wallet(timedelta(days=14, minutes=1))
    assert Balance().key_problem() is None


@pytest.mark.parametrize("valid_for, problem", [
    (timedelta(days=13, hours=23), "The trading key expires on {}"),
    (timedelta(minutes=5), "The trading key expires on {}"),
    (timedelta(minutes=-5), "The trading key expired on {}"),
])
def test_the_date_is_named_from_then_on(hyperliquid, valid_for, problem):
    until = hyperliquid.add_the_bots_wallet(valid_for)
    assert Balance().key_problem() == problem.format(until)


@pytest.mark.parametrize("role, problem", [
    ("missing", "Hyperliquid does not know the trading key: it has expired or was removed"),
    ("agent", None),  # a wallet without a name
    ("user", None),   # the account's own key
])
def test_a_key_that_is_not_listed_is_asked_about(hyperliquid, role, problem):
    hyperliquid.role = role
    assert Balance().key_problem() == problem
    [(_, about_the_account), (_, about_the_key)] = hyperliquid.asked
    assert about_the_account == {}
    assert about_the_key["user"].lower() == ADDRESS.lower()


@pytest.mark.parametrize("missing", ["HYPERLIQUID_ACCOUNT_ADDRESS", "HYPERLIQUID_PRIVATE_KEY"])
def test_nothing_is_asked_without_credentials(hyperliquid, monkeypatch, missing):
    monkeypatch.setattr(balance_module, missing, "")
    assert Balance().key_problem() is None
    assert hyperliquid.asked == []


@pytest.fixture
def key_problem(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(ch, "portfolio", fake)
    return fake.balance.key_problem


@pytest.mark.asyncio
async def test_a_problem_is_said_in_the_chat(key_problem, fake_context):
    key_problem.return_value = "The trading key expires on 2027-05-09 12:00 UTC"
    await ch.check_key(fake_context)
    [message] = fake_context.bot.sent
    assert message.startswith("🔑 *The trading key expires on 2027-05-09 12:00 UTC*")
    assert "`HYPERLIQUID_PRIVATE_KEY`" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [{"return_value": None}, {"side_effect": RuntimeError("no answer")}])
async def test_a_valid_key_and_a_failed_check_are_not(key_problem, fake_context, caplog, outcome):
    key_problem.configure_mock(**outcome)
    await ch.check_key(fake_context)
    assert fake_context.bot.sent == []
    assert ("Could not check the trading key: no answer" in caplog.text) is ("side_effect" in outcome)
