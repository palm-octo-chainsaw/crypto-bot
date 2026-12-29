"""Scrape RSPS signal allocations from The Real World."""

import asyncio
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from itertools import groupby
from playwright.async_api import async_playwright, Error as PwError, TimeoutError as PwTimeout

from constants import TRW_SIGNAL_URL

logger = logging.getLogger(__name__)

SIGNAL_MARKER = "rsps signal"
# How a message is recognised as a signal. Since 2026-12-28 it titles a long and a
# short book apart: "RSPS Long Signal", "RSPS Short Signal", then what they net to.
SIGNAL_TITLE = re.compile(r"\brsps\s+(?:(?P<side>long|short)\s+)?signal\b", re.IGNORECASE)
LONG_BOOK, SHORT_BOOK, NET_BOOK = "rsps long", "rsps short", "net rsps"
BOOK_TITLE = re.compile(
    rf"^\W*(?P<book>{NET_BOOK}|{LONG_BOOK}|{SHORT_BOOK}) signal\s*:\W*$", re.IGNORECASE | re.MULTILINE)
SIGNAL_END = re.compile(r"Executive Summary|Associated Data", re.IGNORECASE)
# One whole line of a book, "2.7% WTI OIL": the name may be several words. It ends
# up in Telegram messages sent as Markdown, which an underscore would break.
BOOK_LINE = re.compile(
    r"\W*?(?P<sign>[-−])?(?P<pct>\d+(?:\.\d+)?|\.\d+)% "
    r"(?P<name>[A-Za-z0-9]+(?:[ &/.-]+[A-Za-z0-9]+)*)\W*")
# What a book states it adds up to: "Gross long: 10.0%".
BOOK_TOTAL = re.compile(
    r"\W*(?:gross|total)\b(?P<label>[^%\d]*?)(?P<pct>\d+(?:\.\d+)?|\.\d+)%\W*", re.IGNORECASE)
