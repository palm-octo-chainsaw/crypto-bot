"""What Hyperliquid answers about an account, for the exchanges the tests stand in for it."""
import json


def _name(symbol: str) -> str:
    """Hyperliquid's name for the perp behind one of ccxt's symbols."""
    base = symbol.split("/")[0]
    if base.startswith("XYZ-"):
        return f"xyz:{base[4:]}"
    return f"k{base[1:]}" if base == "KSHIB" else base


def account_answer(request: dict, exchange, tokens=None, mode="unifiedAccount"):
    """The answer to `request` for a unified account with `exchange.positions` and `exchange.free_usdc`.

    Its spot USDC is the whole balance, of which the positions' margin is on hold.
    """
    listed = []
    for position in exchange.positions:
        price = float(exchange.markets.get(position["symbol"], {"info": {"midPx": "0"}})["info"]["midPx"])
        size = position["contracts"] if position["side"] == "long" else -position["contracts"]
        listed.append({"position": {"coin": _name(position["symbol"]), "szi": str(size),
                                    "positionValue": str(position["contracts"] * price),
                                    "marginUsed": str(position["contracts"] * price)}})
    hold = sum(float(entry["position"]["marginUsed"]) for entry in listed)
    balances = [{"coin": "USDC", "total": str(exchange.free_usdc + hold), "hold": str(hold)}]
    balances += [{"coin": token, "total": str(total), "hold": "0.0"} for token, total in (tokens or {}).items()]
    on_oils = bool(request.get("dex"))
    return {
        "userAbstraction": json.dumps(mode),  # ccxt returns a bare string as raw JSON
        "clearinghouseState": {"withdrawable": "0.0", "assetPositions": [
            entry for entry in listed if entry["position"]["coin"].startswith("xyz:") is on_oils]},
        "spotClearinghouseState": {"balances": balances},
        "openOrders": [],
    }[request["type"]]
