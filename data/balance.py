import logging
import requests

from constants import HYPERLIQUID_ACCOUNT_ADDRESS, HYPERLIQUID_PRIVATE_KEY
from data import hyperliquid_account
from data.hyperliquid_account import OIL_PERPS
from data.prices import hyperliquid_lists
from data.trading import key_address

logger = logging.getLogger(__name__)


FETCH_FAILED = "Hyperliquid balance fetch failed"


class Balance:
    HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"

    # In report order; the symbols track_symbols() adds come after these.
    TRACKED_SYMBOLS = ("BTC", "PAXG", "SOL", "SUI", "USDC",
                       "ETH", "DOGE", "XRP", "LINK", "HYPE", "BNB", "NEAR")

    def __init__(self):
        self._degraded: bool = False
        # Why, for the chat.
        self.problem = FETCH_FAILED
        self._extra_symbols: frozenset[str] = frozenset()
        self._listed: dict[str, bool] = {}

    @property
    def degraded(self) -> bool:
        """Whether the account could not be read in full during the last holdings() call.

        A failed read falls back to 0.0, which is indistinguishable from an empty
        account. That is how an exchange outage once persisted a $2.64 portfolio and
        turned a /performance baseline into +442,768%. Anything that stores or trades
        on these numbers has to consult this first.

        A missing account address counts as degraded too: it means nothing was read,
        not that nothing is held.
        """
        return self._degraded

    # A read that hangs holds up the account thread, and with it every trade.
    HTTP_TIMEOUT_SECONDS = 10

    def track_symbols(self, symbols) -> None:
        """Also read the account for these symbols, beyond TRACKED_SYMBOLS.

        A signal can name a token the static list does not know. It is tracked only
        when Hyperliquid lists a perp on it: anything else could be neither priced nor
        traded, and its target is reported as untracked instead. The listing is cached
        for the life of the process.

        A failed listing check marks the account degraded instead of dropping the
        symbol. A held position missing from the total would size every other leg
        against a smaller portfolio than the real one.
        """
        extra = set()
        for symbol in sorted(set(symbols) - set(self.TRACKED_SYMBOLS)):
            if symbol not in self._listed:
                listed = hyperliquid_lists(symbol)
                if listed is None:
                    self._degraded = True
                    continue
                if not listed:
                    logger.warning("Hyperliquid lists no perp on %s — not tracked", symbol)
                self._listed[symbol] = listed
            if self._listed[symbol]:
                extra.add(symbol)
        if extra - self._extra_symbols:
            logger.info("Tracking beyond the static list: %s", ", ".join(sorted(extra)))
        self._extra_symbols = frozenset(extra)

    def _hyperliquid_info(self, request_type: str, **params) -> dict:
        response = requests.post(
            self.HYPERLIQUID_INFO_URL,
            json={"type": request_type, "user": HYPERLIQUID_ACCOUNT_ADDRESS, **params},
            timeout=self.HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    def key_problem(self) -> str | None:
        """What is wrong with the key the bot trades with, or None while it stays valid."""
        if not (HYPERLIQUID_ACCOUNT_ADDRESS and HYPERLIQUID_PRIVATE_KEY):
            return None
        return hyperliquid_account.key_problem(self._hyperliquid_info, key_address(HYPERLIQUID_PRIVATE_KEY))

    def _hyperliquid_state(self) -> tuple[str, dict, dict, dict]:
        """What hyperliquid_account.holdings() takes, raising on any failed read.

        Oil's exchange is left alone while no oil is tracked: an outage there should not
        stop a book that holds none.
        """
        oil = not self._extra_symbols.isdisjoint(OIL_PERPS.values())
        return (self._hyperliquid_info("userAbstraction"),
                *hyperliquid_account.read_states(self._hyperliquid_info, oil))

    def holdings(self, symbols) -> dict[str, float]:
        """The account as {symbol: amount}: every tracked symbol, held or not.

        `symbols` are tracked too, where Hyperliquid lists them. That is checked here,
        after the reset, so that a failed check is still in `degraded` for the caller.
        """
        self._degraded, self.problem = False, FETCH_FAILED
        self.track_symbols(symbols)
        tracked = (*self.TRACKED_SYMBOLS, *sorted(self._extra_symbols))
        if not HYPERLIQUID_ACCOUNT_ADDRESS:
            logger.warning("HYPERLIQUID_ACCOUNT_ADDRESS not set; Hyperliquid balances will be 0.")
            self._degraded = True
            return dict.fromkeys(tracked, 0.0)
        try:
            held = hyperliquid_account.holdings(*self._hyperliquid_state())
        except Exception as err:
            logger.exception("Error fetching balances from Hyperliquid")
            self._degraded = True
            if isinstance(err, hyperliquid_account.IncompleteAnswer):
                self.problem = str(err)
            return dict.fromkeys(tracked, 0.0)
        ignored = sorted(set(held) - set(tracked))
        if ignored:
            logger.warning("Ignoring untracked Hyperliquid holdings: %s", ", ".join(ignored))
        return {symbol: held.get(symbol, 0.0) for symbol in tracked}