EMPTY_BOOK = re.compile(r"\b(?:no|none|flat|cash)\b", re.IGNORECASE)
# A sign attached to the number ("-10% SOL") marks a short; a bullet ("- 40% BTC")
# is kept apart from it by its space. A direction word between the percentage and
# the coin ("10% Short SOL") is skipped, so the coin is read rather than the word.
ALLOCATION_LINE = re.compile(
    r"(?P<sign>(?<![\w.])[-−])?(?P<pct>\d*\.?\d+)%\s+"
    r"(?:(?:long|short)(?:s|ed|ing)?\s+)?(?P<symbol>\w+)",
    re.IGNORECASE,
)
# "short-term" describes a horizon, not a direction.
SHORT_WORD = re.compile(r"\bshort(?:s|ed|ing)?\b(?!-term)", re.IGNORECASE)
LONG_WORD = re.compile(r"\blong(?:s|ed|ing)?\b", re.IGNORECASE)
DIRECTION_WORD = re.compile(r"(?:long|short)(?:s|ed|ing)?", re.IGNORECASE)
# A line that is only a heading ("Shorts:", "🔻 Short positions") sets the side of
# the allocations below it, up to the next such heading.
DIRECTION_HEADER = re.compile(
    r"^[^\w\n]*(?P<side>long|short)s?(?:[ \t]+(?:positions?|allocations?|side|module))?[^\w\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
# The signal's combined book. The modules above it list the same positions again,
# so reading them too would count each one twice.
NET_POSITIONS_HEADER = re.compile(r"^[^\w\n]*net[ \t]+positions?\b", re.IGNORECASE | re.MULTILINE)
# Longs adding up to this range are the whole book, so shorts listed beside them
# are paid for out of its USDC rather than added on top.
FULL_BOOK = (95.0, 105.0)
STABLE = "USDC"
CASH_ALIASES = {"cash", "usd", "stables", "stable"}
KNOWN_TOKENS = {
    "BTC", "ETH", "SOL", "SUI", "XRP", "DOGE", "LINK", "BNB",
    "USDC", "USDT", "PAXG", "HYPE", "ADA", "AVAX", "DOT", "MATIC",
    "SHIB", "UNI", "AAVE", "ARB", "OP", "NEAR", "FTM", "ATOM",
    "CASH", "USD", "STABLES", "STABLE",
}
# A token outside KNOWN_TOKENS is kept when written like a ticker, so a new coin in
# a signal is not dropped before Hyperliquid is asked whether it lists it. Requiring
# capitals keeps prose ("10% of the book") out, since the line pattern ignores case.
UNLISTED_TICKER = re.compile(r"(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,10}")


class TRWLoginRequiredError(RuntimeError):
    """There is no session TRW accepts. Its login form asks to verify a human, so only
    a login by hand can make one."""

    def __init__(self, problem: str):
        super().__init__(f"{problem}. Log in by hand with `python -m scripts.trw_login`, "
                         "then copy the session it saves to the bot.")


class AmbiguousSignalError(ValueError):
    """The signal's text does not say which way a position goes, or does not add up.

    Raised rather than guessed: reading a short as a long buys the coin the signal
    says to bet against, and scaling up part of a book oversizes what was read of it.
    """


SESSION_DIR = os.path.join(os.path.dirname(__file__), "..", ".trw_session")
DEBUG_DIR = os.getenv("TRW_DEBUG_DIR", tempfile.gettempdir())
os.makedirs(DEBUG_DIR, exist_ok=True)
DEBUG_SCREENSHOT = os.path.join(DEBUG_DIR, "trw_debug.png")
BANNER_WAIT_MS = 20000
CHANNEL_WAIT_MS = 20000
MESSAGE = "[data-message-id]"
# Always on the page, and inert while the channel already shows its latest messages.
JUMP_BUTTON = 'button[data-pill-kind="jump"]:not([inert])'
# Buttons and banners are found by their English text, so the locale is pinned
# whatever the host is set to. UTC makes a debug screenshot match the logs. Only the
# messages near the viewport are rendered, so a tall one keeps a signal in reach when
# other posts follow it.
BROWSER_CONTEXT = {
    "viewport": {"width": 1280, "height": 4000},
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "timezone_id": "UTC",
    "locale": "en-US",
}
# The scheduled poll and a manual /fetch_signal can scrape at once, and one browser
# at a time is enough for the host.
_SESSION_LOCK = asyncio.Lock()


def _allocation_symbol(match: re.Match) -> str | None:
    """The coin an allocation names, or None when the word after the % is not one."""
    raw = match.group("symbol")
    if DIRECTION_WORD.fullmatch(raw):
        # "10% SHORT" with no coin: dropping it would scale the rest up into its room.
        raise AmbiguousSignalError(f"Allocation names no coin: {match.group(0)!r}")
    symbol = raw.upper()
    if symbol not in KNOWN_TOKENS:
        if not UNLISTED_TICKER.fullmatch(raw):
            return None
        logger.info("Signal names %s, outside the known tokens — kept as a ticker", symbol)
    return STABLE if symbol.lower() in CASH_ALIASES else symbol


def _line_bounds(text: str, match: re.Match) -> tuple[int, int]:
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.end())
    return start, len(text) if end == -1 else end


def _in_short_section(headers: list[tuple[int, bool]], pos: int) -> bool:
    """Whether the nearest direction heading above `pos` is a shorts heading."""
    short = False
    for start, is_short in headers:
        if start >= pos:
            break
        short = is_short
    return short


def _short_flags(line: str, line_start: int, matches: list[re.Match],
                 short_section: bool) -> list[bool]:
    """Which of one line's allocations are shorts.

    Every unclear case resolves toward short or refuses the signal, never toward
    long: a short read as a long buys the coin the signal bets against. A sign on
    the number, or a direction word inside the allocation ("10% Short SOL"), binds
    to that allocation. A word outside them ("10% SOL (SHORT)") binds to the line's
    only allocation, or to all of them when it opens the line ("Shorts: 10% SOL,
    5% ETH"). Anywhere else it is ambiguous.
    """
    if short_section:
        return [True] * len(matches)
    flags = [bool(m.group("sign") or SHORT_WORD.search(m.group(0))) for m in matches]
    rest = list(line)
    for m in matches:
        rest[m.start() - line_start:m.end() - line_start] = " " * (m.end() - m.start())
    rest = "".join(rest)
    if not SHORT_WORD.search(rest):
        return flags
    if len(matches) == 1:
        return [True]
    opening = matches[0].start() - line_start
    if not SHORT_WORD.search(rest, opening) and not LONG_WORD.search(rest):
        return [True] * len(matches)
    raise AmbiguousSignalError(f"Can't tell which allocations are short in: {line.strip()!r}")


