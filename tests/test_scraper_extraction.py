"""Signal parsing, message extraction and channel/session handling in data/scraper."""
import asyncio
import os
from datetime import datetime, timezone

import pytest
from playwright.async_api import Error as PwError, TimeoutError as PwTimeout

import data.scraper as scraper
from data.scraper import AmbiguousSignalError, parse_signal


# --- fakes -----------------------------------------------------------------

class FakeHandle:
    """One resolved element: text, visibility and click/typing are all no-ops."""

    def __init__(self, text="", visible=True, on_click=None):
        self._text = text
        self._visible = visible
        self._on_click = on_click
        self.clicks = 0

    async def wait_for(self, state=None, timeout=None): pass

    async def click(self, force=False, timeout=None):
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    async def fill(self, value): pass
    async def is_visible(self): return self._visible
    async def inner_text(self): return self._text


class MissingHandle:
    """What ``.first`` resolves to when nothing matches: waiting for it times out."""

    async def wait_for(self, state=None, timeout=None):
        raise PwTimeout(f"no element within {timeout}ms")


class FakeLocator:
    def __init__(self, handles=None, count=None, visible=True, text="", on_click=None):
        if handles is None:
            handles = [FakeHandle(text=text, visible=visible, on_click=on_click)
                       for _ in range(count if count is not None else 1)]
        self._handles = handles

    async def count(self):
        return len(self._handles)

    @property
    def first(self):
        return self._handles[0] if self._handles else MissingHandle()

    @property
    def last(self):
        return self._handles[-1]

    def nth(self, index):
        return self._handles[index]




def _message_id(posted="2026-04-07 10:30"):
    """A ULID posted at that UTC minute: its time in base 32, then its random part."""
    millis = int(datetime.fromisoformat(posted).replace(tzinfo=timezone.utc).timestamp() * 1000)
    digits = ""
    for _ in range(10):
        millis, digit = divmod(millis, 32)
        digits = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"[digit] + digits
    return digits + "RT0Z2D124V6HX490"


class FakeMessage:
    """A chat message element: its ID and its body span."""

    def __init__(self, body="", message_id=None, body_raises=False,
                 body_error="Node is not an HTMLElement"):
        self._body = body
        self._message_id = message_id
        self._body_raises = body_raises
        self._body_error = body_error

    def locator(self, selector):
        if "custom-break-words" in selector:
            if self._body_raises:
                raise_handle = FakeHandle()

                async def boom():
                    raise ValueError(self._body_error)
                raise_handle.inner_text = boom
                return FakeLocator(handles=[raise_handle])
            return FakeLocator(handles=[FakeHandle(text=self._body)])
        return FakeLocator(handles=[])

    async def inner_text(self):
        return self._body

    async def get_attribute(self, name):
        return self._message_id if name == "data-message-id" else None


class FakeChannelPage:
    """A loaded channel page for _extract_signal / _jump_to_latest / _open_channel."""

    def __init__(self, *, messages=None, body_text="", url=scraper.TRW_SIGNAL_URL,
                 texts=(), goto_raises=None):
        self.messages = list(messages or [])
        self.body_text = body_text
        self.url = url
        self.texts = dict(texts)          # visible get_by_text() labels -> count
        self.screenshots = []
        self.gotos = []
        self.waits = []
        self.clicked = []
        self._goto_raises = goto_raises

    def locator(self, selector):
        if selector == scraper.JUMP_BUTTON:
            return self.get_by_text("See present")
        if "message" in selector:
            return FakeLocator(handles=self.messages)
        return FakeLocator(handles=[])

    def get_by_text(self, text, exact=False):
        count = self.texts.get(text, 0)
        return FakeLocator(handles=[
            FakeHandle(text=text, on_click=lambda label=text: self.clicked.append(label))
            for _ in range(count)
        ])

    async def inner_text(self, selector):
        return self.body_text

    async def goto(self, url, wait_until=None, timeout=None):
        if self._goto_raises is not None:
            raise self._goto_raises
        self.gotos.append(url)

    async def wait_for_timeout(self, ms):
        self.waits.append(ms)

    async def screenshot(self, path=None, full_page=False):
        self.screenshots.append(path)


