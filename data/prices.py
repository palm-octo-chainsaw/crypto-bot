import logging
import requests
from requests import RequestException

from data.hyperliquid_account import OIL_EXCHANGE, OIL_PERPS, THOUSAND_PREFIX


logger = logging.getLogger(__name__)


class PriceFetchError(RuntimeError):
    pass


HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"


def _all_mids(**params) -> dict[str, str]:
    response = requests.post(HYPERLIQUID_INFO_URL, json={"type": "allMids", **params}, timeout=10)
    response.raise_for_status()
    mids = response.json()
    if not mids:
        # Taken as it is, every coin would count as not listed.
        raise ValueError("Hyperliquid answered without any prices")
    return mids


def all_mids() -> dict[str, str]:
    """Mid price of every market, spot and oil included, by the name Hyperliquid gives it."""
    return _all_mids() | _all_mids(dex=OIL_EXCHANGE)


def _hyperliquid_mids(symbols: list[str]) -> dict[str, str]:
    """Mid price of every Hyperliquid market, perps keyed by coin name.

    Oil trades on an exchange of its own, asked only when `symbols` has any.
    """
    mids = _all_mids()
    if not set(symbols).isdisjoint(OIL_PERPS.values()):
        oil = _all_mids(dex=OIL_EXCHANGE)
        mids.update({coin: oil[name] for name, coin in OIL_PERPS.items() if name in oil})
    return mids


def _perp_price(mids: dict, symbol: str) -> float | None:
    """USD price of one `symbol` off its perp, scaling a per-thousand perp down."""
    if symbol in mids:
        return float(mids[symbol])
    if f"{THOUSAND_PREFIX}{symbol}" in mids:
        return float(mids[f"{THOUSAND_PREFIX}{symbol}"]) / 1_000
    return None


def hyperliquid_lists(symbol: str) -> bool | None:
    """Whether Hyperliquid lists a perp on `symbol`; None when it could not say."""
    try:
        return _perp_price(_hyperliquid_mids([symbol]), symbol) is not None
    except (RequestException, ValueError) as error:
        logger.warning("Hyperliquid listing check for %s failed: %s", symbol, error)
        return None


def fetch_prices(symbols: list, required: set | None = None) -> dict[str, float]:
    """USD prices off Hyperliquid's perp mids, the venue the book is traded on.

    A perp's mid is used for its spot token too: the two track each other within a
    few basis points, and every coin the bot holds has a perp but not a spot book.
    A symbol without a price raises when it is `required`, which all are unless it is
    given; any other is left out.
    """
    wanted = [s.upper() for s in symbols]
    try:
        mids = _hyperliquid_mids(wanted)
    except (RequestException, ValueError) as error:
        logger.exception("Error fetching Hyperliquid prices")
        raise PriceFetchError(f"Hyperliquid price request failed: {error}") from error

    prices = {}
    for symbol in wanted:
        price = 1.0 if symbol == "USDC" else _perp_price(mids, symbol)
        if price is not None:
            prices[symbol] = price
    missing = [s for s in wanted if s not in prices and (required is None or s in required)]
    if missing:
        raise PriceFetchError(f"missing prices for: {', '.join(missing)}")

    logger.info("Fetched prices for %d symbols", len(prices))
    return prices