def parse_signal(text: str) -> dict[str, float]:
    """Read a signal's allocations as signed weights: a short is negative.

    Raises AmbiguousSignalError when the text does not say which way a position
    goes, names one coin on both sides, or does not add up to a whole portfolio.
    """
    if any(title.group("side") for title in SIGNAL_TITLE.finditer(text)):
        return _parse_split_signal(text)

    section = _signal_section(text)
    if section is None:
        return {}

    longs, shorts = _collect_allocations(section)
    both = sorted(longs.keys() & shorts.keys())
    if both:
        raise AmbiguousSignalError(f"Signal lists {', '.join(both)} as both long and short")
    _fund_shorts_from_cash(longs, shorts)

    # Gross: a short's weight is part of the book.
    total_allocation = sum(longs.values()) + sum(shorts.values())
    if total_allocation == 0:
        logger.warning("Parsed allocations sum to 0%% — returning empty")
        return {}

    # Any other total means that positions went unread or were counted twice, or that this
    # is only a message about the signal: "RSPS signal is late, we cut 10% SOL" is no 100% SOL.
    if not (FULL_BOOK[0] <= total_allocation <= FULL_BOOK[1]):
        raise AmbiguousSignalError(
            f"Signal adds up to {total_allocation:.2f}%, which is not a whole portfolio")

    if shorts:
        logger.info("Signal shorts %s", ", ".join(f"{s} {pct:.2f}%" for s, pct in shorts.items()))
    return _signed(longs, shorts)


def _signed(longs: dict[str, float], shorts: dict[str, float], factor: float = 1.0) -> dict[str, float]:
    """Both sides as one {coin: weight}, scaled by `factor`, the shorts negative."""
    allocations = {symbol: pct * factor for symbol, pct in longs.items()}
    allocations.update({symbol: -pct * factor if pct else 0.0 for symbol, pct in shorts.items()})
    return allocations


def _parse_split_signal(text: str) -> dict[str, float]:
    """Read a signal that lists its long and short books under separate titles.

    The two need not fill the portfolio: 10% long and 5% short leaves 85% in USDC.
    Scaling them up to 100%, as a signal with a single book is, would take positions
    several times the size called for.
    """
    books = _split_books(text)
    if not {LONG_BOOK, SHORT_BOOK} <= books.keys():
        raise AmbiguousSignalError("Can't find both the long and the short book of the signal")
    if "%" in books.get(NET_BOOK, ""):
        # Not seen yet, so whether it lists the whole book or only the overlap is a guess.
        raise AmbiguousSignalError(f"Signal nets its books: {books[NET_BOOK].strip()!r}")

    longs = _read_book("long", books[LONG_BOOK])
    shorts = _read_book("short", books[SHORT_BOOK])
    # The cash is whatever the positions leave over, whether it is listed or not.
    longs.pop(STABLE, None)
    shorts.pop(STABLE, None)
    both = sorted(longs.keys() & shorts.keys())
    if both:
        raise AmbiguousSignalError(f"Signal lists {', '.join(both)} as both long and short")

    gross = sum(longs.values()) + sum(shorts.values())
    if gross > 100:
        logger.warning("Signal's books add up to %.2f%%; normalizing to 100%%", gross)
    allocations = _signed(longs, shorts, min(1.0, 100 / gross) if gross else 1.0)
    allocations[STABLE] = round(max(100 - gross, 0.0), 6)
    logger.info("Signal is %.2f%% long and %.2f%% short, the rest %s",
                sum(longs.values()), sum(shorts.values()), STABLE)
    return allocations


def _split_books(text: str) -> dict[str, str]:
    """The text under each of the signal's titles, keyed by the title."""
    titles = list(BOOK_TITLE.finditer(text))
    # A correction quotes the signal it replaces above its own, so the last one counts.
    first = max((i for i, title in enumerate(titles) if title.group("book").lower() == LONG_BOOK),
                default=len(titles))
    titles = titles[first:]
    ends = [title.start() for title in titles[1:]] + [len(text)]
    return {title.group("book").lower(): SIGNAL_END.split(text[title.end():end])[0]
            for title, end in zip(titles, ends)}


