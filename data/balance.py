import logging
import requests
from web3 import Web3

from constants import HYPERLIQUID_ACCOUNT_ADDRESS, META_MASK
from data import hyperliquid_account
from data.hyperliquid_account import OIL_EXCHANGE, OIL_PERPS
from data.prices import hyperliquid_lists

logger = logging.getLogger(__name__)


class Balance:
    ARBITRUM_RPC = "https://arbitrum-one-rpc.publicnode.com"
    HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"

    ERC20_ABI = [
        {
            "constant": True,
            "type": "function",
            "name": "balanceOf",
            "inputs": [{"name": "_owner", "type": "address"}],
            "outputs": [{"name": "balance", "type": "uint256"}],
        },
        {
            "constant": True,
            "type": "function",
            "name": "decimals",
            "inputs": [],
            "outputs": [{"name": "", "type": "uint8"}],
        },
        {
            "constant": True,
            "type": "function",
            "name": "symbol",
            "inputs": [],
            "outputs": [{"name": "", "type": "string"}],
        },
    ]

    # In report order; the symbols track_symbols() adds come after these.
    TRACKED_SYMBOLS = ("BTC", "PAXG", "SOL", "SUI", "USDC",
                       "ETH", "DOGE", "XRP", "LINK", "HYPE", "BNB", "NEAR")

    LEVERAGE_TOKENS = {
        "BTCBULL2X": "0xe3254397f5D9C0B69917EBb49B49e103367B406f",
        "BTCBULL4X": "0xd49d22f2a2f05B2088fD42503409E430a8a7D827",
        "ETHBULL4X": "0xBf4aB4224B2AC26667Cd4b8A0E5134D55cB0B293",
    }

    def __init__(self):
        self._w3: Web3 | None = None
        self._contracts: dict = {}
        self._degraded: bool = False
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

    # web3 defaults to no request timeout, so a stalled socket blocks the caller
    # forever. Every call here runs on the bot's single event loop: one hung read
    # takes down command handling for the whole process.
    HTTP_TIMEOUT_SECONDS = 10

    @property
    def w3(self) -> Web3:
        if self._w3 is None or not self._w3.is_connected():
            self._w3 = Web3(Web3.HTTPProvider(
                self.ARBITRUM_RPC, request_kwargs={"timeout": self.HTTP_TIMEOUT_SECONDS}
            ))
            if not self._w3.is_connected():
                logger.warning("Unable to connect to Arbitrum RPC at %s", self.ARBITRUM_RPC)
        return self._w3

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

    def get_leverage_balance(self) -> dict:
        return {
            name: self._get_erc20_balance(address)
            for name, address in self.LEVERAGE_TOKENS.items()
        }

    def _get_contract(self, token_contract: str):
        checksum = Web3.to_checksum_address(token_contract)
        if checksum not in self._contracts:
            self._contracts[checksum] = self.w3.eth.contract(address=checksum, abi=self.ERC20_ABI)
        return self._contracts[checksum]

    def _get_erc20_balance(self, token_contract: str) -> float:
        try:
            contract = self._get_contract(token_contract)
            balance = contract.functions.balanceOf(Web3.to_checksum_address(META_MASK)).call()
            decimals = contract.functions.decimals().call()
            return balance / (10 ** decimals)
        except Exception:
            logger.exception("Error fetching token balance for contract %s", token_contract)
            return 0.0

    def _hyperliquid_info(self, request_type: str, **params) -> dict:
        response = requests.post(
            self.HYPERLIQUID_INFO_URL,
            json={"type": request_type, "user": HYPERLIQUID_ACCOUNT_ADDRESS, **params},
            timeout=self.HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    def _hyperliquid_state(self) -> tuple[str, dict, dict]:
        """(account mode, perp state, spot state), raising on any failed read."""
        return (self._hyperliquid_info("userAbstraction"),
                self._hyperliquid_info("clearinghouseState"),
                self._hyperliquid_info("spotClearinghouseState"))

    def _oil_state(self) -> dict:
        """The perp state on the exchange oil trades on, or nothing while no oil is tracked:
        an outage there should not stop a book that holds none."""
        if self._extra_symbols.isdisjoint(OIL_PERPS.values()):
            return {}
        return self._hyperliquid_info("clearinghouseState", dex=OIL_EXCHANGE)

    def holdings(self, symbols) -> dict[str, float]:
        """The account as {symbol: amount}: every tracked symbol, held or not.

        `symbols` are tracked too, where Hyperliquid lists them. That is checked here,
        after the reset, so that a failed check is still in `degraded` for the caller.
        """
        self._degraded = False
        self.track_symbols(symbols)
        tracked = (*self.TRACKED_SYMBOLS, *sorted(self._extra_symbols))
        if not HYPERLIQUID_ACCOUNT_ADDRESS:
            logger.warning("HYPERLIQUID_ACCOUNT_ADDRESS not set; Hyperliquid balances will be 0.")
            self._degraded = True
            return dict.fromkeys(tracked, 0.0)
        try:
            held = hyperliquid_account.holdings(*self._hyperliquid_state(), self._oil_state())
        except Exception:
            logger.exception("Error fetching balances from Hyperliquid")
            self._degraded = True
            return dict.fromkeys(tracked, 0.0)
        ignored = sorted(set(held) - set(tracked))
        if ignored:
            logger.warning("Ignoring untracked Hyperliquid holdings: %s", ", ".join(ignored))
        return {symbol: held.get(symbol, 0.0) for symbol in tracked}
