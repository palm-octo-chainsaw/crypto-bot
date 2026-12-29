"""The login by hand in scripts/trw_login.py, without a browser."""
import os
import stat

import pytest

import scripts.trw_login as login


class FakePage:
    async def goto(self, url, wait_until=None, timeout=None):
        self.url = url


class FakeContext:
    def __init__(self):
        self.closed = False

    async def new_page(self):
        return FakePage()

    async def storage_state(self):
        return {"cookies": []}

    async def close(self):
        self.closed = True


class FakePlaywright:
    """Stands in for async_playwright() and the playwright and chromium it yields."""

    def __init__(self):
        self.chromium = self
        self.context = FakeContext()
        self.profile = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def launch_persistent_context(self, profile, **kwargs):
        self.profile = profile
        return self.context


@pytest.fixture
def chrome(monkeypatch):
    """Chrome calls made, with the windows closing at once."""
    calls = []
    monkeypatch.setattr(login.subprocess, "run", lambda command, **kwargs: calls.append(command))
    return calls


@pytest.fixture
def playwright(monkeypatch):
    fake = FakePlaywright()
    monkeypatch.setattr(login, "async_playwright", lambda: fake)

    async def loaded(page): pass
    monkeypatch.setattr(login, "_wait_for_channel_or_login", loaded)
    return fake


def _logged_out(monkeypatch, value):
    async def check(page):
        return value
    monkeypatch.setattr(login, "_is_logged_out", check)


@pytest.fixture
def paths(monkeypatch, tmp_path):
    """(profile, session file), neither of them there yet."""
    profile, session = tmp_path / "profile", tmp_path / "session" / "state.json"
    monkeypatch.setattr(login, "PROFILE_DIR", str(profile))
    monkeypatch.setattr(login, "SESSION_FILE", str(session))
    return profile, session


def test_main_saves_the_session_for_its_owner_only(chrome, playwright, monkeypatch, paths):
    _logged_out(monkeypatch, False)
    profile, session = paths

    login.main()

    assert f"--user-data-dir={profile}" in chrome[0]
    assert chrome[0][-1] == login.TRW_SIGNAL_URL
    assert playwright.profile == str(profile)
    assert session.read_text() == '{"cookies": []}'
    assert stat.S_IMODE(os.stat(session).st_mode) == 0o600
    assert not profile.exists(), "the profile holds the same login"
    assert playwright.context.closed


def test_main_replaces_an_expired_session_others_could_read(chrome, playwright, monkeypatch, paths):
    _logged_out(monkeypatch, False)
    session = paths[1]
    session.parent.mkdir()
    session.write_text('{"cookies": ["expired"], "origins": []}')
    session.chmod(0o644)

    login.main()

    assert session.read_text() == '{"cookies": []}'
    assert stat.S_IMODE(os.stat(session).st_mode) == 0o600


def test_main_saves_nothing_when_nobody_logged_in(chrome, playwright, monkeypatch, paths):
    _logged_out(monkeypatch, True)
    profile, session = paths

    with pytest.raises(SystemExit, match="Not logged in"):
        login.main()

    assert not session.exists()
    assert profile.exists(), "kept, so a second run picks up where this one stopped"
    assert playwright.context.closed
