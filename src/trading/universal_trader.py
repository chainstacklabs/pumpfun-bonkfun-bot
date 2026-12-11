"""Universal trading coordinator that works with any platform.

The trader wires three parts together and owns the session around them:
`TokenIntake` finds coins, the buyer and seller in `platform_aware` trade them,
and `PositionManager` holds each one until its exit strategy closes it. Coins
are bought one after another; each position then runs as its own task, and the
next coin is taken once fewer than `max_open_positions` are open. Positions a
previous run left open are resumed first and count toward that limit.
"""

import asyncio
import contextlib
import sys

from solders.pubkey import Pubkey

from cleanup.modes import (
    handle_cleanup_after_failure,
    handle_cleanup_post_session,
)
from core import session
from core.client import SolanaClient
from core.priority_fee.manager import PriorityFeeManager
from core.pubkeys import (
    USDC_MINT,
    WSOL_MINT,
    normalize_quote_mint,
    quote_decimals,
    resolve_quote_amounts,
    resolve_quote_mint,
    resolve_quote_token_program,
)
from core.slot_clock import SlotClock
from platforms.pumpfun.block0_tax import Block0TaxRate
from core.wallet import Wallet
from interfaces.core import Platform, TokenInfo, TradeFailureReason
from monitoring.listener_factory import ListenerFactory
from platforms import get_platform_implementations
from platforms.launchlab_presets import (
    resolve_platform_configs,
    traded_platform_configs,
)
from trading import trade_log
from trading.base import TradeResult
from trading.checks import (
    CheckContext,
    CheckPipeline,
    ConfiguredCheck,
    load_checks,
)
from trading.checks.builtin import BUILTINS
from trading.intake import TokenIntake
from trading.migration import MigrationResolver
from trading.platform_aware import PlatformAwareBuyer, PlatformAwareSeller
from trading.pnl import lamports_to_sol
from trading.position_manager import PositionManager
from trading.position_store import PositionStore
from trading.settings import TraderSettings, entry_error
from utils.logger import get_logger

# Try to use uvloop on Unix or winloop on Windows for better performance
# Fall back to standard asyncio if not available
try:
    if sys.platform == "win32":
        import winloop

        asyncio.set_event_loop_policy(winloop.EventLoopPolicy())
    else:
        import uvloop

        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    # Standard asyncio is fine, just slightly slower
    pass

logger = get_logger(__name__)


def _resolve_quote_config(
    buy_amount: float,
    quote_amounts: dict[str, float] | None,
    allowed_quote_mints: list[str] | None,
) -> tuple[dict[Pubkey, float], set[Pubkey] | None]:
    """Resolve quote-asset configuration into per-mint amounts and an allowlist.

    Keys may be mint addresses or the aliases "sol"/"usdc". SOL always falls
    back to trade.buy_amount, so a config that never mentions quote assets
    keeps its existing SOL-only behaviour.

    Args:
        buy_amount: SOL amount per buy from trade.buy_amount
        quote_amounts: Optional map of quote mint -> amount in whole units
        allowed_quote_mints: Optional list of quote mints permitted to trade

    Returns:
        Tuple of (amount per quote mint, allowed quote mints or None for any)
    """
    amounts = {WSOL_MINT: buy_amount, **resolve_quote_amounts(quote_amounts)}
    allowed = (
        {resolve_quote_mint(mint) for mint in allowed_quote_mints}
        if allowed_quote_mints
        else None
    )
    return amounts, allowed


def _pubkeys(mints: set[str]) -> set[Pubkey]:
    """The mints that decode as public keys; a key that does not names no account."""
    decoded = set()
    for mint in mints:
        try:
            decoded.add(Pubkey.from_string(mint))
        except ValueError:
            continue
    return decoded


