"""Telling a logged-out page from the channel, and the timeouts of fetch_signal."""
import pytest
from playwright.async_api import TimeoutError as PwTimeout

import data.scraper as scraper
from data.scraper import _is_logged_out


class FakeFirst:
    def __init__(self, *, visible=False, text="", wait_for_exc=None):
        self._visible = visible
        self._text = text
        self._wait_for_exc = wait_for_exc

    async def wait_for(self, state=None, timeout=None):
        if self._wait_for_exc is not None:
            raise self._wait_for_exc
    async def click(self, force=False, timeout=None): pass
    async def fill(self, value): pass
    async def is_visible(self): return self._visible
    async def inner_text(self): return self._text


class FakeLocator:
    def __init__(self, *, count=1, visible=False, text="", wait_for_exc=None):
        self._count = count
        self.first = FakeFirst(visible=visible, text=text, wait_for_exc=wait_for_exc)

    async def count(self): return self._count


class _LoggedOutPage:
    """Fake page for _is_logged_out: scripts url + which login signals are present."""

    def __init__(self, *, url, heading=False, password_visible=False):
        self.url = url
        self._heading = heading
        self._password_visible = password_visible

    def get_by_text(self, text, exact=False):
        present = self._heading and "Log In To The Real World" in text
        return FakeLocator(count=1 if present else 0)

    def locator(self, selector):
        if 'input[type="password"]' in selector:
            return FakeLocator(
                count=1 if self._password_visible else 0,
                visible=self._password_visible,
            )
        return FakeLocator(count=0)


CHAT_URL = "https://app.jointherealworld.com/chat/01GGD/01H83"


@pytest.mark.asyncio
async def test_is_logged_out_when_redirected_off_chat_route():
    page = _LoggedOutPage(url="https://app.jointherealworld.com/login/auth")
    assert await _is_logged_out(page) is True


@pytest.mark.asyncio
async def test_is_logged_out_when_login_heading_present():
    page = _LoggedOutPage(url=CHAT_URL, heading=True)
    assert await _is_logged_out(page) is True


@pytest.mark.asyncio
async def test_is_logged_out_when_password_input_visible():
    page = _LoggedOutPage(url=CHAT_URL, password_visible=True)
    assert await _is_logged_out(page) is True


@pytest.mark.asyncio
async def test_is_logged_in_on_chat_route_without_login_signals():
    page = _LoggedOutPage(url=CHAT_URL)
    assert await _is_logged_out(page) is False


class _FakeBrowser:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeFetchPage:
    def __init__(self):
        self.screenshots = []

    async def wait_for_timeout(self, ms): pass
    async def screenshot(self, path=None, full_page=False):
        self.screenshots.append(path)


class _FakeAsyncPlaywright:
    async def __aenter__(self): return object()
    async def __aexit__(self, *exc): return False


def _fake_async_playwright():
    return _FakeAsyncPlaywright()


@pytest.mark.asyncio
async def test_fetch_signal_timeout_without_page_reports_no_screenshot(monkeypatch):
    """If the timeout happens before a page exists, fetch_signal re-raises without a screenshot."""
    monkeypatch.setattr(scraper, "async_playwright", _fake_async_playwright)

    async def boom(p):
        raise PwTimeout("form never loaded")

    monkeypatch.setattr(scraper, "_open_channel", boom)

    with pytest.raises(RuntimeError) as exc:
        await scraper.fetch_signal()
    assert "TRW page timed out" in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_signal_timeout_with_page_saves_screenshot(monkeypatch):
    """A timeout after the page is ready saves a screenshot and closes the browser."""
    monkeypatch.setattr(scraper, "async_playwright", _fake_async_playwright)
    browser = _FakeBrowser()
    page = _FakeFetchPage()

    async def opener(p):
        return browser, object(), page

    async def jumper(pg):
        raise PwTimeout("jump failed")

    monkeypatch.setattr(scraper, "_open_channel", opener)
    monkeypatch.setattr(scraper, "_jump_to_latest", jumper)

    with pytest.raises(RuntimeError):
        await scraper.fetch_signal()
    assert page.screenshots, "should screenshot when a page is available at timeout"
    assert browser.closed, "browser should be closed in the finally block"


@pytest.mark.asyncio
async def test_fetch_signal_tolerates_screenshot_failure(monkeypatch):
    """fetch_signal still raises the timeout RuntimeError even if the screenshot save fails."""
    monkeypatch.setattr(scraper, "async_playwright", _fake_async_playwright)
    browser = _FakeBrowser()
    page = _FakeFetchPage()

    async def boom(path=None, full_page=False):
        raise RuntimeError("screenshot backend unavailable")

    page.screenshot = boom

    async def opener(p):
        return browser, object(), page

    async def jumper(pg):
        raise PwTimeout("jump failed")

    monkeypatch.setattr(scraper, "_open_channel", opener)
    monkeypatch.setattr(scraper, "_jump_to_latest", jumper)

    with pytest.raises(RuntimeError) as exc:
        await scraper.fetch_signal()
    assert "TRW page timed out" in str(exc.value)
    assert browser.closed