def _read_book(side: str, section: str) -> dict[str, float]:
    """One book as {coin: positive weight}, checked against the total it states.

    A line that can't be read refuses the signal: skipping it would drop a position.
    """
    book: dict[str, float] = {}
    stated = None
    for line in section.splitlines():
        line = " ".join(line.split())
        if "%" not in line:
            continue
        if total := BOOK_TOTAL.fullmatch(line):
            if _other_side(side) in total.group("label").lower():
                raise AmbiguousSignalError(f"Signal's {side} book has a line of the other: {line!r}")
            stated = float(total.group("pct"))
            continue
        symbol, pct = _book_line(side, line)
        book[symbol] = book.get(symbol, 0.0) + pct
    if not book and stated is None and not EMPTY_BOOK.search(section):
        raise AmbiguousSignalError(f"Signal's {side} book has no positions and does not say it is flat")

    # Every figure is rounded to 0.1, so a sum can be off by half of that for each.
    # Cash is a line of the book, but no position, so the total may leave it out.
    positions = sum(pct for symbol, pct in book.items() if symbol != STABLE)
    slack = 0.05 * (len(book) + 1) + 1e-6
    if stated is not None and min(abs(positions - stated), abs(sum(book.values()) - stated)) > slack:
        raise AmbiguousSignalError(
            f"Signal's {side} positions add up to {positions:.2f}%, not the {stated:.2f}% it states")
    return book


def _other_side(side: str) -> str:
    return "short" if side == "long" else "long"


def _book_line(side: str, line: str) -> tuple[str, float]:
    """(coin, weight) of one line of a book, refusing one that contradicts the book's side."""
    match = BOOK_LINE.fullmatch(line)
    if not match or (match.group("sign") and side == "long"):
        raise AmbiguousSignalError(f"Can't read this line of the {side} book: {line!r}")
    # "2.1% XRP SHORT" repeats the side of the book it is in.
    name = " ".join(word for word in match.group("name").split() if word.lower() != side)
    if name.lower() in CASH_ALIASES | {STABLE.lower()}:
        return STABLE, float(match.group("pct"))
    if not name or name != name.upper() or {"LONG", "SHORT", "FLAT"} & set(name.split()):
        raise AmbiguousSignalError(f"Can't read this line of the {side} book: {line!r}")
    return name, float(match.group("pct"))


def _fund_shorts_from_cash(longs: dict[str, float], shorts: dict[str, float]) -> None:
    """Take the shorts out of the USDC when the longs alone already fill the book.

    "100% USDC" with 12% of shorts beside it means 88% USDC and 12% short, not a
    112% book. Shorts that complete the longs to 100% ("90% BTC", "10% SOL short")
    are already inside the book and are left alone.
    """
    short_total = sum(shorts.values())
    if not short_total or not (FULL_BOOK[0] <= sum(longs.values()) <= FULL_BOOK[1]):
        return
    cash = longs.get(STABLE, 0.0)
    if cash < short_total:
        raise AmbiguousSignalError(
            f"Signal's shorts ({short_total:.2f}%) exceed its {STABLE} ({cash:.2f}%) "
            "on a book the longs already fill"
        )
    logger.info("Shorts %.2f%% taken out of %s %.2f%%", short_total, STABLE, cash)
    longs[STABLE] = cash - short_total


def _signal_section(text: str) -> str | None:
    # Use rfind so correction messages that quote the original signal at the top
    # are parsed from the actual (last) "RSPS Signal:" section, not the quoted preview.
    start = text.lower().rfind(SIGNAL_MARKER)
    if start == -1:
        return None

    section = text[start:]
    for delimiter in ["Executive Summary", "Associated Data", "———", "─────"]:
        end = section.find(delimiter)
        if end > 0:
            section = section[:end]
            break
    net = NET_POSITIONS_HEADER.search(section)
    return section[net.start():] if net else section


def _collect_allocations(section: str) -> tuple[dict[str, float], dict[str, float]]:
    """Sum the section's allocations into (longs, shorts), both as positive weights."""
    headers = [(m.start(), m.group("side").lower() == "short")
               for m in DIRECTION_HEADER.finditer(section)]
    parsed = [(match, symbol) for match in ALLOCATION_LINE.finditer(section)
              if (symbol := _allocation_symbol(match))]
    books = {False: {}, True: {}}  # keyed by is_short
    for (line_start, line_end), group in groupby(
            parsed, key=lambda item: _line_bounds(section, item[0])):
        group = list(group)
        flags = _short_flags(section[line_start:line_end], line_start,
                             [match for match, _ in group],
                             _in_short_section(headers, line_start))
        for (match, symbol), is_short in zip(group, flags):
            _add_allocation(books, match, symbol, is_short)
    return books[False], books[True]


def _add_allocation(books: dict[bool, dict[str, float]], match: re.Match,
                    symbol: str, is_short: bool) -> None:
    if is_short and symbol == STABLE:
        logger.warning("Signal shorts cash (%r) — read as a cash allocation", match.group(0))
        is_short = False
    book = books[is_short]
    pct = float(match.group("pct"))
    if symbol in book:
        logger.info("Duplicate allocation for %s — aggregating %.2f + %.2f", symbol, book[symbol], pct)
    book[symbol] = book.get(symbol, 0.0) + pct