class FakeBrowser:
    def __init__(self, page):
        self.page = page
        self.closed = False
        self.contexts = []

    async def new_context(self, **kwargs):
        context = FakeContext(self.page, kwargs)
        self.contexts.append(context)
        return context

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page, kwargs):
        self.page = page
        self.kwargs = kwargs

    async def new_page(self):
        return self.page


class FakeChromium:
    def __init__(self, pages, sandbox=True):
        self._pages = list(pages)
        self._sandbox = sandbox
        self.browsers = []
        self.sandboxed = []

    async def launch(self, headless=True, chromium_sandbox=False):
        self.sandboxed.append(chromium_sandbox)
        if chromium_sandbox and not self._sandbox:
            raise PwError("Target page, context or browser has been closed\n[FATAL] No usable sandbox!")
        browser = FakeBrowser(self._pages.pop(0))
        self.browsers.append(browser)
        return browser


class FakePlaywright:
    def __init__(self, *pages):
        self.chromium = FakeChromium(pages)


SIGNAL = """RSPS Signal:
40% BTC
30% ETH
30% CASH
Executive Summary
ignored 99% BTC
"""


# --- parse_signal ----------------------------------------------------------

def test_parse_signal_maps_cash_to_usdc():
    assert parse_signal(SIGNAL) == {"BTC": 40.0, "ETH": 30.0, "USDC": 30.0}


def test_parse_signal_keeps_new_tickers_but_not_prose():
    """A coin outside KNOWN_TOKENS is kept so Hyperliquid can decide whether it trades;
    lowercase words caught by the case-insensitive line pattern are not tickers."""
    text = "RSPS Signal:\n50% BTC\n10% of the book\n50% TAO"
    assert parse_signal(text) == {"BTC": 50.0, "TAO": 50.0}


def test_parse_signal_ignores_ticker_shapes_that_are_not_tickers():
    text = "RSPS Signal:\n60% BTC\n5% X\n5% 2026\n40% ETH"
    assert parse_signal(text) == {"BTC": 60.0, "ETH": 40.0}


def test_parse_signal_aggregates_duplicate_symbols():
    """Cash and stables on separate lines both land on USDC and must add up."""
    text = "RSPS Signal:\n60% BTC\n20% CASH\n20% STABLES"
    assert parse_signal(text) == {"BTC": 60.0, "USDC": 40.0}


def test_parse_signal_returns_empty_without_the_marker():
    assert parse_signal("no signal here, 50% BTC") == {}


def test_parse_signal_returns_empty_when_allocations_sum_to_zero():
    assert parse_signal("RSPS Signal:\n0% BTC\n0% ETH") == {}


@pytest.mark.parametrize("text", [
    "RSPS Signal:\n100% BTC\n100% ETH",
    "RSPS Signal:\n40% BTC\n20% ETH",
    "Reminder: the RSPS signal is late today. We cut 10% SOL yesterday.",
], ids=["counted twice", "partly unread", "only about a signal"])
def test_parse_signal_refuses_a_total_that_is_not_a_whole_portfolio(text):
    """Scaled to 100% instead, the last one put everything into SOL."""
    with pytest.raises(AmbiguousSignalError, match="not a whole portfolio"):
        parse_signal(text)


def test_parse_signal_keeps_a_total_inside_the_tolerance():
    result = parse_signal("RSPS Signal:\n50% BTC\n46% ETH")
    assert result == {"BTC": 50.0, "ETH": 46.0}


def test_parse_signal_reads_the_last_section_of_a_correction():
    """Corrections quote the original at the top — the live allocation is the last one."""
    text = ("RSPS Signal:\n90% BTC\n10% ETH\n"
            "———\nCorrection below\n"
            "RSPS Signal:\n60% BTC\n40% ETH")
    assert parse_signal(text) == {"BTC": 60.0, "ETH": 40.0}


# --- _posted_at -------------------------------------------------------------

def test_posted_at_reads_the_time_in_a_message_id():
    assert scraper._posted_at("01MAZHSRJ7RT0Z2D124V6HX490") == "2026-12-29 00:04"


@pytest.mark.parametrize("message_id", [None, "", "12345", "81MAZHSRJ7RT0Z2D124V6HX490"])
def test_posted_at_is_none_for_an_id_that_is_not_a_ulid(message_id):
    assert scraper._posted_at(message_id) is None


# --- message extraction ----------------------------------------------------

