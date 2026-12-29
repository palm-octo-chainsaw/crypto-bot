import time

from utils.helpers import load_json, setup_logging, split_shorts
from data.prices import fetch_prices
from data.fx import money, rate_now
from data.trading import create_hyperliquid
from data.database import (
    Fee, record_snapshot, record_trade, get_latest_signal_id, get_latest_allocations, has_collapsed,
    mark_signal_traded,
)
from data.hyperliquid_account import UNIFIED, UnsupportedAccountMode, perp_coin
from data.hyperliquid_book import (
    OIL_NAMES, account_state, execute_legs, mid_price, open_perps, perp_symbol, refresh_prices,
)
from data.longs import plan_longs
from data.shorts import held_shorts, plan_shorts
from summary import Summary
from data.balance import Balance
import constants
from constants import (
    HYPERLIQUID_ACCOUNT_ADDRESS, HYPERLIQUID_PRIVATE_KEY,
    MIN_TRADE_USD, REBALANCE_RESERVE_PCT, SNAPSHOT_GATE_MAX_AGE_HOURS, SNAPSHOT_GATE_MIN_RATIO,
)


logger = setup_logging('info')

STABLE = "USDC"
REBALANCE_THRESHOLD_PCT = 3.0
# Summary lines for tokens both held and targeted below this are dust and left out.
SUMMARY_MIN_PCT = 0.05
# USDC missing by less than a cent is rounding, not a shortfall to report.
MIN_SHORTFALL_USD = 0.01
# How far a coin may be off its target, as a share of that, when a rebalance is finished
# later. What was filled the first time has only drifted since, and is left alone.
FINISH_TOLERANCE = 0.1
# How long to use a loaded market list. Loading it takes seven seconds, and apart from the
# prices, which are read again every time, it hardly ever changes.
MARKETS_TTL_SECONDS = 3600
IMPLAUSIBLE_TOTAL_REPLY = (
    f"⚠️ Hyperliquid shows the account empty, or below {SNAPSHOT_GATE_MIN_RATIO:.0%} of its last snapshot — "
    "refusing to trade on what looks like a failed read. After a withdrawal that large, trading resumes "
    f"{SNAPSHOT_GATE_MAX_AGE_HOURS:g} hours after that snapshot.")


class AccountUnreadable(RuntimeError):
    """Hyperliquid did not say what the account holds: its value is unknown, not zero."""


def _trade_status(trade: dict) -> str:
    if trade.get("dust"):
        return "dust"
    if trade.get("skipped"):
        return "skipped"
    if trade.get("unfunded"):
        return "unfunded"
    if trade.get("error"):
        return "error"
    if trade.get("dry_run"):
        return "dry_run"
    return "filled"


def _complete(trades: list) -> bool:
    """Whether a rebalance did all it set out to: no order failed, and none was cut short."""
    return not any(t.get("wanted") or _trade_status(t) == "error" for t in trades)


def _side_label(trade: dict) -> str:
    """BUY/SELL for a long; a short's leg says what it does to the short."""
    if trade.get("short"):
        return "COVER" if trade.get("side") == "buy" else "SHORT"
    return (trade.get("side") or "").upper()


def _format_trade_line(trade: dict) -> str:
    status = _trade_status(trade)
    symbol = OIL_NAMES.get(trade["symbol"], trade["symbol"])
    side = _side_label(trade)
    qty = f"`{trade.get('amount')}`"

    if status == "dust":
        return (f"🔸 DUST {symbol} ({money(trade['usd_value'])}) — "
                f"below {money(trade.get('min_usd', MIN_TRADE_USD))} minimum")
    if status == "skipped":
        if trade.get("short"):
            return f"⏭️ SKIP {symbol} short — no Hyperliquid perp, held in {STABLE}"
        return f"⏭️ SKIP {symbol} — no exchange pair available"
    if status == "unfunded":
        return (f"🚧 {trade['label']} — not all opened, Hyperliquid is ${trade['usd_value']:.2f} "
                f"{STABLE} short (deposit {STABLE} there)")
    if status == "error":
        return f"❌ {side} {symbol}: trade failed (see logs)"
    if status == "dry_run":
        return f"📋 {side} {qty} {symbol}"
    if trade.get("wanted"):
        return f"🟡 {side} {qty} of `{trade['wanted']}` {symbol} — partly filled, id: {trade.get('id', '?')}"
    return f"✅ {side} {qty} {symbol} — id: {trade.get('id', '?')}"


