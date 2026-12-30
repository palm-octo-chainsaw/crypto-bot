"""Reading a Hyperliquid account's USDC, which depends on the account's mode.

A unified account keeps one USDC balance for spot and perps: the spot balance is
the whole of it, perp margin and unrealized PnL included, and its `hold` is what
the perps have tied up. The perp state's account value is that same money seen
from the perp side, and its `withdrawable` reads 0, so adding the two counts the
perp equity twice. In the older modes spot and perps are separate balances, and
only the perp side can margin a perp. Portfolio margin borrows against spot
coins, which neither formula covers, so it is refused.

The account's spot tokens and long perps are its coins (see holdings).

It takes several requests to read, and any of them can be answered without an error
and still leave something out. read_states() notices, since the parts have to fit.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

UNIFIED = "unifiedAccount"
PORTFOLIO_MARGIN = "portfolioMargin"


# How much of the USDC may be on hold without a position to explain it. The two are read a
# moment apart, and prices move them.
HOLD_TOLERANCE = 0.01
# Between two tries to read the account, for a node that is behind to catch up.
READ_AGAIN_SECONDS = 1.0
# How long before the key the bot trades with expires to start warning about it.
KEY_WARNING = timedelta(days=14)


class UnsupportedAccountMode(Exception):
    pass


class IncompleteAnswer(Exception):
    """Hyperliquid answered without an error, but left out part of the account."""


def _spot_usdc(spot_state: dict) -> tuple[float, float]:
    """(total, hold) of the spot USDC balance."""
    for entry in spot_state.get("balances") or []:
        if entry.get("coin") == "USDC":
            return float(entry.get("total") or 0.0), float(entry.get("hold") or 0.0)
    return 0.0, 0.0


def _check_mode(mode: str) -> None:
    if mode == PORTFOLIO_MARGIN:
        raise UnsupportedAccountMode(
            "Hyperliquid account is in portfolio margin mode — switch it to Unified")


def usdc_equity(mode: str, perp_state: dict, spot_state: dict) -> float:
    """The account's USDC, perp margin and unrealized PnL included."""
    _check_mode(mode)
    total, _ = _spot_usdc(spot_state)
    if mode == UNIFIED:
        return total
    return float(perp_state["marginSummary"]["accountValue"]) + total


def free_margin(mode: str, perp_state: dict, spot_state: dict) -> float:
    """USDC free to margin a new perp position."""
    _check_mode(mode)
    if mode == UNIFIED:
        total, hold = _spot_usdc(spot_state)
        return max(total - hold, 0.0)
    return float(perp_state.get("withdrawable") or 0.0)


# Spot tokens the bot holds, by the coin they track. Bitcoin, Ether and Solana
# trade as Unit-bridged tokens; HYPE is native.
SPOT_TOKENS = {"UBTC": "BTC", "UETH": "ETH", "USOL": "SOL", "HYPE": "HYPE"}
# Perps quoted per thousand units are named with a lower-case k (kSHIB).
THOUSAND_PREFIX = "k"
# Oil is listed not by Hyperliquid itself but by trade.xyz, an exchange that runs on it
# and is margined from the same USDC. Hyperliquid answers for one exchange at a time, its
# own unless another is named, so oil's prices and positions have to be asked for apart.
OIL_EXCHANGE = "xyz"
OIL_PERPS = {"xyz:CL": "WTI OIL", "xyz:BRENTOIL": "BRENT OIL"}


def perp_coin(name: str) -> tuple[str, float]:
    """(coin, units per contract) for a perp's name."""
    if name.startswith(THOUSAND_PREFIX) and name[1:].isupper():
        return name[1:], 1_000.0
    return OIL_PERPS.get(name, name), 1.0


def positions(*perp_states: dict) -> list[dict]:
    """The open positions in what each exchange answered."""
    return [asset.get("position") or {} for state in perp_states for asset in state.get("assetPositions") or []]