@pytest.mark.asyncio
async def test_message_body_text_falls_back_to_the_element():
    class NoBodySpan(FakeMessage):
        def locator(self, selector):
            return FakeLocator(handles=[])

    assert await scraper._message_body_text(NoBodySpan(body="whole element")) == "whole element"


@pytest.mark.asyncio
async def test_message_body_text_treats_non_html_nodes_as_empty():
    """inner_text raises on a node that is not HTML, such as an SVG icon."""
    assert await scraper._message_body_text(FakeMessage(body_raises=True)) == ""


@pytest.mark.asyncio
async def test_message_body_text_raises_other_read_failures():
    """Treating a real message as empty would let the scan return an older signal."""
    detached = FakeMessage(body_raises=True, body_error="Element is detached from DOM")
    with pytest.raises(ValueError, match="detached"):
        await scraper._message_body_text(detached)


@pytest.mark.asyncio
async def test_extract_signal_reads_the_newest_matching_message():
    page = FakeChannelPage(messages=[
        FakeMessage(body="RSPS Signal:\n90% BTC\n10% ETH", message_id=_message_id("2026-04-06 10:30")),
        FakeMessage(body="chatter"),
        FakeMessage(body=SIGNAL, message_id=_message_id("2026-04-07 10:30")),
    ])

    allocations, signal_time = await scraper._extract_signal(page)

    assert allocations == {"BTC": 40.0, "ETH": 30.0, "USDC": 30.0}
    assert signal_time == "2026-04-07 10:30"


@pytest.mark.asyncio
async def test_extract_signal_scans_the_oldest_of_the_newest_twenty():
    """The 20th-newest message is inside the scan window, not skipped at its edge."""
    page = FakeChannelPage(messages=[FakeMessage(body=SIGNAL, message_id=_message_id())]
                           + [FakeMessage(body="chatter") for _ in range(19)])

    _, signal_time = await scraper._extract_signal(page)

    assert signal_time == "2026-04-07 10:30"


@pytest.mark.asyncio
async def test_extract_signal_ignores_signals_outside_the_messages():
    """Notifications quote past signals; trading one would undo the latest."""
    page = FakeChannelPage(messages=[FakeMessage(body="chatter")], body_text=SIGNAL)

    with pytest.raises(RuntimeError, match="Could not find RSPS signal"):
        await scraper._extract_signal(page)


@pytest.mark.asyncio
async def test_extract_signal_recognises_a_signal_titled_by_book():
    """Its only "RSPS Signal" is the net one, below the two books that are traded."""
    text = "RSPS Long Signal:\n10% BTC\nRSPS Short Signal:\nNo positions\n"
    page = FakeChannelPage(messages=[FakeMessage(body=SIGNAL), FakeMessage(body=text)])

    allocations, _ = await scraper._extract_signal(page)

    assert allocations == {"BTC": 10.0, "USDC": 90.0}


@pytest.mark.asyncio
async def test_wait_for_channel_tolerates_a_page_that_shows_neither():
    """What the page is showing instead is for the checks that follow to say."""
    await scraper._wait_for_channel_or_login(FakeChannelPage())


@pytest.mark.asyncio
async def test_extract_signal_screenshots_when_nothing_matches():
    page = FakeChannelPage(messages=[FakeMessage(body="chatter")], body_text="nothing here")

    with pytest.raises(RuntimeError, match="Could not find RSPS signal"):
        await scraper._extract_signal(page)

    assert page.screenshots == [scraper.DEBUG_SCREENSHOT]


@pytest.mark.asyncio
async def test_extract_signal_raises_when_allocations_do_not_parse():
    page = FakeChannelPage(messages=[FakeMessage(body="RSPS Signal: postponed this week")])

    with pytest.raises(RuntimeError, match="could not parse allocations"):
        await scraper._extract_signal(page)


# --- device limit and banners ---------------------------------------------

@pytest.mark.asyncio
async def test_handle_device_limit_logs_out_old_sessions():
    page = FakeChannelPage(texts={"Device Limit Reached": 1})
    clicked = []

    class LogoutPage(FakeChannelPage):
        def locator(self, selector):
            if "Logout" in selector:
                return FakeLocator(handles=[FakeHandle(on_click=lambda: clicked.append("logout"))
                                            for _ in range(2)])
            if "lucide-x" in selector:
                return FakeLocator(handles=[FakeHandle(on_click=lambda: clicked.append("close"))])
            return FakeLocator(handles=[])

    page = LogoutPage(texts={"Device Limit Reached": 1})

    cleared = await scraper._handle_device_limit(page)

    # Five passes at the modal, then the close button.
    assert clicked.count("logout") == 5
    assert clicked[-1] == "close"
    assert cleared is False, "the modal never went away"


