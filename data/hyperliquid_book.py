"""Placing a planned set of Hyperliquid legs against the account's USDC.

Spot buys, perp longs and perp shorts all draw on the same USDC, so the legs
that free USDC go first: every sell and cover is placed before any buy or open,
and the buys and opens are then scaled down together to the USDC left free.
"""

import json
import logging
from dataclasses import dataclass, replace
from functools import partial

from constants import MIN_TRADE_USD, SHORT_LEVERAGE
from data import hyperliquid_account
from data.hyperliquid_account import OIL_PERPS, perp_coin, positions, read_states
from data.prices import all_mids
from data.trading import HYPERLIQUID_SLIPPAGE, apply_precision, effective_min_usd, place_hyperliquid_order

logger = logging.getLogger(__name__)

STABLE = "USDC"
# Hyperliquid lists a few low-priced coins per thousand units (SHIB as kSHIB).
# ccxt upper-cases the base, so the prefix is a capital K.
THOUSAND_PREFIX = "K"
# ccxt's symbols for the oil perps, by coin and back. It writes xyz:CL as XYZ-CL.
OIL_SYMBOLS = {coin: f"{name.upper().replace(':', '-')}/{STABLE}:{STABLE}" for name, coin in OIL_PERPS.items()}
OIL_NAMES = {symbol: coin for coin, symbol in OIL_SYMBOLS.items()}
# Perp longs are held unlevered: the margin is the position, as on spot.
LONG_LEVERAGE = 1
# An order filled up to this share is done. Less, and the book ran out inside the slippage limit.
FILLED_SHARE = 0.99


@dataclass(frozen=True)
class Leg:
    """One order to place. `contracts` are in the market's own units (kSHIB, not SHIB)."""
    symbol: str
    side: str
    contracts: float
    price: float
    perp: bool = False
    short: bool = False
    reduce_only: bool = False
    # Closes the whole position, the one order Hyperliquid accepts under its minimum.
    closes: bool = False

    @property
    def usd(self) -> float:
        return self.contracts * self.price

    @property
    def leverage(self) -> int:
        return SHORT_LEVERAGE if self.short else LONG_LEVERAGE

    @property
    def margin_usd(self) -> float:
        """USDC the leg ties up when it opens, or frees when it closes."""
        return self.usd / self.leverage

    def sized(self, contracts: float) -> "Leg":
        return replace(self, contracts=contracts)

    def result(self, amount: float | None = None, **flags) -> dict:
        """The leg as a trade result that never reached the venue."""
        return {"symbol": self.symbol, "side": self.side,
                "amount": self.contracts if amount is None else amount,
                "perp": self.perp, "short": self.short, "reduce_only": self.reduce_only, **flags}


def perp_symbol(exchange, coin: str) -> str | None:
    """Hyperliquid's USDC perp for `coin`, or None when it lists none."""
    for symbol in (OIL_SYMBOLS.get(coin), f"{coin}/{STABLE}:{STABLE}",
                   f"{THOUSAND_PREFIX}{coin}/{STABLE}:{STABLE}"):
        if symbol in exchange.markets:
            return symbol
    return None


def _info(exchange, request_type: str, **params):
    """One question about the account the exchange trades for."""
    response = exchange.public_post_info({"type": request_type, "user": exchange.walletAddress, **params})
    # ccxt parses JSON objects but hands a bare JSON string back as its raw text,
    # quotes included, so the account mode would read '"unifiedAccount"'.
    return json.loads(response) if isinstance(response, str) else response


def open_perps(exchange) -> list[dict]:
    """The account's open perps as {symbol, side, contracts}, oil included.

    Raises IncompleteAnswer when some are missing: they would be opened again.
    """
    oil = any(symbol in exchange.markets for symbol in OIL_NAMES)
    perp_state, _, oil_state = read_states(partial(_info, exchange), oil)
    perps = []
    for position in positions(perp_state) + [p for p in positions(oil_state) if p["coin"] in OIL_PERPS]:
        size = float(position["szi"])
        symbol = perp_symbol(exchange, perp_coin(position["coin"])[0]) or position["coin"]
        perps.append({"symbol": symbol, "side": "long" if size > 0 else "short", "contracts": abs(size)})
    return perps


def refresh_prices(exchange) -> None:
    """Put the current mid prices into markets that were loaded a while ago."""
    mids = all_mids()
    for market in exchange.markets.values():
        # The mark price goes, being as old as the market: better no price than that one.
        market["info"].update(midPx=mids.get(market["info"]["name"]), markPx=None)


