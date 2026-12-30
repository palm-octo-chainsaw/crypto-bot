"""Orders on Hyperliquid, placed through ccxt."""

import logging
import ccxt

from data.hyperliquid_account import OIL_EXCHANGE

logger = logging.getLogger(__name__)


# Worst price a Hyperliquid market order may fill at, as a fraction of the mid.
# Hyperliquid has no true market order: ccxt sends an IOC limit this far through
# the book, and anything the book cannot fill inside it is cancelled.
HYPERLIQUID_SLIPPAGE = 0.01


class Hyperliquid(ccxt.hyperliquid):
    """ccxt's Hyperliquid client, which signs nothing but what the bot asks for."""

    def initialize_client(self) -> bool:
        """Skip what ccxt does before the first order: with the account's key it approves a
        fee of up to 0.01% of every order for ccxt's makers, and names them its referrer.
        Its `builderFee` option only turns that into a fee of 0%."""
        return True


def create_hyperliquid(account_address: str, agent_key: str):
    """Hyperliquid spot and perps, signed by an API wallet trading for the main account.

    An API (agent) wallet can place and cancel orders but cannot withdraw, so the
    key the bot holds cannot move funds off the account.
    """
    exchange = Hyperliquid({
        "walletAddress": account_address,
        "privateKey": agent_key,
        "enableRateLimit": True,
        "options": {"defaultType": "swap", "defaultSlippage": HYPERLIQUID_SLIPPAGE,
                    # Of the exchanges others run on Hyperliquid, only the one oil trades on.
                    # ccxt would load nine, and fail whenever one of them can't be read.
                    "fetchMarkets": {"hip3": {"dexes": [OIL_EXCHANGE]}}},
    })
    exchange.load_markets()
    return exchange


def key_address(agent_key: str) -> str:
    """The address of the API wallet that a private key belongs to."""
    return ccxt.hyperliquid().eth_get_address_from_private_key(agent_key)


def apply_precision(exchange, symbol: str, amount: float) -> float:
    return float(exchange.amount_to_precision(symbol, amount))


def min_notional(exchange, symbol: str) -> float:
    """Exchange-enforced minimum order value in quote currency, 0.0 if unknown.

    The exchange rejects an order under it, whatever our own minimum is.
    """
    market = (exchange.markets or {}).get(symbol) or {}
    cost_limits = (market.get("limits") or {}).get("cost") or {}
    try:
        return float(cost_limits.get("min") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def effective_min_usd(exchange, symbol: str, floor: float) -> float:
    """The larger of our own minimum and the exchange's, so a leg can't pass locally
    and then be rejected on submission."""
    return max(floor, min_notional(exchange, symbol))


def _restore_order_identity(order: dict, symbol: str, side: str) -> dict:
    """Fill in what the venue left out of its order response.

    Some venues answer a market order with the fill alone — no coin or side — so
    ccxt parses `symbol` and `side` as None. That once reached Telegram as
    "✅ `23.33` None" and, worse, `_persist_trades` wrote the row with an empty
    symbol and no price, leaving those fills unattributable in the trade history.
    We asked for this order, so the request is the authority on what it was; only
    fields the venue actually returned win.
    """
    order["symbol"] = order.get("symbol") or symbol
    order["side"] = order.get("side") or side
    return order


def _hyperliquid_fill_fee(exchange, symbol: str, order_id: str | None, since: int) -> dict:
    """Fee paid on a Hyperliquid order, summed over its fills.

    The order response carries the fill but not the fee, which only the user's
    fills report. Best effort: a failed lookup leaves the trade without a fee.
    """
    if order_id is None:
        return {}
    try:
        fills = [t for t in exchange.fetch_my_trades(symbol, since=since)
                 if str(t.get("order")) == str(order_id)]
    except Exception as err:
        logger.warning("Failed to fetch Hyperliquid fill fee for %s: %s", order_id, err)
        return {}
    fees = [t["fee"] for t in fills if t.get("fee") and t["fee"].get("cost") is not None]
    if not fees:
        return {}
    return {"cost": sum(float(f["cost"]) for f in fees), "currency": fees[0].get("currency")}


def place_hyperliquid_order(exchange, symbol: str, side: str, amount: float, price: float,
                            reduce_only: bool, dry_run: bool) -> dict:
    """Market order on a Hyperliquid spot pair or perp.

    `price` is the reference the slippage limit is set from. Only a perp can be
    reduce-only, so a spot order carries no such flag.
    """
    if dry_run:
        logger.info("[DRY RUN] %s %s on %s%s", side.upper(), amount, symbol,
                    " (reduce-only)" if reduce_only else "")
        return {"symbol": symbol, "side": side, "amount": amount, "dry_run": True}
    logger.info("Executing: %s %s on %s%s", side.upper(), amount, symbol,
                " (reduce-only)" if reduce_only else "")
    since = exchange.milliseconds()
    order = _restore_order_identity(
        exchange.create_order(symbol, "market", side, amount, price,
                              {"reduceOnly": True} if reduce_only else {}),
        symbol, side,
    )
    order["amount"] = order.get("filled") or order.get("amount") or amount
    average = order.get("average") or order.get("price")
    order["cost"] = order.get("cost") or (order["amount"] * average if average else None)
    fee = order.get("fee") or _hyperliquid_fill_fee(exchange, symbol, order.get("id"), since)
    order["fee_amount"] = fee.get("cost")
    order["fee_currency"] = fee.get("currency")
    order["fee_rate"] = fee.get("rate")
    logger.info("Order filled: id=%s status=%s filled=%s fee=%s %s",
                order.get("id"), order.get("status"), order["amount"],
                order["fee_amount"], order["fee_currency"])
    return order