@pytest.mark.asyncio
async def test_handle_device_limit_stops_when_the_modal_is_gone():
    page = FakeChannelPage(texts={})

    assert await scraper._handle_device_limit(page) is True
    assert page.clicked == []


@pytest.mark.asyncio
async def test_handle_device_limit_stops_without_logout_buttons():
    """Modal present but no buttons to click — bail out instead of looping."""
    page = FakeChannelPage(texts={"Device Limit Reached": 1})

    await scraper._handle_device_limit(page)

    assert page.clicked == []


@pytest.mark.asyncio
async def test_handle_device_limit_tolerates_a_stuck_close_button():
    class StuckClosePage(FakeChannelPage):
        def locator(self, selector):
            if "lucide-x" in selector:
                handle = FakeHandle()

                async def boom(force=False, timeout=None):
                    raise RuntimeError("intercepted")
                handle.click = boom
                return FakeLocator(handles=[handle])
            return FakeLocator(handles=[])

    await scraper._handle_device_limit(StuckClosePage(texts={}))


@pytest.mark.asyncio
async def test_jump_to_latest_clicks_the_banner():
    page = FakeChannelPage(texts={"See present": 1})

    await scraper._jump_to_latest(page)

    assert page.clicked == ["See present"]


@pytest.mark.asyncio
async def test_jump_to_latest_does_nothing_without_the_banner():
    page = FakeChannelPage(texts={})

    await scraper._jump_to_latest(page)

    assert page.clicked == []


@pytest.mark.asyncio
async def test_jump_to_latest_waits_for_a_banner_that_renders_late():
    """A slow load shows old history before the banner exists; waiting must still catch it."""
    page = FakeChannelPage()
    banner = FakeHandle(text="See present",
                        on_click=lambda: page.clicked.append("See present"))
    waits = []

    class LateBanner(FakeLocator):
        async def count(self):
            return 0

    async def render_while_waiting(state=None, timeout=None):
        waits.append((state, timeout))
    banner.wait_for = render_while_waiting
    page.locator = lambda selector: LateBanner(handles=[banner])

    await scraper._jump_to_latest(page)

    assert waits == [("visible", scraper.BANNER_WAIT_MS)]
    assert page.clicked == ["See present"]


# --- _launch ----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("allowed, tried", [(True, [True]), (False, [True, False])])
async def test_the_browser_runs_in_its_sandbox_where_the_host_allows_it(caplog, allowed, tried):
    """Without one it still has to run: no browser means no signals."""
    playwright = FakePlaywright("page")
    playwright.chromium._sandbox = allowed

    await scraper._launch(playwright)

    assert playwright.chromium.sandboxed == tried
    assert ("runs without" in caplog.text) is not allowed


# --- _open_channel ---------------------------------------------------------

@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(scraper, "SESSION_DIR", str(tmp_path / "session"))
    return tmp_path / "session"


def _write_session(session_dir):
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "state.json").write_text("{}")


@pytest.mark.asyncio
async def test_open_channel_reuses_a_live_session(monkeypatch, session_dir):
    _write_session(session_dir)
    monkeypatch.setattr(scraper, "_is_logged_out", _async_returning(False))

    page = FakeChannelPage()
    playwright = FakePlaywright(page)

    browser, context, opened = await scraper._open_channel(playwright)

    assert opened is page
    assert browser.closed is False
    assert context.kwargs["storage_state"] == os.path.join(
        os.path.abspath(str(session_dir)), "state.json")


@pytest.mark.asyncio
async def test_open_channel_renders_the_page_in_utc_and_en_us(monkeypatch, session_dir):
    """The page is localized, and its buttons are found by their English text."""
    _write_session(session_dir)

    _, context, _ = await scraper._open_channel(FakePlaywright(FakeChannelPage()))

    assert context.kwargs["timezone_id"] == "UTC"
    assert context.kwargs["locale"] == "en-US"