def _trade_valuation(order: dict, prices: dict) -> tuple[float | None, float | None]:
    """USD (price, value) of a filled order, from the fill where the venue reports it.

    Everything trades against STABLE, so the fill's average price and cost are
    already USD.
    """
    base = (order.get("symbol") or "").split("/")[0]
    amount = order.get("amount") or 0
    price = order.get("average") or order.get("price") or prices.get(base)
    usd_value = order.get("cost") or (amount * price if price else None)
    return price, usd_value


def _unattempted_legs(legs, reason: str) -> list:
    return [{"symbol": f"{token}/{STABLE}", "side": side, "amount": amount, "error": reason}
            for side, planned in legs
            for token, amount in planned.items()]


class Portfolio:
    _exchange = None
    _markets_loaded_at = 0.0
    # Of the last live rebalance: whether it filled any order, and whether it left some undone.
    placed = False
    unfinished = False

    def __init__(self):
        self.summary: Summary = Summary()
        self.balance: Balance = Balance()
        self.targets: dict = load_json("config/targets.json")
        self.holdings: dict = self.balance.holdings(self.targets)
        self.send_rebalance: bool = False

    def _hyperliquid(self):
        """The connection to Hyperliquid, with its prices as of now."""
        now = time.monotonic()
        if self._exchange is None or now - self._markets_loaded_at > MARKETS_TTL_SECONDS:
            self._exchange = create_hyperliquid(HYPERLIQUID_ACCOUNT_ADDRESS, HYPERLIQUID_PRIVATE_KEY)
            self._markets_loaded_at = now
        else:
            # It may have idled for most of an hour, and a request on a dead connection fails.
            self._exchange.session.close()
            refresh_prices(self._exchange)
        return self._exchange

    def get_targets(self) -> dict:
        return self.targets

    def set_target(self, symbol: str, percent: int) -> dict:
        self.targets[symbol] = percent
        logger.debug("Target for %s set to %d%%", symbol, percent)
        return self.targets

    def untracked_targets(self) -> dict[str, float]:
        """Targets with weight on a symbol the portfolio does not track.

        The rebalance plan only covers tracked symbols, so a signal naming anything
        else — NEAR, before it was tracked — had its share dropped without a word and
        left sitting in the stable coin. Callers surface this instead.
        """
        return {symbol: pct for symbol, pct in self.targets.items()
                if pct and symbol not in self.holdings}

    def _untracked_notice(self) -> str | None:
        untracked = self.untracked_targets()
        if not untracked:
            return None
        listed = ", ".join(f"{symbol} {pct}%" for symbol, pct in untracked.items())
        logger.error("Targets on untracked symbols are not rebalanced: %s", listed)
        return f"⚠️ Not tracked by the bot, left in {STABLE}: {listed}"

    def update_portfolio(self) -> None:
        # Every target key counts, including 0%: a token the latest signal dropped is
        # still held until the rebalance sells it.
        self.holdings = self.balance.holdings(self.targets)
        logger.debug("Portfolio updated: %s", self.holdings)

    def read_holdings(self) -> dict[str, float]:
        """The account's coins, or AccountUnreadable rather than zeros that look like a loss."""
        self.update_portfolio()
        if self.balance.degraded:
            raise AccountUnreadable("Hyperliquid could not be read. Try again in a minute.")
        return self.holdings

    def read_total(self) -> float:
        """The account's USD value, or AccountUnreadable when it can't be known."""
        self.read_holdings()
        _, _, total_value = self.fetch_live_data()
        if self._implausible(total_value):
            raise AccountUnreadable("Hyperliquid shows the account empty or far below its last snapshot, "
                                    "which looks like a failed read. Try again in a minute.")
        return total_value

    def fetch_live_data(self) -> tuple[dict, dict, float]:
        """(prices, USD values, total) of the coins held or wanted.

        A coin Hyperliquid delists has no price, which must not stop the trades in all the
        others. Only one that is held has to have one, or the total would be wrong. One that
        is just wanted is dropped from the holdings, and so reported as untracked.
        """
        needed = [symbol for symbol, amount in self.holdings.items() if amount or self.targets.get(symbol)]
        prices = fetch_prices(needed, required={symbol for symbol in needed if self.holdings[symbol]})
        for symbol in needed:
            if symbol not in prices:
                del self.holdings[symbol]
        values = {symbol: self.holdings[symbol] * price for symbol, price in prices.items()}
        total_value = sum(values.values())
        logger.debug("Total: %s", total_value)
        return prices, values, total_value

    def evaluate_symbol(self, values: dict, total_value: float) -> None:
        for symbol, value in values.items():
            current_pct = value / total_value * 100 if total_value else 0.0
            target_pct = float(self.targets[symbol])
            diff = current_pct - target_pct
            arrow = "🔺" if diff > 0 else "🔻"

            if current_pct >= SUMMARY_MIN_PCT or target_pct >= SUMMARY_MIN_PCT:
                self.summary.add_summary(
                    f"${symbol}: {current_pct:.2f}% (Target: {target_pct:.2f}%) {arrow} {diff:.2f}%"
                )

            if abs(diff) > REBALANCE_THRESHOLD_PCT:
                self.summary.add_rebalance(
                    f"⚠️ *Rebalance Needed*: ${symbol} is off by {diff:+.2f}% "
                    f"(Current: {current_pct:.2f}%; Target: {target_pct:.2f}%)"
                )
                self.send_rebalance = True

    def evaluate_shorts(self, total_value: float) -> None:
        """Report each short held on Hyperliquid against the latest signal's.

        The targets file holds long weights only, and the margin behind a short is
        counted as USDC, so without this /check shows an all-USDC book as balanced
        whatever the shorts are doing. A read failure is reported, never raised:
        the longs above it are still worth showing.
        """
        shorts, notice = self._latest_shorts()
        if shorts is None:
            if notice:
                self.summary.add_summary(f"\n{notice}")
            return
        if not HYPERLIQUID_ACCOUNT_ADDRESS or not HYPERLIQUID_PRIVATE_KEY:
            self.summary.add_summary("\n⚠️ Hyperliquid credentials not set — shorts not shown.")
            return
        try:
            exchange = self._hyperliquid()
            symbols = {coin: perp_symbol(exchange, coin) for coin in shorts}
            held_usd = self._held_shorts_usd(exchange, symbols)
        except Exception as err:
            logger.exception("Could not read Hyperliquid shorts: %s", err)
            self.summary.add_summary("\n⚠️ Could not read Hyperliquid shorts. Check logs for details.")
            return
        if not shorts and not held_usd:
            return

        self.summary.add_summary("\n🔻 *Shorts*")
        for coin in sorted(shorts.keys() | held_usd.keys()):
            if coin in symbols and symbols[coin] is None:
                self.summary.add_summary(f"${coin}: no Hyperliquid perp — held in {STABLE}")
                continue
            self._report_short(coin, held_usd.get(coin, 0.0), shorts.get(coin, 0.0), total_value)

    def _report_short(self, coin: str, held_usd: float, target_pct: float, total_value: float) -> None:
        current_pct = held_usd / total_value * 100 if total_value else 0.0
        diff = current_pct - target_pct
        arrow = "🔺" if diff > 0 else "🔻"
        self.summary.add_summary(
            f"${coin}: {current_pct:.2f}% short (Target: {target_pct:.2f}%) {arrow} {diff:.2f}%"
        )
        if abs(diff) > REBALANCE_THRESHOLD_PCT:
            self.summary.add_rebalance(
                f"⚠️ *Rebalance Needed*: ${coin} short is off by {diff:+.2f}% "
                f"(Current: {current_pct:.2f}%; Target: {target_pct:.2f}%)"
            )
            self.send_rebalance = True

    def perp_lines(self) -> list[str]:
        """/balance's perp section: each open Hyperliquid perp's size and side.

        Empty when none are open; a notice when they cannot be read, so the
        balances above it are still shown.
        """
        if not HYPERLIQUID_ACCOUNT_ADDRESS or not HYPERLIQUID_PRIVATE_KEY:
            return ["⚠️ Hyperliquid credentials not set — perps not shown."]
        try:
            exchange = self._hyperliquid()
            positions = [(OIL_NAMES.get(p["symbol"]) or p["symbol"].split("/")[0],
                          float(p.get("contracts") or 0), p.get("side"))
                         for p in open_perps(exchange)]
        except Exception as err:
            logger.exception("Could not read Hyperliquid perps: %s", err)
            return ["⚠️ Could not read Hyperliquid perps. Check logs for details."]
        return [f"{name}: {contracts} {side}" for name, contracts, side in sorted(positions) if contracts]

    @staticmethod
    def _held_shorts_usd(exchange, symbols: dict[str, str | None]) -> dict[str, float]:
        """Open shorts as {coin: USD notional at the mid}.

        A coin Hyperliquid lists per thousand (SHIB as kSHIB) is named as the signal
        names it, also when the signal no longer names it: the perp's own name says
        whether it is one, where ccxt's upper-cased base (KSHIB, but also KAS) cannot.
        """
        coins = {symbol: coin for coin, symbol in symbols.items() if symbol}
        held = {}
        for symbol, contracts in held_shorts(exchange).items():
            price = mid_price(exchange, symbol)
            if price is None:
                raise ValueError(f"no price on Hyperliquid for {symbol}")
            info = exchange.markets[symbol].get("info") or {}
            name = coins.get(symbol) or perp_coin(info.get("name") or symbol.split("/")[0])[0]
            held[name] = contracts * price
        return held

    def _compute_rebalance(self, prices: dict, values: dict, total_value: float) -> dict[str, float]:
        usable_value = total_value * (1 - REBALANCE_RESERVE_PCT / 100)
        return {
            symbol: ((self.targets[symbol] / 100) * usable_value - values[symbol]) / prices[symbol]
                    if prices[symbol] > 0 else 0.0
            for symbol in values
        }

    def calculate_rebalance(self, prices: dict, values: dict, total_value: float) -> dict[str, float]:
        rebalance = self._compute_rebalance(prices, values, total_value)

        self.summary.add_rebalance("\n🧮 *Rebalance Plan*\n")
        for symbol, amount in rebalance.items():
            if abs(amount) < 1e-6:
                continue
            action = "Buy" if amount > 0 else "Sell"
            self.summary.add_rebalance(
                f"{action} [{abs(amount):.8f}] ${symbol} | {money(amount * prices[symbol])}"
            )
        return rebalance

    def _record_snapshot(self, prices: dict, values: dict, total_value: float, partial: bool = False) -> None:
        record_snapshot(
            signal_id=get_latest_signal_id(),
            total_value_usd=total_value,
            balances=self.holdings,
            prices=prices,
            values_usd=values,
            targets=self.targets,
            partial=partial,
            display_rate=rate_now(),
        )

    def snapshot(self) -> None:
        """Record what the account is worth, or raise AccountUnreadable."""
        self.read_holdings()
        self._record_snapshot(*self.fetch_live_data())

    def listener(self) -> str:
        # A check that failed halfway left its lines behind.
        self.summary.clear()
        self.send_rebalance = False
        self.update_portfolio()
        prices, values, total_value = self.fetch_live_data()
        self.evaluate_symbol(values, total_value)
        self.evaluate_shorts(total_value)
        untracked = self._untracked_notice()
        if untracked:
            self.summary.add_summary(f"\n{untracked}")
        if self.send_rebalance:
            self.calculate_rebalance(prices, values, total_value)

        degraded = self.balance.degraded
        if degraded:
            logger.error("Balances degraded — recording snapshot as partial")
            self.summary.add_summary("\n⚠️ Partial snapshot — Hyperliquid balance fetch failed")
            # What was not read cannot be called within the threshold.
            self.send_rebalance = True

        # Recorded either way: a partial row keeps the audit trail without ever
        # being read back as a baseline (see data.database._clean_snapshot).
        self._record_snapshot(prices, values, total_value, partial=degraded)
        return self.summary.flush_summary()

    def _plan_trades(self, rebalance: dict, prices: dict) -> tuple[dict, dict, list]:
        """Classify rebalance amounts into sells, buys, and trades too small to execute."""
        sells, buys, skipped = {}, {}, []
        for symbol, amount in rebalance.items():
            if symbol == STABLE or abs(amount) < 1e-6:
                continue
            if symbol not in prices:
                logger.warning("No price data for %s — skipping", symbol)
                continue

            usd_value = abs(amount) * prices[symbol]
            side = "sell" if amount < 0 else "buy"

            if usd_value < MIN_TRADE_USD:
                logger.info("Trade for %s ($%.2f) below minimum $%.2f — skipping", symbol, usd_value, MIN_TRADE_USD)
                skipped.append({"symbol": symbol, "side": side, "amount": amount, "usd_value": usd_value, "dust": True})
            elif amount < 0:
                sells[symbol] = abs(amount)
            else:
                buys[symbol] = amount
        return sells, buys, skipped

    def _save_rebalance(self, results: list, prices: dict, settled: bool) -> str | None:
        """Store a live rebalance's trades and, when `settled`, that the signal is traded.

        A failure is returned as a notice, never raised: the orders are placed, and the reply
        that lists them would be lost. A signal left unmarked is only tried again, from what
        the account holds by then.
        """
        try:
            if settled:
                mark_signal_traded()
            self._persist_trades(results, prices)
        except Exception as err:
            logger.exception("Could not save the rebalance: %s", err)
            return "⚠️ The database could not be written, so trades are missing from the history."
        return None

    def _persist_trades(self, results: list, prices: dict) -> None:
        trades = [(trade, status) for trade in results
                  if (status := _trade_status(trade)) in ("filled", "error")]
        if not trades:
            return
        signal_id = get_latest_signal_id()
        display_rate = rate_now()
        for trade, status in trades:
            if status == "filled":
                price, usd_value = _trade_valuation(trade, prices)
            else:
                # Nothing traded, so there is no fill to value.
                price, usd_value = prices.get((trade.get("symbol") or "").split("/")[0]), None
            record_trade(
                signal_id=signal_id,
                symbol=trade.get("symbol") or "",
                side=trade.get("side") or "",
                amount=trade.get("amount", 0),
                price=price,
                usd_value=usd_value,
                status=status,
                order_id=trade.get("id"),
                dry_run=False,
                fee=Fee(trade.get("fee_amount"), trade.get("fee_currency"), trade.get("fee_rate")),
                # Spot is always long; only a Hyperliquid perp leg can be short.
                direction="short" if trade.get("short") else "long",
                perp=bool(trade.get("perp")),
                display_rate=display_rate,
            )

    def _refusal(self) -> str | None:
        """Why the rebalance cannot trade at all, or None when it can."""
        if not (HYPERLIQUID_ACCOUNT_ADDRESS and HYPERLIQUID_PRIVATE_KEY):
            return "⚠️ Hyperliquid credentials not set — cannot execute trades."

        self.update_portfolio()
        if self.balance.degraded:
            # What could not be read counts as 0.0, so it looks sold already.
            # Rebalancing on that trades the rest of the book toward a portfolio
            # that does not exist.
            logger.error("Refusing to rebalance: balances degraded")
            return f"⚠️ {self.balance.problem} — refusing to trade on incomplete holdings."

        missing = sorted(set(self.holdings) - set(self.targets))
        if missing:
            # A tracked symbol with no target would raise KeyError mid-plan; treating
            # it as 0% instead would sell the whole position on a config typo.
            logger.error("Refusing to rebalance: no target for %s", ", ".join(missing))
            return (f"⚠️ No target set for {', '.join(missing)} in config/targets.json "
                    f"— refusing to rebalance.")
        return None

    @staticmethod
    def _implausible(total_value: float) -> bool:
        """Whether the account's total looks like a failed read rather than what it holds.

        Hyperliquid can answer without an error and still leave balances out. They would
        count as sold, and the rebalance would close everything else to match.
        """
        if total_value <= 0:
            return True
        try:
            return has_collapsed(total_value)
        except Exception as err:
            logger.exception("Could not compare the total with the last snapshot: %s", err)
            return False

    def finish_rebalance(self) -> str:
        """Trade what the last live rebalance left undone, and nothing else."""
        return self.execute_rebalance(dry_run=False, tolerance=FINISH_TOLERANCE)

    def execute_rebalance(self, dry_run: bool = True, tolerance: float = 0.0) -> str:
        """Bring the account to the targets and the latest signal's shorts, and say what was done.

        A coin off its target by no more than `tolerance`, as a share of that, is left as it is.
        """
        self.placed = False
        refusal = self._refusal()
        if refusal:
            return refusal

        prices, values, total_value = self.fetch_live_data()
        if self._implausible(total_value):
            logger.error("Refusing to rebalance: a total of $%.2f is implausible", total_value)
            return IMPLAUSIBLE_TOTAL_REPLY
        rebalance = {
            symbol: amount for symbol, amount in self._compute_rebalance(prices, values, total_value).items()
            if abs(amount) * prices[symbol] >= tolerance * self.targets[symbol] / 100 * total_value}

        sells, buys, skipped = self._plan_trades(rebalance, prices)
        untracked = self._untracked_notice()
        traded, notice = self._execute_hyperliquid(sells, buys, prices, total_value, dry_run, tolerance)
        shorts_acted = any(_trade_status(t) != "dust" for t in traded)
        results = skipped + traded
        unsaved = None
        if not dry_run:
            settled = not notice and _complete(traded)
            self.placed = any(_trade_status(t) == "filled" for t in traded)
            self.unfinished = not settled and (self.placed or self.unfinished)
            unsaved = self._save_rebalance(results, prices, settled)
        notices = [n for n in (untracked, notice, unsaved) if n]

        if not sells and not buys and not shorts_acted and not notice:
            if results:
                lines = ["🔄 *Rebalance — nothing executable*\n"] + [_format_trade_line(t) for t in results]
            else:
                lines = ["✅ Portfolio is balanced — no trades needed."]
            return "\n".join(lines + notices)

        mode = "DRY RUN" if dry_run else "LIVE"
        lines = [f"🔄 *Rebalance {mode}*\n"]
        lines += notices
        lines += [_format_trade_line(t) for t in results]
        return "\n".join(lines)

    def _execute_hyperliquid(self, sells: dict, buys: dict, prices: dict, total_value: float,
                             dry_run: bool, tolerance: float = 0.0) -> tuple[list, str | None]:
        """Trade Hyperliquid toward the longs given and the latest signal's shorts.

        Returns (results, notice). Every failure before an order goes out leaves the
        positions as they are: reading a failure as "no shorts" would cover them all.
        """
        legs = (("sell", sells), ("buy", buys))
        shorts, notice = self._latest_shorts()
        if shorts is None and not sells and not buys:
            return [], notice

        try:
            exchange = self._hyperliquid()
            exits, entries, results = self._plan_hyperliquid(exchange, sells, buys, prices,
                                                             shorts, total_value, tolerance)
        except UnsupportedAccountMode as err:
            logger.error("Refusing to trade Hyperliquid: %s", err)
            return _unattempted_legs(legs, str(err)), f"⚠️ {err}. Nothing traded."
        except Exception as err:
            logger.exception("Hyperliquid unreachable: %s", err)
            unattempted = _unattempted_legs(legs, f"Hyperliquid unreachable: {err}")
            notice = "⚠️ Failed to reach Hyperliquid — positions left as they are. Check logs for details."
            return unattempted, notice

        placed, short_usdc = execute_legs(exchange, exits, entries, dry_run)
        results += placed
        if short_usdc >= MIN_SHORTFALL_USD:
            results.append(self._unfunded_leg(short_usdc, bool(buys), bool(shorts)))
        return results, notice

    @staticmethod
    def _latest_shorts() -> tuple[dict | None, str | None]:
        """The latest signal's shorts and a notice; None when they are not to be touched.

        They come from the stored signal rather than the targets file, which holds
        long weights only.
        """
        if not constants.SHORTS_ENABLED:
            return None, None
        try:
            return split_shorts(get_latest_allocations() or {})[1], None
        except Exception as err:
            logger.exception("Could not read the latest signal's shorts: %s", err)
            return None, "⚠️ Could not read the latest signal — shorts left as they are."

    def _plan_hyperliquid(self, exchange, sells: dict, buys: dict, prices: dict, shorts: dict | None,
                          total_value: float, tolerance: float) -> tuple[list, list, list]:
        """(exits, entries, results) for the longs and, unless None, the shorts."""
        exits, entries, results = [], [], []
        if sells or buys:
            mode, _, _ = account_state(exchange)
            if mode != UNIFIED:
                # Spot buys and perp margin draw on one USDC balance only in a
                # unified account; the bot cannot move USDC between them otherwise.
                raise UnsupportedAccountMode(
                    "Hyperliquid account is not Unified — switch it in Hyperliquid's settings")
            closing = {coin for coin, pct in self.targets.items() if not pct}
            exits, entries, results = plan_longs(exchange, sells, buys, prices, closing)
        if shorts is not None:
            book_usd = total_value * (1 - REBALANCE_RESERVE_PCT / 100)
            covers, opens, skipped = plan_shorts(exchange, shorts, book_usd, tolerance)
            exits, entries, results = exits + covers, entries + opens, results + skipped
        return exits, entries, results

    @staticmethod
    def _unfunded_leg(usd: float, buys: bool, shorts: bool) -> dict:
        """The USDC the buys and opens fell short by."""
        if buys and shorts:
            label = "Buys and shorts"
        else:
            label = "Buys" if buys else "Shorts"
        return {"symbol": STABLE, "side": "sell", "amount": usd, "usd_value": usd,
                "label": label, "unfunded": True}