class UniversalTrader:
    """Universal trading coordinator that works with any supported platform."""

    #: `trade.block0`; class defaults keep a trader built without `__init__` on
    #: `pay`, which needs no clock.
    block0: str = "pay"
    block0_clock: SlotClock | None = None
    block0_tax: Block0TaxRate | None = None

    #: Seconds shutdown cleanup may take before the process exits regardless.
    #: Cleanup settles once, then closes a session's traded coins a few at a
    #: time, so this has to cover all of them, not one.
    _CLEANUP_SHUTDOWN_BUDGET = 120.0

    #: Set when `start` caught an error that ended trading.
    _trading_error = False

    #: Seconds between balance reads while the wallet is below
    #: `min_wallet_balance`, to notice sales bringing it back above.
    _LOW_BALANCE_RECHECK = 10.0
    #: Whether the last balance read was below `min_wallet_balance`.
    _below_min_balance = False
    _has_chain_checks = False
    _balance_read: asyncio.Task | None = None
    _balance_read_at = float("-inf")

    #: Quote mints whose accounts post-session cleanup never closes, empty or
    #: not: the configured ones are added at start. Also a class default:
    #: verifiers build a trader without `__init__`.
    _quote_mints: frozenset[Pubkey] = frozenset({WSOL_MINT, USDC_MINT})

    @property
    def stopped_on_error(self) -> bool:
        """Whether trading or token listening ended on an error, not a stop."""
        return self._trading_error or self.intake.stopped_on_error

    def _log_trading_error(self) -> None:
        """Log the error that ended trading and keep it for `stopped_on_error`."""
        logger.exception("Trading stopped due to error")
        self._trading_error = True

    def __init__(
        self, settings: TraderSettings, *, checks: list[ConfiguredCheck] | None = None
    ) -> None:
        """Initialize the universal trader.

        Args:
            checks: `settings.checks` already built, so each is built once;
                None builds them here

        Raises:
            ValueError: If `entry` is unknown, or is "migration" with
                `extreme_fast_mode` on
        """
        error = entry_error(
            settings.entry, extreme_fast_mode=settings.extreme_fast_mode
        )
        if error:
            raise ValueError(error)
        self.settings = settings
        self.entry = settings.entry
        # Core components
        self.solana_client = SolanaClient(
            settings.rpc_endpoint, max_rps=settings.max_rps
        )
        self.wallet = Wallet(settings.private_key)
        self.priority_fee_manager = PriorityFeeManager(
            client=self.solana_client,
            enable_dynamic_fee=settings.enable_dynamic_priority_fee,
            enable_fixed_fee=settings.enable_fixed_priority_fee,
            fixed_fee=settings.fixed_priority_fee,
            extra_fee=settings.extra_priority_fee,
            hard_cap=settings.hard_cap_prior_fee,
        )

        # Platform setup
        if isinstance(settings.platform, str):
            self.platform = Platform(settings.platform)
        else:
            self.platform = settings.platform

        logger.info(f"Initialized Universal Trader for platform: {self.platform.value}")

        # Validate platform support
        try:
            from platforms import platform_factory

            if not platform_factory.registry.is_platform_supported(self.platform):
                raise ValueError(f"Platform {self.platform.value} is not supported")
        except Exception:
            logger.exception("Platform validation failed")
            raise

        # Get platform-specific implementations
        self.platform_implementations = get_platform_implementations(
            self.platform, self.solana_client
        )

        # Store compute unit and quote-asset configuration
        compute_units = settings.compute_units or {}
        self.quote_amounts, allowed_quote_mints = _resolve_quote_config(
            settings.buy_amount, settings.quote_amounts, settings.allowed_quote_mints
        )
        self._quote_mints = self._quote_mints.union(
            self.quote_amounts, allowed_quote_mints or ()
        )

        # Under `pay`, a pump.fun launch's buy budgets for the block 0 tax at the
        # rate read before trading and refreshed in the background.
        self.block0_tax = (
            Block0TaxRate(self.solana_client)
            if self.platform == Platform.PUMP_FUN
            and settings.entry == "new_launch"
            and settings.block0 == "pay"
            else None
        )

        # Execution: platform-aware buyer and seller
        self.buyer, self.seller = (
            PlatformAwareBuyer(
                self.solana_client,
                self.wallet,
                self.priority_fee_manager,
                settings.buy_amount,
                settings.buy_slippage,
                settings.max_retries,
                settings.extreme_fast_token_amount,
                settings.extreme_fast_mode,
                compute_units=compute_units,
                quote_amounts=self.quote_amounts,
                curve_refresh_budget=settings.curve_refresh_budget,
                trust_create_event=settings.trust_create_event,
                block0_tax_bps=(
                    self.block0_tax.current if self.block0_tax is not None else None
                ),
            ),
            PlatformAwareSeller(
                self.solana_client,
                self.wallet,
                self.priority_fee_manager,
                settings.sell_slippage,
                settings.max_retries,
                compute_units=compute_units,
            ),
        )

        # Checks that read the chain run just before the buy; the intake runs
        # the rest as soon as a coin is detected.
        configured_checks = (
            checks if checks is not None else load_checks(settings.checks, BUILTINS)
        )
        check_context = CheckContext(client=self.solana_client)
        self.checks = CheckPipeline(configured_checks, check_context)
        self._has_chain_checks = self.checks.has(reads_chain=True)

        # Intake: the listener, filtered to our platform, and the token queue
        self.intake = TokenIntake(
            settings,
            ListenerFactory.create_listener(
                listener_type=settings.listener_type,
                wss_endpoint=settings.wss_endpoint,
                geyser_endpoint=settings.geyser_endpoint,
                geyser_api_token=settings.geyser_api_token,
                geyser_auth_type=settings.geyser_auth_type,
                platforms=[self.platform],  # Only listen for our platform
                platform_configs=resolve_platform_configs(
                    self.platform, settings.platform_configs
                ),
            ),
            self.quote_amounts,
            allowed_quote_mints,
            pool_resolver=(
                MigrationResolver(
                    self.solana_client,
                    platform_configs=traded_platform_configs(
                        self.platform, settings.platform_configs
                    ),
                )
                if self.entry == "migration"
                else None
            ),
            slot_clock=(
                SlotClock(self.solana_client) if settings.age_from == "chain" else None
            ),
            checks=configured_checks,
            check_context=check_context,
        )

        self.positions = PositionManager(
            settings,
            seller=self.seller,
            solana_client=self.solana_client,
            wallet=self.wallet,
            priority_fee_manager=self.priority_fee_manager,
            platform_implementations=self.platform_implementations,
            store=(
                PositionStore(settings.positions_file)
                if settings.positions_file
                else None
            ),
        )
        # A buy sent is on disk before it confirms, so a shutdown or crash
        # while it is in flight does not lose the coin.
        self.buyer.on_sent = self.positions.hold_pending

        self.extreme_fast_mode = settings.extreme_fast_mode
        self.block0 = settings.block0
        # Started on the first buy that waits; reads the slot in the background.
        self.block0_clock = (
            SlotClock(self.solana_client) if settings.block0 == "skip" else None
        )
        self.wait_time_after_creation = settings.wait_time_after_creation
        self.wait_time_before_new_token = settings.wait_time_before_new_token
        self.yolo_mode = settings.yolo_mode
        self.min_wallet_balance = settings.min_wallet_balance

        # State tracking
        self.traded_mints: set[Pubkey] = set()
        self.traded_token_programs: dict[
            str, Pubkey
        ] = {}  # Maps mint (as string) to token_program_id

    async def _resolve_quote_token_programs(self) -> None:
        """Warm the quote-mint token-program and decimals caches at startup.

        `extreme_fast_mode` submits a buy with zero RPC calls between detection
        and submission, so a quote mint's token program -- and its decimals,
        which size `max_sol_cost`/`min_sol_output` -- must already be known. The
        set of quote mints is fixed at startup, so both facts are cached here
        from the one mint-account fetch `resolve_quote_token_program` makes; the
        hot path only reads those caches.

        Raises:
            ValueError: If a configured quote mint's owner is neither SPL Token
                nor Token-2022, or its decimals cannot be read. Left uncaught
                deliberately: trading a quote mint the bot cannot size is worse
                than refusing to start.
        """
        for quote_mint in self.quote_amounts:
            token_program = await resolve_quote_token_program(
                quote_mint, self.solana_client.get_account_info
            )
            logger.info(
                f"Resolved quote mint {quote_mint} -> token program "
                f"{token_program}, decimals {quote_decimals(quote_mint)}"
            )

    async def start(self) -> None:
        """Start the trading bot and listen for new tokens."""
        intake, positions = self.intake, self.positions
        logger.info(f"Starting Universal Trader for {self.platform.value}")
        logger.info(f"Entry: {self.entry}")
        logger.info(
            f"Match filter: {intake.match_string if intake.match_string else 'None'}"
        )
        logger.info(
            f"Creator filter: {intake.bro_address if intake.bro_address else 'None'}"
        )
        logger.info(f"Marry mode: {positions.marry_mode}")
        logger.info(f"YOLO mode: {self.yolo_mode}")
        logger.info(f"Exit strategy: {positions.exit_strategy}")
        logger.info(f"Max open positions: {positions.max_open_positions}")

        if positions.exit_strategy == "tp_sl":
            logger.info(
                f"Take profit: {positions.take_profit_percentage * 100 if positions.take_profit_percentage else 'None'}%"
            )
            logger.info(
                f"Stop loss: {positions.stop_loss_percentage * 100 if positions.stop_loss_percentage else 'None'}%"
            )
            logger.info(
                f"Max hold time: {positions.max_hold_time if positions.max_hold_time else 'None'} seconds"
            )
            logger.info(f"Max exit sell attempts: {positions.max_exit_sell_attempts}")

        since = "since created on chain" if intake.slot_clock else "since detection"
        logger.info(f"Max token age: {intake.max_token_age}s {since}")

        await self._warm_up()

        try:
            for token_info in await positions.resume():
                self._track_traded(token_info)
            # Every coin left in the file may still be held, monitored or not:
            # the intake must not buy it again, e.g. when it migrates under
            # `entry: migration`, or the new buy would replace its record.
            intake.processed_tokens.update(positions.stored_mints())
            # Resumed positions hold slots like any other.
            await positions.wait_for_free_slot()

            # Choose operating mode based on yolo_mode
            if not self.yolo_mode:
                # Single token mode: process one token and exit
                logger.info(
                    "Running in single token mode - will process one token and exit"
                )
                token_info = await self._take_one_token()
                if token_info:
                    await positions.wait_all()
                    logger.info("Finished processing single token. Exiting...")
                else:
                    # Resumed positions still run to their exit.
                    await positions.wait_all()
                    logger.info(
                        f"No suitable token found within timeout period ({intake.token_wait_timeout}s). Exiting..."
                    )
            else:
                # Continuous mode: process tokens until interrupted
                logger.info(
                    "Running in continuous mode - will process tokens until interrupted"
                )
                if self.entry == "migration":
                    await intake.run_migrations(self._handle_token)
                else:
                    await intake.run(self._handle_token)
                # The listener stopped: positions still open run to their exit
                # before cleanup.
                await positions.wait_all()

        except Exception:  # noqa: BLE001 - logged by _log_trading_error
            self._log_trading_error()

        finally:
            if self._balance_read is not None:
                self._balance_read.cancel()
            # Cancelled, not awaited: an await here would let a second Ctrl+C
            # skip the position shutdown and cleanup below.
            if self.block0_clock is not None:
                self.block0_clock.cancel()
            if self.block0_tax is not None:
                self.block0_tax.cancel()
            # Shutdown or an error: stop what is still open and wait for each
            # position task to end, so cleanup never races a sell.
            await positions.stop()
            await self._cleanup_without_interruption()
            await self._read_given_up_rent()
            self._report_session()
            logger.info("Universal Trader has shut down")

    #: Seconds `trade.block0: skip` waits for the creation slot to pass before
    #: buying anyway.
    BLOCK0_WAIT_BUDGET = 2.0

    async def _wait_past_creation_slot(self, token_info: TokenInfo) -> None:
        """Under `trade.block0: skip`, hold the buy until the creation slot is over.

        Best effort: the slot is the bot's estimate, so a buy can still land in
        the creation slot and pay the tax. The create counts as seen now, so a
        listener that reports it late makes the wait longer, never shorter. A
        coin with no known creation slot waits one slot. Reads nothing over RPC
        on this path; the clock reads the node in the background.
        """
        clock = self.block0_clock
        if clock is None:
            return
        clock.start()
        clock.observe(token_info.creation_slot)
        if await clock.wait_past(token_info.creation_slot, self.BLOCK0_WAIT_BUDGET):
            return
        if token_info.creation_slot is not None:
            logger.warning(
                f"Could not see slot {token_info.creation_slot} end within "
                f"{self.BLOCK0_WAIT_BUDGET:g}s; buying {token_info.symbol} anyway, "
                f"which may pay the block 0 tax"
            )

    async def _warm_up(self) -> None:
        """Check the node, resolve the quote mints, read the wallet's balance and,
        under `trade.block0: pay` on pump.fun, the block 0 tax rate."""
        try:
            health_resp = await self.solana_client.get_health()
            logger.info(f"RPC warm-up successful (getHealth passed: {health_resp})")
        except Exception as e:  # noqa: BLE001 - the health check is best-effort
            logger.warning(f"RPC warm-up failed: {e!s}")

        # Outside the try/except above: an RPC health check is best-effort, but a
        # quote mint that cannot be resolved to a token program derives a
        # non-existent ATA and reverts every trade -- fail startup instead.
        await self._resolve_quote_token_programs()
        await self._read_balance()
        if self.block0_tax is not None:
            await self.block0_tax.read()
            self.block0_tax.start()

    def _check_balance(self, *, recheck: bool = False) -> None:
        """Read the wallet's balance in the background, off the buy path.

        Args:
            recheck: The wallet was below the floor: read again only once
                `_LOW_BALANCE_RECHECK` seconds have passed since the last read
        """
        if self.min_wallet_balance is None:
            return
        if self._balance_read is not None and not self._balance_read.done():
            return
        loop = asyncio.get_running_loop()
        if recheck and loop.time() - self._balance_read_at < self._LOW_BALANCE_RECHECK:
            return
        self._balance_read = asyncio.create_task(self._read_balance())

    async def _read_balance(self) -> None:
        """Compare the wallet's SOL with `min_wallet_balance`; never raises.

        Logs once when the wallet falls below it, and once when it is back
        above. A failed read keeps the last answer.
        """
        if self.min_wallet_balance is None:
            return
        self._balance_read_at = asyncio.get_running_loop().time()
        try:
            balance = await self.solana_client.get_sol_balance(self.wallet.pubkey)
        except Exception as e:  # noqa: BLE001 - a missed read keeps the last answer
            logger.warning(f"Could not read the wallet's balance: {e!s}")
            return
        sol = lamports_to_sol(balance)
        below = sol < self.min_wallet_balance
        if below and not self._below_min_balance:
            logger.warning(
                f"Wallet holds {sol:.6f} SOL, below trade.min_wallet_balance "
                f"{self.min_wallet_balance} SOL: no new buys; open positions still "
                f"run to their exit"
            )
        elif self._below_min_balance and not below:
            logger.info(
                f"Wallet holds {sol:.6f} SOL, back above trade.min_wallet_balance: "
                f"buying again"
            )
        self._below_min_balance = below

    async def _read_given_up_rent(self) -> None:
        """The rent the coins given up on still lock, for the summary; bounded."""
        if not self.positions.given_up_mints:
            return
        try:
            await asyncio.wait_for(self.positions.read_given_up_rent(), timeout=10)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001
            # Already the terminal path, like cleanup: a cancellation arriving
            # here must not cost the summary that follows.
            logger.warning("Could not read the rent of the coins given up on")
        finally:
            # Cleanup closed the client; the read opened it again.
            try:
                await self.solana_client.close()
            except (Exception, asyncio.CancelledError):
                logger.debug("Closing the RPC client failed", exc_info=True)

    def _report_session(self) -> None:
        """Print the session summary and append it to `trades/sessions.log`."""
        store = self.positions.store
        try:
            session.report(
                held=len(store.held_mints()) if store else 0,
                pending=len(store.pending_mints()) if store else 0,
            )
        except Exception:  # a summary must never fail a shutdown
            logger.exception("Could not report the session summary")

    async def _cleanup_without_interruption(self) -> None:
        """Run cleanup to completion even though shutdown arrives as a cancellation.

        Shutdown reaches this coroutine as a cancellation, and `_cleanup_resources`
        awaits a settle wait, then RPC reads per account. Awaiting it directly
        meant the first of those re-raised `CancelledError` and every account
        after it kept its rent, silently: the run ends without even
        logging that it shut down. Running it as its own task and absorbing the
        cancellation lets it finish.

        Bounded by `_CLEANUP_SHUTDOWN_BUDGET` so a stuck RPC cannot hold the
        process open. Rent left behind when the budget expires is not lost — it
        is reclaimed by `tools/cleanup_accounts.py <MINT>` — so the warning names
        that rather than retrying here.
        """
        task = asyncio.create_task(self._cleanup_resources())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._CLEANUP_SHUTDOWN_BUDGET

        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                task.cancel()
                logger.warning(
                    f"Cleanup did not finish within {self._CLEANUP_SHUTDOWN_BUDGET}s. "
                    f"Accounts still open keep their rent; reclaim it with "
                    f"tools/cleanup_accounts.py <MINT>."
                )
                break
            try:
                # asyncio.wait neither cancels the task on timeout nor re-raises
                # what it failed with, so the loop owns both outcomes.
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                # The cancellation that started this shutdown, arriving while
                # cleanup runs. Absorbing it is the point: this is already the
                # terminal path, and re-raising would strand the rent that the
                # remaining accounts hold.
                continue

        if task.done() and not task.cancelled() and task.exception() is not None:
            logger.error("Cleanup failed", exc_info=task.exception())

    async def _cleanup_resources(self) -> None:
        """Perform cleanup operations before shutting down.

        A coin whose position is still in the positions file is left alone:
        it is kept for the next start to resume, and `force_close_with_burn`
        would burn it. Its account is cleaned up after the session that sells it.
        Under `manual` or `marry_mode` every coin bought is kept, so nothing is
        burned: only accounts already empty are closed. `post_session` then
        closes every other empty token account in the wallet, never a quote
        mint's, and burns nothing in them.
        """
        settings = self.settings
        try:
            await self.positions.burn_given_up()
        except Exception:
            logger.exception("Could not burn the coins given up on")
        # Kept for the next start, or holding coins bought by hand that a
        # given-up burn left: neither is burned here.
        kept = self.positions.stored_mints() | {
            str(mint) for mint in self.positions.spared_mints
        }
        mints_list = [mint for mint in self.traded_mints if str(mint) not in kept]
        post_session = settings.cleanup_mode == "post_session"
        if len(mints_list) < len(self.traded_mints) and post_session:
            logger.info(
                f"Leaving {len(self.traded_mints) - len(mints_list)} token "
                f"account(s) open: their positions are kept for the next start"
            )
        if mints_list or post_session:
            try:
                if mints_list:
                    logger.info(f"Cleaning up {len(mints_list)} traded token(s)...")
                # Build parallel lists of mints and token_program_ids
                token_program_ids = [
                    self.traded_token_programs.get(str(mint)) for mint in mints_list
                ]
                force_burn = settings.cleanup_force_close_with_burn
                if force_burn and not self.positions.monitors:
                    force_burn = False
                    if post_session:
                        logger.info(
                            "Not burning held coins: the exit strategy keeps "
                            "what it buys; only empty accounts are closed"
                        )
                await handle_cleanup_post_session(
                    self.solana_client,
                    self.wallet,
                    mints_list,
                    token_program_ids,
                    self.priority_fee_manager,
                    settings.cleanup_mode,
                    settings.cleanup_with_priority_fee,
                    force_burn,
                    self._quote_mints | _pubkeys(kept),
                    after_slot=self.positions.last_sale_slot,
                )
            except Exception:
                logger.exception("Error during cleanup")

        self.intake.forget_unprocessed()

        await self.solana_client.close()

    async def _take_one_token(self) -> TokenInfo | None:
        """Handle the first coin every check accepts, within `token_wait_timeout`.

        A coin a chain-reading check refuses is passed over, and the wait goes
        on for what is left of the timeout. With chain-reading checks, the next
        wait starts as soon as a coin is found, so a coin launched while one is
        checked is not missed; one found then is taken up only while still
        within `max_token_age`.

        Returns:
            The coin handled, or None when none was accepted in time
        """
        intake = self.intake
        loop = asyncio.get_running_loop()
        deadline = loop.time() + intake.token_wait_timeout

        def wait() -> asyncio.Task:
            remaining = max(0.0, deadline - loop.time())
            return asyncio.create_task(
                intake.wait_for_migrated_token(timeout=remaining)
                if self.entry == "migration"
                else intake.wait_for_token(timeout=remaining)
            )

        waiting = wait()
        try:
            while True:
                token_info = await waiting
                waiting = None
                if token_info is None:
                    return None
                if self._has_chain_checks:
                    waiting = wait()
                    stale = intake.stale_reason(token_info)
                    if stale:
                        logger.info(f"Skipping {token_info.symbol} - {stale}")
                        continue
                if await self._handle_token(token_info):
                    return token_info
                logger.info("Still waiting for a coin every check accepts")
                if waiting is None:
                    waiting = wait()
        finally:
            if waiting is not None and not waiting.done():
                waiting.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiting

    async def _handle_token(self, token_info: TokenInfo) -> bool:
        """Handle a new token creation event.

        Returns:
            False when a chain-reading check refused the coin, so another may
            be taken instead; True otherwise
        """
        try:
            # Validate that token is for our platform
            if token_info.platform != self.platform:
                logger.warning(
                    f"Token platform mismatch: expected {self.platform.value}, got {token_info.platform.value}"
                )
                return

            skip_reason = await self.intake.skip_reason(token_info)
            if skip_reason:
                logger.info(f"Skipping {token_info.symbol} - {skip_reason}")
                return
            if self._below_min_balance:
                logger.debug(
                    f"Not buying {token_info.symbol}: the wallet is below "
                    f"trade.min_wallet_balance"
                )
                self._check_balance(recheck=True)
                return
            token_quote_mint = normalize_quote_mint(token_info.quote_mint)

            # Wait for pool/curve to stabilize (unless in extreme fast mode)
            if not self.extreme_fast_mode:
                trade_log.save_token_info(token_info)
                logger.info(
                    f"Waiting for {self.wait_time_after_creation} seconds for the pool/curve to stabilize..."
                )
                await asyncio.sleep(self.wait_time_after_creation)

            if self._has_chain_checks:
                skip_reason = await self.checks.reason(token_info, reads_chain=True)
                if skip_reason:
                    logger.info(f"Skipping {token_info.symbol} - {skip_reason}")
                    return False

            # The buyer names the venue once it has read whether the curve
            # has graduated.
            logger.info(
                f"Buying {self.quote_amounts[token_quote_mint]:.6f} of quote "
                f"{token_quote_mint} worth of {token_info.symbol} "
                f"({token_info.mint})..."
            )
            # Only a pump.fun launch can land in its own creation slot.
            if (
                self.block0 == "skip"
                and self.intake.entry == "new_launch"
                and token_info.platform == Platform.PUMP_FUN
            ):
                await self._wait_past_creation_slot(token_info)
            buy_result: TradeResult = await self.buyer.execute(token_info)
            self._check_balance()

            if buy_result.success:
                await self._handle_successful_buy(token_info, buy_result)
            else:
                await self._handle_failed_buy(token_info, buy_result)

            # The next coin is taken once a position slot is free: with the
            # default of one, once this position has exited.
            await self.positions.wait_for_free_slot()

            # Only wait for next token in yolo mode
            if self.yolo_mode:
                logger.info(
                    f"YOLO mode enabled. Waiting {self.wait_time_before_new_token} seconds before looking for next token..."
                )
                await asyncio.sleep(self.wait_time_before_new_token)

        except Exception:
            logger.exception(f"Error handling token {token_info.symbol}")
        return True

    async def _handle_successful_buy(
        self, token_info: TokenInfo, buy_result: TradeResult
    ) -> None:
        """Handle successful token purchase."""
        logger.info(
            f"Successfully bought {token_info.symbol} on "
            f"{token_info.platform.value} (venue: {buy_result.venue})"
        )
        trade_log.log_trade(
            "buy",
            token_info,
            buy_result.price,
            buy_result.amount,
            buy_result.tx_signature,
            deltas=buy_result.deltas,
            venue=buy_result.venue,
        )
        self._track_traded(token_info)
        self.positions.open(token_info, buy_result)

    def _track_traded(self, token_info: TokenInfo) -> None:
        """Remember a coin held this session, for post-session cleanup."""
        self.traded_mints.add(token_info.mint)
        if token_info.token_program_id:
            self.traded_token_programs[str(token_info.mint)] = (
                token_info.token_program_id
            )

    async def _handle_failed_buy(
        self, token_info: TokenInfo, buy_result: TradeResult
    ) -> None:
        """Handle failed token purchase."""
        logger.error(f"Failed to buy {token_info.symbol}: {buy_result.error_message}")
        if self.positions.resolve_failed_buy(token_info, buy_result):
            # Resolved in its own task; if it lands, cleanup closes its account.
            self._track_traded(token_info)
            return
        if buy_result.failure_reason is TradeFailureReason.UNCONFIRMED:
            # It may have delivered the coin, also where nothing is monitored
            # (manual, marry mode): cleaning up as a failed buy could burn it.
            return
        settings = self.settings
        # Close ATA if enabled
        await handle_cleanup_after_failure(
            self.solana_client,
            self.wallet,
            token_info.mint,
            token_info.token_program_id,
            self.priority_fee_manager,
            settings.cleanup_mode,
            settings.cleanup_with_priority_fee,
            settings.cleanup_force_close_with_burn,
        )


# Backward compatibility alias
PumpTrader = UniversalTrader  # Legacy name for backward compatibility