@pytest.mark.asyncio
async def test_open_channel_asks_for_a_login_when_the_session_expired(session_dir):
    """The form it is sent to verifies a human, so nothing is typed into it."""
    _write_session(session_dir)
    playwright = FakePlaywright(FakeChannelPage(url="https://app.jointherealworld.com/login/auth"))

    with pytest.raises(scraper.TRWLoginRequiredError, match="expired.*scripts.trw_login"):
        await scraper._open_channel(playwright)

    assert playwright.chromium.browsers[0].closed is True


@pytest.mark.asyncio
async def test_open_channel_asks_for_a_login_when_no_session_is_saved(session_dir):
    playwright = FakePlaywright()

    with pytest.raises(scraper.TRWLoginRequiredError, match="No TRW session"):
        await scraper._open_channel(playwright)

    assert playwright.chromium.browsers == []


@pytest.mark.asyncio
async def test_open_channel_clears_a_device_limit_on_the_saved_session(monkeypatch, session_dir):
    _write_session(session_dir)
    monkeypatch.setattr(scraper, "_is_logged_out", _async_returning(False))
    handled = []
    monkeypatch.setattr(scraper, "_handle_device_limit", _async_dismissing(handled))

    page = FakeChannelPage(texts={"Device Limit Reached": 1})

    await scraper._open_channel(FakePlaywright(page))

    assert len(handled) == 1
    assert page.gotos == [scraper.TRW_SIGNAL_URL, scraper.TRW_SIGNAL_URL], "channel reloaded"


@pytest.mark.asyncio
async def test_open_channel_fails_when_the_device_limit_will_not_clear(monkeypatch, session_dir):
    """Otherwise the scrape finds no messages, and its error hides why."""
    _write_session(session_dir)
    monkeypatch.setattr(scraper, "_handle_device_limit", _async_returning(False))
    page = FakeChannelPage(texts={"Device Limit Reached": 1})
    playwright = FakePlaywright(page)

    with pytest.raises(RuntimeError, match="device limit"):
        await scraper._open_channel(playwright)

    assert playwright.chromium.browsers[0].closed is True
    assert page.screenshots == [scraper.DEBUG_SCREENSHOT]


@pytest.mark.asyncio
async def test_open_channel_closes_the_browser_when_the_saved_session_fails(monkeypatch, session_dir):
    _write_session(session_dir)
    page = FakeChannelPage(goto_raises=PwTimeout("goto timed out"))
    playwright = FakePlaywright(page)

    with pytest.raises(PwTimeout):
        await scraper._open_channel(playwright)

    assert playwright.chromium.browsers[0].closed is True


# --- fetch_signal ----------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_signal_returns_allocations_and_closes_the_browser(monkeypatch):

    class FakeAsyncPlaywright:
        async def __aenter__(self): return object()
        async def __aexit__(self, *exc): return False

    monkeypatch.setattr(scraper, "async_playwright", FakeAsyncPlaywright)

    page = FakeChannelPage(messages=[FakeMessage(body=SIGNAL, message_id=_message_id())])
    browser = FakeBrowser(page)

    async def opener(p):
        return browser, object(), page
    monkeypatch.setattr(scraper, "_open_channel", opener)

    allocations, signal_time = await scraper.fetch_signal()

    assert allocations == {"BTC": 40.0, "ETH": 30.0, "USDC": 30.0}
    assert signal_time == "2026-04-07 10:30"
    assert browser.closed is True


@pytest.mark.asyncio
async def test_fetch_signal_runs_one_scrape_at_a_time(monkeypatch):
    """The poll and a manual /fetch_signal can overlap; the host runs one browser."""
    active, overlaps = [], []

    async def scrape():
        active.append(1)
        overlaps.append(len(active))
        await asyncio.sleep(0.01)
        active.pop()
        return {"BTC": 100.0}, None
    monkeypatch.setattr(scraper, "_fetch_signal", scrape)

    await asyncio.gather(scraper.fetch_signal(), scraper.fetch_signal())

    assert overlaps == [1, 1]


# --- helpers ---------------------------------------------------------------

def _async_returning(value):
    async def _call(*args, **kwargs):
        return value
    return _call


def _async_dismissing(sink):
    """A _handle_device_limit stand-in that records the call and clears the modal."""
    async def _call(page):
        sink.append((page,))
        page.texts.pop("Device Limit Reached", None)
        return True
    return _call