def _missing(spot_state: dict, perp_states: list) -> str | None:
    """What the answers leave out, judging by whether they fit together."""
    usdc, hold = _spot_usdc(spot_state)
    listed = [position for position in positions(*perp_states) if float(position.get("szi") or 0.0)]
    if usdc <= 0:
        return "open positions or USDC on hold, but no USDC" if listed or hold > 0 else None
    # What is on hold is the margin of the positions.
    unexplained = hold - sum(float(position.get("marginUsed") or 0.0) for position in listed)
    if unexplained > usdc * HOLD_TOLERANCE:
        return f"no position for {unexplained / usdc:.1%} of the USDC, which is on hold"
    return None


def read_states(ask, oil: bool) -> tuple[dict, dict, dict]:
    """(perp state, spot state, perp state on oil's exchange or nothing unless `oil`).

    `ask(type, **params)` puts one question to Hyperliquid. Raises IncompleteAnswer when the
    answers leave out part of the account: traded on, it would be bought a second time.
    """
    both = [{}, {"dex": OIL_EXCHANGE}]
    # The second time oil's exchange is asked in any case: a position there, opened by hand,
    # holds USDC as well. So does an open order, and with one there is no telling.
    for exchanges in (both if oil else both[:1], both):
        spot_state = ask("spotClearinghouseState")
        perp_states = [ask("clearinghouseState", **exchange) for exchange in exchanges]
        missing = _missing(spot_state, perp_states)
        if not missing:
            break
        time.sleep(READ_AGAIN_SECONDS)
    if missing and not any(ask("openOrders", **exchange) for exchange in both):
        raise IncompleteAnswer(f"Hyperliquid lists {missing}")
    return perp_states[0], spot_state, perp_states[1] if oil else {}


def holdings(mode: str, perp_state: dict, spot_state: dict, oil_state: dict) -> dict[str, float]:
    """The account as {coin: amount}: spot tokens plus long perps, the rest in USDC.

    A long perp counts as the coin it tracks, and its notional comes out of the
    USDC, so the coins and the USDC add up to the account's equity. A short is
    left in the USDC: its weight is held there, and the shorts are sized from the
    signal, not from these holdings. `oil_state` is the perp state on the exchange
    oil trades on; whatever else is held there is not the bot's, and stays in the USDC.
    """
    held: dict[str, float] = {}
    for entry in spot_state.get("balances") or []:
        coin = SPOT_TOKENS.get(entry.get("coin"))
        if coin:
            held[coin] = held.get(coin, 0.0) + float(entry.get("total") or 0.0)
    long_usd = 0.0
    for position in positions(perp_state) + [p for p in positions(oil_state) if p["coin"] in OIL_PERPS]:
        size = float(position.get("szi") or 0.0)
        if size <= 0:
            continue
        coin, units = perp_coin(position["coin"])
        held[coin] = held.get(coin, 0.0) + size * units
        long_usd += float(position["positionValue"])
    held["USDC"] = usdc_equity(mode, perp_state, spot_state) - long_usd
    return held


def key_problem(ask, address: str) -> str | None:
    """What is wrong with the API wallet that has this address, or None while it stays valid.

    `ask` is as in read_states().
    """
    for wallet in ask("extraAgents"):
        if wallet["address"].lower() == address.lower():
            now, expires = datetime.now(timezone.utc), datetime.fromtimestamp(wallet["validUntil"] / 1000, timezone.utc)
            logger.info("The trading key is valid until %s", f"{expires:%Y-%m-%d %H:%M} UTC")
            if expires - now > KEY_WARNING:
                return None
            return f"The trading key {'expires' if expires > now else 'expired'} on {expires:%Y-%m-%d %H:%M} UTC"
    # Neither the account's own key nor a wallet without a name is on that list.
    if ask("userRole", user=address)["role"] == "missing":
        return "Hyperliquid does not know the trading key: it has expired or was removed"
    logger.info("Hyperliquid has no expiry date for the trading key")
    return None
