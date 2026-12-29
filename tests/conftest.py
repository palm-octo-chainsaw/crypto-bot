import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Read before any test imports constants, which loads .env: the database named there is
# the bot's own, and no test should run in it.
DATABASE_URL = os.getenv("DATABASE_URL")


@pytest.fixture(scope="session")
def database_url(tmp_path_factory):
    """The Postgres DATABASE_URL names, as in CI, or else one that lives for this run only."""
    if DATABASE_URL:
        yield DATABASE_URL
        return
    import pixeltable_pgserver

    data = tmp_path_factory.mktemp("postgres")
    with pixeltable_pgserver.get_server(data, cleanup_mode="delete") as server:
        yield server.get_uri()


class FakeBot:
    def __init__(self):
        self.sent = []
        self.commands = []

    async def send_message(self, chat_id, text, parse_mode=None):
        self.sent.append(text)

    async def set_my_commands(self, commands):
        self.commands = commands


class FakeJob:
    def __init__(self, name, callback, job_kwargs):
        self.name = name
        self.callback = callback
        self.job_kwargs = job_kwargs
        self.removed = False

    def schedule_removal(self):
        self.removed = True


class FakeJobQueue:
    def __init__(self):
        self.jobs = []

    def get_jobs_by_name(self, name):
        return tuple(j for j in self.jobs if j.name == name and not j.removed)

    def run_repeating(self, callback, interval, first=0, name=None, job_kwargs=None):
        job = FakeJob(name, callback, job_kwargs)
        self.jobs.append(job)
        return job


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()
        self.job_queue = FakeJobQueue()
        self.args = []


class FakeMessage:
    def __init__(self):
        self.replies = []
        self.failure = None

    async def reply_text(self, text, **kwargs):
        if self.failure is not None:
            raise self.failure
        self.replies.append(text)


class FakeUpdate:
    def __init__(self):
        self.message = FakeMessage()
        self.effective_message = self.message


@pytest.fixture
def fake_context():
    return FakeContext()


@pytest.fixture
def fake_message():
    return FakeMessage()


@pytest.fixture
def fake_update():
    return FakeUpdate()


@pytest.fixture(autouse=True)
def reset_command_handler_state(monkeypatch):
    """Reset module-level state in utils.command_handlers before each test."""
    import constants
    import portfolio
    from utils import command_handlers as ch

    monkeypatch.setattr(ch, "_credentials_invalid", False)
    monkeypatch.setattr(ch, "_rate_limit_until", None)
    monkeypatch.setattr(ch, "_scrape_failure_count", 0)
    monkeypatch.setattr(ch, "_poll_failure_count", 0)
    monkeypatch.setattr(ch, "_poll_success_count", 0)
    monkeypatch.setattr(ch, "_last_poll_time", None)
    monkeypatch.setattr(ch, "_last_poll_status", "")
    monkeypatch.setattr(ch, "CHAT_ID", "123")
    monkeypatch.setattr(ch, "_discord_status", "not yet posted")
    monkeypatch.setattr(ch, "_untraded_alerted", False)
    monkeypatch.setattr(ch, "_outbox", [])
    monkeypatch.setattr(ch, "_account_busy_since", None)
    # The pending mark lives in the database, which only the tests that ask for one have.
    monkeypatch.setattr(ch, "signal_is_pending", lambda: False)
    monkeypatch.setattr(ch, "mark_signal_traded", lambda: None)
    monkeypatch.setattr(portfolio, "mark_signal_traded", lambda: None)
    # So do the puller's state and the last snapshot, which a rebalance compares the account with.
    monkeypatch.setattr(ch, "get_setting", lambda key: None)
    monkeypatch.setattr(ch, "set_setting", lambda key, value: None)
    monkeypatch.setattr(portfolio, "has_collapsed", lambda total_value_usd: False)
    # .env may hold a real webhook; no test should ever post to it.
    monkeypatch.setattr(constants, "DISCORD_WEBHOOK_URL", "")


@pytest.fixture(autouse=True)
def usd_display(monkeypatch):
    """Show values in USD, so no test reads the settings table or fetches a rate."""
    from data import fx
    monkeypatch.setattr(fx, "_selected", "USD")
    monkeypatch.setattr(fx, "_rates", {})
    monkeypatch.setattr(fx, "_failed_at", {})
