"""Signals that list a long and a short book, each with its own gross (since 2026-12-28)."""
import pytest

from data.scraper import AmbiguousSignalError, parse_signal

# The 2026-12-29 signal as the page renders it.
SPLIT_SIGNAL = """ Portfolio Signal Update\x20

───── ⋆⋅☆⋅⋆ ─────

 RSPS Long Signal:\x20


6.0% BTC\x20
2.0% ETH\x20
2.0% ZEC\x20
Gross long: 10.0%

\x20
 RSPS Short Signal:\x20


2.7% BRENT OIL\x20
2.7% WTI OIL\x20
Gross short: 5.4%

\x20
 Net RSPS Signal:\x20


No overlap

\x20
───── ⋆⋅☆⋅⋆ ─────

Executive Summary: - Positions will continue to be actively managed.

Associated Data: - BTC Leverage condition = BTC Leverage Impermissible\x20
"""
SPLIT_WEIGHTS = {"BTC": 6.0, "ETH": 2.0, "ZEC": 2.0, "BRENT OIL": -2.7, "WTI OIL": -2.7, "USDC": 84.6}
FLAT_SHORTS = "RSPS Short Signal:\nNo short positions (flat)"


def test_the_weights_are_kept_and_the_rest_is_cash():
    """Scaling 15.4% of positions up to a full book would trade 6.5 times the signal."""
    assert parse_signal(SPLIT_SIGNAL) == pytest.approx(SPLIT_WEIGHTS)


def test_the_message_source_reads_the_same_as_the_page():
    """Bullets, bold and emoji, as in the message's own markdown."""
    text = ("📈 **RSPS Long Signal:** 📈\n- **6.0% BTC** 🟠\n- **2.0% ETH** 🔷\n- **2.0% ZEC** 🛡️\n"
            "- Gross long: **10.0%**\n\n📉 **RSPS Short Signal:** 📉\n- **2.7% BRENT OIL** 🛢️\n"
            "- **2.7% WTI OIL** 🛢️\n- Gross short: **5.4%**\n\n⚖️ **Net RSPS Signal:** ⚖️\n- No overlap\n")
    assert parse_signal(text) == pytest.approx(SPLIT_WEIGHTS)


def test_a_gross_off_by_rounding_is_accepted():
    """The 2026-12-28 signal: two shorts of 2.6% under a gross of 5.1%."""
    text = SPLIT_SIGNAL.replace("2.7% ", "2.6% ").replace("Gross short: 5.4%", "Gross short: 5.1%")
    assert parse_signal(text)["WTI OIL"] == -2.6


@pytest.mark.parametrize("long_book", [
    "100.0% CASH",
    "100.0% Cash\nGross long: 100.0%",
    "100.0% CASH\nGross long: 0.0%",
    "Gross long: 0.0%",
    "No long positions (flat)",
])
def test_a_flat_long_book_is_all_cash(long_book):
    """Refusing one would keep the longs the signal has just closed."""
    assert parse_signal(f"RSPS Long Signal:\n{long_book}\n{FLAT_SHORTS}") == {"USDC": 100.0}


def test_cash_beside_the_positions_is_not_counted_twice():
    text = "RSPS Long Signal:\n10% BTC\n90% CASH\nGross long: 10%\nRSPS Short Signal:\n5% SOL"
    assert parse_signal(text) == {"BTC": 10.0, "SOL": -5.0, "USDC": 85.0}


def test_a_line_may_repeat_the_side_of_its_book():
    text = "RSPS Long Signal:\n10% BTC LONG\nRSPS Short Signal:\n5% WTI OIL SHORT\n-2% SOL\n0.0% ENA"
    assert parse_signal(text) == {"BTC": 10.0, "WTI OIL": -5.0, "SOL": -2.0, "ENA": 0.0, "USDC": 83.0}


@pytest.mark.parametrize("line, weight", [
    (".5% BTC", 0.5), ("6% BTC", 6.0), ("- **6.05% BTC** \N{LARGE ORANGE CIRCLE}", 6.05)])
def test_the_forms_a_percentage_takes(line, weight):
    text = f"RSPS Long Signal:\n{line}\nGross long: {weight}%\n{FLAT_SHORTS}"
    assert parse_signal(text)["BTC"] == weight


def test_books_over_a_full_portfolio_are_scaled_down():
    text = "RSPS Long Signal:\n150% BTC\nRSPS Short Signal:\n50% SOL"
    assert parse_signal(text) == {"BTC": 75.0, "SOL": -25.0, "USDC": 0.0}


def test_a_correction_is_read_below_the_signal_it_quotes():
    text = SPLIT_SIGNAL + "\nCorrection:\n" + SPLIT_SIGNAL.replace("6.0% BTC", "5.0% BTC").replace(
        "Gross long: 10.0%", "Gross long: 9.0%")
    assert parse_signal(text) == pytest.approx({**SPLIT_WEIGHTS, "BTC": 5.0, "USDC": 85.6})


@pytest.mark.parametrize("old, new", [
    ("Gross long: 10.0%", "Gross long: 20.0%"),     # a position went unread
    ("Gross long: 10.0%", "Gross short: 10.0%"),    # a line of the other book
    ("2.0% ZEC", "2.0% of something"),              # not a position
    ("2.0% ZEC", "2.0% ZEC, 1.0% SOL"),             # two on a line
    ("2.0% ZEC", "2.0% ZEC SHORT"),                 # a short among the longs
    ("2.0% ZEC", "-2.0% ZEC"),
    ("2.0% ZEC", "2.0% ZEC_USD"),                   # would break the Telegram message
    ("2.7% WTI OIL", "2.7% ETH"),                   # one coin on both sides
    ("No overlap", "4.0% BTC"),                     # a netted book, whose format is unknown
    ("RSPS Short Signal:", "RSPS Other Signal:"),   # a book is missing
    ("RSPS Long Signal:", "RSPS Long Signal, V4:"),
])
def test_a_signal_that_does_not_add_up_is_refused(old, new):
    text = SPLIT_SIGNAL.replace(old, new)
    assert text != SPLIT_SIGNAL
    with pytest.raises(AmbiguousSignalError):
        parse_signal(text)


def test_a_book_without_positions_or_a_flat_note_is_refused():
    with pytest.raises(AmbiguousSignalError, match="does not say it is flat"):
        parse_signal("RSPS Long Signal:\n10% BTC\nRSPS Short Signal:\n")


def test_a_short_module_heading_marks_its_lines_short():
    text = "RSPS Signal:\n100% CASH\nShort Module:\n5% SOL"
    assert parse_signal(text) == {"USDC": 95.0, "SOL": -5.0}