def mid_price(exchange, symbol: str) -> float | None:
    """Mid price, as of the last load_markets() or refresh_prices()."""
    info = exchange.markets[symbol].get("info") or {}
    for key in ("midPx", "markPx"):
        try:
            price = float(info.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if price > 0:
            return price
    return None


def account_state(exchange) -> tuple[str, dict, dict]:
    """(account mode, perp state, spot state) of the account the exchange trades for."""
    return (_info(exchange, "userAbstraction"), _info(exchange, "clearinghouseState"),
            _info(exchange, "spotClearinghouseState"))


def free_margin(exchange) -> float:
    return hyperliquid_account.free_margin(*account_state(exchange))


def _place(exchange, leg: Leg, dry_run: bool) -> dict:
    """Place one leg, setting cross leverage on a perp first when it opens one."""
    opens_perp = leg.perp and not leg.reduce_only
    if opens_perp and not dry_run:
        try:
            exchange.set_leverage(leg.leverage, leg.symbol, {"marginMode": "cross"})
        except Exception as err:
            logger.exception("Could not set %sx cross leverage on %s: %s", leg.leverage, leg.symbol, err)
            return leg.result(error=f"leverage not set: {err}")
    try:
        amount = apply_precision(exchange, leg.symbol, leg.contracts)
    except Exception as err:
        logger.warning("Precision error for %s %s: %s", leg.side, leg.symbol, err)
        return leg.result(error=str(err))
    if amount <= 0:
        return leg.result(error="size below precision")
    # Rounding down to the lot size can take a leg that cleared the minimum under it.
    # Hyperliquid waives the minimum only for an order closing the whole position:
    # a reduce-only trim under it is rejected like any other order.
    floor = effective_min_usd(exchange, leg.symbol, MIN_TRADE_USD)
    if not leg.closes and amount * leg.price < floor:
        return leg.result(amount, usd_value=amount * leg.price, min_usd=floor, dust=True)
    try:
        order = place_hyperliquid_order(exchange, leg.symbol, leg.side, amount, leg.price,
                                        leg.reduce_only, dry_run)
    except Exception as err:
        logger.exception("Hyperliquid %s %s failed: %s", leg.side, leg.symbol, err)
        return leg.result(amount, error=str(err))
    if order["amount"] < amount * FILLED_SHARE:
        order["wanted"] = amount
    return {**order, "perp": leg.perp, "short": leg.short, "reduce_only": leg.reduce_only}


def execute_legs(exchange, exits: list[Leg], entries: list[Leg],
                 dry_run: bool) -> tuple[list, float]:
    """Place the exits, then the entries the free USDC can carry. Returns (results, USDC short).

    Entries are scaled down together when the USDC cannot carry them all, and the
    USDC that would have carried the rest is returned — the margin, not the
    notional, so a levered short asks for no more than it would tie up — so the
    caller can report it.
    """
    results = [_place(exchange, leg, dry_run) for leg in exits]
    if not entries:
        return results, 0.0

    try:
        margin = free_margin(exchange)
    except Exception as err:
        logger.exception("Hyperliquid balance read failed before opening positions: %s", err)
        return results + [leg.result(error=f"Hyperliquid error: {err}") for leg in entries], 0.0
    if dry_run:
        # Nothing was closed, so count the USDC the exits would have freed.
        margin += sum(leg.margin_usd for leg in exits)

    wanted = sum(leg.margin_usd for leg in entries)
    # A market order can fill up to the slippage limit past the mid, and what it
    # costs or ties up is set at the fill, so keep that much headroom.
    scale = min(1.0, margin * (1 - HYPERLIQUID_SLIPPAGE) / wanted)
    if scale < 1.0:
        logger.warning("Free USDC covers %.1f%% of the buys and opens — scaling them down",
                       scale * 100)

    short_usdc = wanted * (1 - scale)
    for leg in entries:
        sized = leg.sized(leg.contracts * scale)
        floor = effective_min_usd(exchange, leg.symbol, MIN_TRADE_USD)
        if sized.usd < floor:
            if scale < 1.0:
                # Only the scaling pushed it under the minimum: it lacks USDC, not size.
                short_usdc += sized.margin_usd
            else:
                results.append(sized.result(usd_value=sized.usd, min_usd=floor, dust=True))
            continue
        results.append(_place(exchange, sized, dry_run))
    return results, short_usdc