async def _device_limit_showing(page) -> bool:
    return await page.get_by_text("Device Limit Reached", exact=False).count() > 0


async def _handle_device_limit(page) -> bool:
    """Dismiss device-limit modal by logging out the oldest non-current sessions.

    Returns whether the modal is gone afterwards.
    """
    logger.info("[TRW] Device limit modal detected — removing old sessions...")

    for _ in range(5):
        if not await _device_limit_showing(page):
            break

        logout_btns = page.locator('button:has-text("Logout")')
        count = await logout_btns.count()
        if count == 0:
            break

        logger.info("[TRW] Found %d logout buttons, clicking last...", count)
        await logout_btns.last.click(force=True)
        await page.wait_for_timeout(3000)

    # Try closing the modal if still present
    close_btn = page.locator('button:has(svg.lucide-x)')
    if await close_btn.count() > 0:
        try:
            await close_btn.first.click(force=True, timeout=3000)
        except Exception as err:
            logger.warning("[TRW] Device limit close button click failed: %s", err)
    await page.wait_for_timeout(2000)

    if await _device_limit_showing(page):
        logger.warning("[TRW] Device limit modal still showing after cleanup")
        return False
    logger.info("[TRW] Device limit resolved")
    return True


async def _clear_device_limit(page) -> None:
    """Clear the device-limit modal if it is up, and reload the channel behind it.

    Raises when the modal survives the reload: extraction would otherwise find
    no messages and fail with an error that hides the cause.
    """
    if not await _device_limit_showing(page):
        return
    await _handle_device_limit(page)
    await page.goto(TRW_SIGNAL_URL, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(5000)
    if await _device_limit_showing(page):
        await page.screenshot(path=DEBUG_SCREENSHOT, full_page=False)
        raise RuntimeError(f"TRW device limit modal would not clear. Check {DEBUG_SCREENSHOT}")


def _posted_at(message_id: str | None) -> str | None:
    """When a message was posted, as "2026-04-18 03:09" UTC.

    Its ID is a ULID, whose first ten characters are the time in milliseconds. The
    page itself only shows a time of day.
    """
    if not re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", message_id or ""):
        return None
    millis = 0
    for char in message_id[:10]:
        millis = millis * 32 + "0123456789ABCDEFGHJKMNPQRSTVWXYZ".index(char)
    return datetime.fromtimestamp(millis / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


async def _message_body_text(element) -> str:
    """Return the message's own body text, excluding any reply-quote preview.

    The message selector can match non-HTML nodes (e.g. SVG icons whose class
    contains "chat"/"message"), and ``inner_text`` raises "Node is not an
    HTMLElement" on those. Treat such nodes as empty so the scan continues to
    real messages instead of aborting the whole extraction.

    Any other failure propagates: skipping a real message whose text could not
    be read would let the scan walk on to an older, stale signal.
    """
    body = element.locator("span.custom-break-words")
    try:
        if await body.count() > 0:
            return await body.first.inner_text()
        return await element.inner_text()
    except Exception as err:
        if "not an HTMLElement" in str(err):
            return ""
        raise


async def _extract_signal(page) -> tuple[dict[str, float], str | None]:
    """Extract RSPS signal from the loaded channel page."""
    messages = page.locator(MESSAGE)
    count = await messages.count()
    logger.info("[TRW] Found %d message elements", count)

    signal_text = None
    signal_time = None
    # The newest 20 messages; range()'s stop is exclusive.
    for idx in range(count - 1, max(count - 21, -1), -1):
        element = messages.nth(idx)
        text = await _message_body_text(element)
        if SIGNAL_TITLE.search(text):
            signal_text = text
            signal_time = _posted_at(await element.get_attribute("data-message-id"))
            logger.info("[TRW] Found signal message at index %d (posted: %s)", idx, signal_time)
            break

    # No fallback to the page's whole text: notifications and older messages quote
    # past signals there, and one of those would be traded as the latest.
    if not signal_text:
        await page.screenshot(path=DEBUG_SCREENSHOT, full_page=False)
        raise RuntimeError(f"Could not find RSPS signal on page. Check {DEBUG_SCREENSHOT}")

    allocations = parse_signal(signal_text)
    if not allocations:
        raise RuntimeError(f"Found signal text but could not parse allocations:\n{signal_text[:300]}")

    logger.info("[TRW] Parsed allocations: %s", allocations)
    return allocations, signal_time


async def _is_logged_out(page) -> bool:
    """Return True if the page is showing the login screen instead of the chat.

    A valid session keeps us on the /chat/ route. When the session expires, TRW
    redirects to the login form. We treat any of these as logged-out:
      - the URL is no longer on the /chat/ route
      - the "Log In To The Real World" heading is present
      - a password input is visible
    """
    if "/chat/" not in page.url:
        return True

    login_heading = page.get_by_text("Log In To The Real World", exact=False)
    if await login_heading.count() > 0:
        return True

    password_input = page.locator('input[type="password"]')
    if await password_input.count() > 0 and await password_input.first.is_visible():
        return True

    return False


async def _wait_for_channel_or_login(page) -> None:
    """Wait until the page shows messages or the login form.

    An expired session stays on the channel's URL for a few seconds before the
    redirect, and would pass for a live one until then.
    """
    try:
        await page.locator(f'{MESSAGE}, input[type="password"]').first.wait_for(
            state="attached", timeout=CHANNEL_WAIT_MS)
    except PwTimeout:
        logger.warning("[TRW] Neither messages nor a login form after %ds", CHANNEL_WAIT_MS // 1000)


async def _launch(p):
    """The browser, in Chromium's sandbox where the host allows one.

    It keeps what a page runs away from the bot's keys, which every other process of the
    same user can read.
    """
    try:
        return await p.chromium.launch(headless=True, chromium_sandbox=True)
    except PwError as err:
        logger.warning("[TRW] The browser does not start in its sandbox, so it runs without: %s",
                       str(err).partition("\n")[0])
        return await p.chromium.launch(headless=True)


async def _open_channel(p):
    """Open the signal channel with the saved session. Returns (browser, context, page).

    Raises TRWLoginRequiredError when there is no session, or TRW no longer accepts it.
    The browser is the caller's to close only once this returns; on any failure
    it is closed here, since the caller never receives it.
    """
    state_file = os.path.join(os.path.abspath(SESSION_DIR), "state.json")
    if not os.path.isfile(state_file):
        raise TRWLoginRequiredError("No TRW session saved")

    browser = await _launch(p)
    try:
        context = await browser.new_context(storage_state=state_file, **BROWSER_CONTEXT)
        page = await context.new_page()
        await page.goto(TRW_SIGNAL_URL, wait_until="domcontentloaded", timeout=60000)
        await _wait_for_channel_or_login(page)
        if await _is_logged_out(page):
            raise TRWLoginRequiredError("TRW session expired")
        await _clear_device_limit(page)
        return browser, context, page
    except BaseException:
        await browser.close()
        raise


async def _jump_to_latest(page) -> None:
    """Click the "See present" button if active to jump to the latest messages.

    The channel can open on old history before the banner renders. A one-shot
    check on a slow load finds no banner, reads the old history as the latest,
    and returns a stale signal, so wait for the banner before concluding.
    """
    btn = page.locator(JUMP_BUTTON).first
    try:
        await btn.wait_for(state="visible", timeout=BANNER_WAIT_MS)
    except PwTimeout:
        logger.info("[TRW] No 'See present' button after %ds — assuming latest",
                    BANNER_WAIT_MS // 1000)
        return
    logger.info("[TRW] 'See present' button found — clicking to jump to latest")
    # Chat input overlay can intercept pointer events; force the click past it.
    await btn.click(force=True)
    await page.wait_for_timeout(5000)


async def fetch_signal() -> tuple[dict[str, float], str | None]:
    async with _SESSION_LOCK:
        return await _fetch_signal()


async def _fetch_signal() -> tuple[dict[str, float], str | None]:
    browser = None
    page = None
    async with async_playwright() as p:
        try:
            browser, _, page = await _open_channel(p)
            await page.wait_for_timeout(5000)

            await _jump_to_latest(page)

            allocations, signal_time = await _extract_signal(page)
            return allocations, signal_time
        except PwTimeout as err:
            saved = False
            if page is not None:
                try:
                    await page.screenshot(path=DEBUG_SCREENSHOT, full_page=False)
                    saved = True
                except Exception:
                    logger.exception("[TRW] Failed to save debug screenshot")
            if saved:
                logger.error("[TRW] Timeout — screenshot saved to %s", DEBUG_SCREENSHOT)
            else:
                logger.exception("[TRW] Timeout before page was ready — no screenshot captured (%s)", err)
            raise RuntimeError(f"TRW page timed out: {err}") from err
        finally:
            if browser:
                await browser.close()
