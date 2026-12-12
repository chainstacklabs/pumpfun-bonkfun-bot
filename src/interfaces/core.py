"""Abstract base classes each trading platform implements."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from solders.instruction import Instruction
from solders.pubkey import Pubkey


class Platform(Enum):
    """Supported trading platforms."""

    PUMP_FUN = "pump_fun"
    # Every launchpad on Raydium LaunchLab; letsbonk.fun and StonkFun are the
    # same program narrowed to their own platform configs.
    LAUNCHLAB = "launchlab"
    LETS_BONK = "lets_bonk"
    STONK_FUN = "stonk_fun"


class ConfirmationStatus(Enum):
    """Outcome of asking the RPC what happened to a submitted transaction.

    "Did not succeed" is two answers, and conflating them fires a
    non-idempotent retry at a trade that already went through:

    - `REVERTED` is a fact: the transaction landed and the program errored.
    - `UNCONFIRMED` is an absence of information — the lookup ran out of budget,
      which says nothing about whether the transaction landed.

    Retrying is right for the first and wrong for the second.
    """

    SUCCESS = "success"
    REVERTED = "reverted"
    UNCONFIRMED = "unconfirmed"


class TradeFailureReason(Enum):
    """Why a trade did not complete, as far as the trader can tell.

    Mirrors :class:`ConfirmationStatus` and adds the case that never reached an
    RPC at all, so a caller can tell "the chain rejected it" from "we never found
    out" from "it never left the building".
    """

    REVERTED = "reverted"
    UNCONFIRMED = "unconfirmed"
    SUBMIT_FAILED = "submit_failed"


@dataclass
class TokenInfo:
    """Enhanced token information with platform support."""

    # Core token data
    name: str
    symbol: str
    uri: str
    mint: Pubkey

    # Platform-specific fields
    platform: Platform
    bonding_curve: Pubkey | None = None  # pump.fun specific
    associated_bonding_curve: Pubkey | None = None  # pump.fun specific
    pool_state: Pubkey | None = None  # LaunchLab specific
    base_vault: Pubkey | None = None  # LaunchLab specific
    quote_vault: Pubkey | None = None  # LaunchLab specific
    global_config: Pubkey | None = None  # LaunchLab specific
    # LaunchLab: the launchpad the coin was launched on.
    platform_config: Pubkey | None = None

    # Common fields
    user: Pubkey | None = None
    creator: Pubkey | None = None
    creator_vault: Pubkey | None = None
    token_program_id: Pubkey | None = None  # Token or Token2022 program
    is_mayhem_mode: bool = False  # pump.fun mayhem mode flag

    # pump.fun cashback coin flag. create_v2 rejects new cashback coins with
    # 6082 CashbackDeprecated, but existing ones keep trading and accruing, so
    # every cashback code path reading this flag stays live.
    is_cashback_coin: bool = False

    # Holder-reward coins: the creator fee is set aside for holders instead of a
    # creator wallet, and BondingCurve.creator holds a pump.fun address. Trading
    # is identical — creator_vault derivation and the buy_v2/sell_v2 account
    # lists are unchanged — so this is informational and available for filtering.
    # creator_fee_bps is non-zero only on custom-pair coins; SOL- and USDC-paired
    # coins use the standard fee schedule (bps 0).
    is_holder_reward: bool = False
    creator_fee_bps: int = 0

    # Quote asset (pump.fun v2 instructions). SOL-paired coins carry
    # Pubkey::default() on-chain; normalize_quote_mint() maps that to wrapped
    # SOL, which is what buy_v2/sell_v2 expect to be passed.
    quote_mint: Pubkey | None = None
    quote_token_program_id: Pubkey | None = None
    virtual_quote_reserves: int | None = None

    # Token-2022 transfer fee on the coin itself, in basis points. Withheld on
    # every transfer, so a buy delivers this much less and a sell sends this
    # much less into the pool. Zero on pump.fun; set on LaunchLab reward coins.
    transfer_fee_bps: int = 0

    # True when creator, mayhem/cashback flags and quote_mint were read from the
    # on-chain CreateEvent, letting extreme_fast_mode skip the pre-buy curve
    # refresh — zero RPC calls between detection and submission. Listeners that
    # guess any of these, or read them from user-supplied instruction args, must
    # leave it False.
    state_from_event: bool = False

    # Metadata
    creation_timestamp: float | None = None
    # The slot the create landed in, as the listener saw it; None when unknown.
    creation_slot: int | None = None
    additional_data: dict[str, Any] | None = None


@dataclass(frozen=True)
class PoolReady:
    """A coin's bonding curve migrated, and the coin now trades in an AMM pool."""

    platform: Platform
    mint: Pubkey
    pool: Pubkey
    # The pool's quote mint; wrapped SOL for a SOL-paired coin.
    quote_mint: Pubkey
    signature: str
    # True when read off the shreds stream before execution: the migration may
    # still fail or be a no-op, the pool may not exist yet, and the same mint
    # may come again from another attempt. Read the pool before trading it.
    pre_execution: bool = False
    detection_timestamp: float | None = None


class AddressProvider(ABC):
    """Abstract interface for platform-specific address management."""

    @property
    @abstractmethod
    def platform(self) -> Platform:
        """Get the platform this provider serves."""
        pass

    @property
    @abstractmethod
    def program_id(self) -> Pubkey:
        """Get the main program ID for this platform."""
        pass

    @abstractmethod
    def get_system_addresses(self) -> dict[str, Pubkey]:
        """Get all system addresses required for this platform.

        Returns:
            Dictionary mapping address names to Pubkey objects
        """
        pass

    @abstractmethod
    def derive_pool_address(
        self, base_mint: Pubkey, quote_mint: Pubkey | None = None
    ) -> Pubkey:
        """Derive the pool/curve address for trading pair.

        Args:
            base_mint: Base token mint address
            quote_mint: Quote token mint address (if applicable)

        Returns:
            Pool/curve address for the trading pair
        """
        pass

    @abstractmethod
    def derive_user_token_account(self, user: Pubkey, mint: Pubkey) -> Pubkey:
        """Derive user's token account address.

        Args:
            user: User's wallet address
            mint: Token mint address
        """
        pass

    @abstractmethod
    def get_additional_accounts(self, token_info: TokenInfo) -> dict[str, Pubkey]:
        """Get platform-specific additional accounts needed for trading.

        Returns:
            Dictionary of additional account addresses
        """
        pass


class InstructionBuilder(ABC):
    """Abstract interface for building platform-specific trading instructions."""

    @property
    @abstractmethod
    def platform(self) -> Platform:
        """Get the platform this builder serves."""
        pass

    @property
    def spends_exact_amount_in(self) -> bool:
        """Whether a buy spends all of `amount_in` rather than capping at it.

        False means `amount_in` is a ceiling and the trader pads it for
        slippage. True means the program spends exactly what it is given, so a
        padded value would overspend by the padding.
        """
        return False

    @abstractmethod
    async def build_buy_instruction(
        self,
        token_info: TokenInfo,
        user: Pubkey,
        amount_in: int,
        minimum_amount_out: int,
        address_provider: AddressProvider,
    ) -> list[Instruction]:
        """Build buy instruction(s) for the platform.

        Args:
            user: User's wallet address
            amount_in: Raw quote units: all of it is spent when
                `spends_exact_amount_in`, otherwise it is the most to spend
            minimum_amount_out: Raw base tokens: the floor that must arrive
                when `spends_exact_amount_in`, otherwise the exact count to buy
            address_provider: Platform address provider

        Returns:
            List of instructions needed for the buy operation
        """
        pass

    @abstractmethod
    async def build_sell_instruction(
        self,
        token_info: TokenInfo,
        user: Pubkey,
        amount_in: int,
        minimum_amount_out: int,
        address_provider: AddressProvider,
    ) -> list[Instruction]:
        """Build sell instruction(s) for the platform.

        Args:
            user: User's wallet address
            amount_in: Amount of base tokens to sell
            minimum_amount_out: Minimum quote tokens expected
            address_provider: Platform address provider

        Returns:
            List of instructions needed for the sell operation
        """
        pass

    @abstractmethod
    def get_required_accounts_for_buy(
        self, token_info: TokenInfo, user: Pubkey, address_provider: AddressProvider
    ) -> list[Pubkey]:
        """Get list of accounts required for buy operation (for priority fee calculation).

        Args:
            user: User's wallet address
            address_provider: Platform address provider

        Returns:
            List of account addresses that will be accessed
        """
        pass

    @abstractmethod
    def get_required_accounts_for_sell(
        self, token_info: TokenInfo, user: Pubkey, address_provider: AddressProvider
    ) -> list[Pubkey]:
        """Get list of accounts required for sell operation (for priority fee calculation).

        Args:
            user: User's wallet address
            address_provider: Platform address provider

        Returns:
            List of account addresses that will be accessed
        """
        pass

    @abstractmethod
    def get_buy_compute_unit_limit(self, config_override: int | None = None) -> int:
        """Get the recommended compute unit limit for buy operations.

        Args:
            config_override: Optional override from configuration

        Returns:
            Compute unit limit appropriate for buy operations
        """
        pass

    @abstractmethod
    def get_sell_compute_unit_limit(self, config_override: int | None = None) -> int:
        """Get the recommended compute unit limit for sell operations.

        Args:
            config_override: Optional override from configuration

        Returns:
            Compute unit limit appropriate for sell operations
        """
        pass


class CurveGraduatedError(Exception):
    """The bonding curve has graduated and takes no more trades.

    Raised by `CurveManager.calculate_price`; the coin's price is now that of
    the AMM pool it migrated to.
    """


class Market(ABC):
    """A venue a coin trades in: its bonding curve, or the AMM pool it migrated to.

    The trader prices, buys and sells through this one interface whatever the
    venue. A venue that does not take buys leaves the three buy methods at
    their default, which raises `NotImplementedError`.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """The venue as logs and `trades.log` name it.

        "bonding curve" for a curve, "PumpSwap" or "Raydium CPMM" for a pool.
        """

    @property
    def program_id(self) -> Pubkey | None:
        """The program a trade here is sent to, whose IDL names its reverts.

        None when unknown; a revert's error code is then left unnamed.
        """
        return None

    @property
    def spends_exact_amount_in(self) -> bool:
        """Whether a buy spends all of `amount_in` rather than capping at it.

        False means `amount_in` is a ceiling and the trader pads it for
        slippage. True means the venue spends exactly what it is given, so a
        padded value would overspend by the padding.
        """
        return False

    @abstractmethod
    async def get_market_state(self, token_info: TokenInfo) -> dict[str, Any]:
        """Read the venue's current state.

        Returns:
            `price_per_token`, in whole quote units per whole token. A curve
            sets it to None when the quote mint's decimals are not cached or
            the curve has graduated, so a venue whose state can hold None
            overrides `get_price`. An AMM pool also returns `fee_fraction`,
            the share of a trade taken as fees, `pool`, its address, and
            `token_program`, the program that owns its coin vault.

        Raises:
            ValueError: If the venue does not exist yet — an AMM pool lands a
                moment after graduation — or cannot be read
        """

    async def get_price(self, token_info: TokenInfo) -> float:
        """Current price in whole quote units per whole token.

        Raises:
            ValueError: As `get_market_state`
        """
        return (await self.get_market_state(token_info))["price_per_token"]

    def quote_destination(self, token_info: TokenInfo) -> Pubkey | None:  # noqa: ARG002
        """The account a buy's quote lands in, to read the spend back from the transaction.

        None when the venue cannot name it; the buyer then falls back to the
        coin's curve, and an exact-in buy to the amount it submitted.
        """
        return None

    async def build_buy_instruction(
        self,
        token_info: TokenInfo,
        user: Pubkey,
        amount_in: int,
        minimum_amount_out: int,
    ) -> list[Instruction]:
        """Build a buy.

        Args:
            amount_in: Raw quote units: all of it is spent when
                `spends_exact_amount_in`, otherwise it is the most to spend
            minimum_amount_out: Raw base tokens: the floor that must arrive
                when `spends_exact_amount_in`, otherwise the exact count to buy
        """
        raise NotImplementedError(f"{type(self).__name__} does not take buys")

    @abstractmethod
    async def build_sell_instruction(
        self,
        token_info: TokenInfo,
        user: Pubkey,
        amount_in: int,
        minimum_amount_out: int,
    ) -> list[Instruction]:
        """Build a sell of exactly `amount_in` raw base tokens.

        Args:
            minimum_amount_out: Raw quote units that must be paid out
        """

    def get_required_accounts_for_buy(
        self, token_info: TokenInfo, user: Pubkey
    ) -> list[Pubkey]:
        """Accounts a buy locks, for priority-fee estimation."""
        raise NotImplementedError(f"{type(self).__name__} does not take buys")

    @abstractmethod
    def get_required_accounts_for_sell(
        self, token_info: TokenInfo, user: Pubkey
    ) -> list[Pubkey]:
        """Accounts a sell locks, for priority-fee estimation."""

    def get_buy_compute_unit_limit(self, config_override: int | None = None) -> int:
        """Compute units for a buy; `config_override` wins when set."""
        raise NotImplementedError(f"{type(self).__name__} does not take buys")

    @abstractmethod
    def get_sell_compute_unit_limit(self, config_override: int | None = None) -> int:
        """Compute units for a sell; `config_override` wins when set."""


class CurveManager(ABC):
    """Abstract interface for platform-specific price calculations and pool state management."""

    @property
    @abstractmethod
    def platform(self) -> Platform:
        """Get the platform this manager serves."""
        pass

    @abstractmethod
    async def get_pool_state(self, pool_address: Pubkey) -> dict[str, Any]:
        """Get the current state of a trading pool/curve.

        Args:
            pool_address: Address of the pool/curve

        Returns:
            Dictionary containing pool state data
        """
        pass

    @abstractmethod
    async def calculate_price(self, pool_address: Pubkey) -> float:
        """Calculate current token price from pool state.

        Args:
            pool_address: Address of the pool/curve

        Returns:
            Current token price in quote token units
        """
        pass

    @abstractmethod
    async def calculate_buy_amount_out(
        self, pool_address: Pubkey, amount_in: int
    ) -> int:
        """Calculate expected tokens received for a buy operation.

        Args:
            pool_address: Address of the pool/curve
            amount_in: Amount of quote tokens to spend

        Returns:
            Expected amount of base tokens to receive
        """
        pass

    @abstractmethod
    async def calculate_sell_amount_out(
        self, pool_address: Pubkey, amount_in: int
    ) -> int:
        """Calculate expected quote tokens received for a sell operation.

        Args:
            pool_address: Address of the pool/curve
            amount_in: Amount of base tokens to sell

        Returns:
            Expected amount of quote tokens to receive
        """
        pass

    @abstractmethod
    async def get_reserves(self, pool_address: Pubkey) -> tuple[int, int]:
        """Get current pool reserves.

        Args:
            pool_address: Address of the pool/curve

        Returns:
            Tuple of (base_reserves, quote_reserves)
        """
        pass


class EventParser(ABC):
    """Abstract interface for parsing platform-specific token creation events."""

    def block0_fee_raw(self, logs: list[str], mint: Pubkey) -> int:  # noqa: ARG002
        """The block 0 tax a landed trade of `mint` paid, in raw quote units.

        0 on a platform that charges none. `logs` are the transaction's.
        """
        return 0

    def apply_creator_changes(
        self,
        token_info: TokenInfo,  # noqa: ARG002
        instructions: Sequence[tuple[bytes, bytes, bytes]],  # noqa: ARG002
        account_keys: Sequence[bytes],  # noqa: ARG002
    ) -> None:
        """Point `token_info` at the creator its creating transaction leaves.

        For a listener that sees the transaction before it runs, so has its
        top-level instructions and no logs. Each instruction is (program id,
        data, account indexes into `account_keys`). Does nothing on a platform
        where no other instruction moves the creator.
        """

    @property
    @abstractmethod
    def platform(self) -> Platform:
        """Get the platform this parser serves."""
        pass

    @abstractmethod
    def parse_token_creation_from_logs(
        self, logs: list[str], signature: str
    ) -> TokenInfo | None:
        """Parse token creation from transaction logs.

        Args:
            logs: List of log strings from transaction
            signature: Transaction signature

        Returns:
            TokenInfo if token creation found, None otherwise
        """
        pass

    @abstractmethod
    def parse_token_creation_from_instruction(
        self, instruction_data: bytes, accounts: list[int], account_keys: list[bytes]
    ) -> TokenInfo | None:
        """Parse token creation from instruction data.

        Args:
            instruction_data: Raw instruction data
            accounts: List of account indices
            account_keys: List of account public keys

        Returns:
            TokenInfo if token creation found, None otherwise
        """
        pass

    @abstractmethod
    def parse_token_creation_from_geyser(
        self, transaction_info: Any
    ) -> TokenInfo | None:
        """Parse token creation from Geyser transaction data.

        Args:
            transaction_info: Geyser transaction information

        Returns:
            TokenInfo if token creation found, None otherwise
        """
        pass

    @abstractmethod
    def parse_token_creation_from_block(
        self, block_data: dict[str, Any]
    ) -> TokenInfo | None:
        """Parse token creation from block data.

        Args:
            block_data: Block data containing transactions

        Returns:
            TokenInfo if token creation found, None otherwise
        """
        pass

    @abstractmethod
    def get_program_id(self) -> Pubkey:
        """Get the program ID this parser monitors.

        Returns:
            Program ID for event filtering
        """
        pass

    def get_stream_filter_accounts(self) -> list[Pubkey]:
        """Get the accounts the executed-stream listeners subscribe on.

        Geyser and blockSubscribe deliver every transaction mentioning one of
        these. Defaults to the program id. A platform that shares its program
        with others narrows this to accounts only its own transactions touch.

        Returns:
            Accounts to subscribe on
        """
        return [self.get_program_id()]

    def get_creation_filter_accounts(self) -> list[Pubkey]:
        """Get accounts to subscribe on when only creations are wanted.

        A subscription filtered on the program id sees every transaction the
        program handles, which is overwhelmingly trades. Where a platform has
        an account that only its creation instructions touch, naming it here
        moves that filtering server-side. The pre-execution shreds listener
        needs this: the unfiltered firehose makes a Python consumer lag, and a
        lagging deshred stream is terminated by the server rather than slowed.

        Defaults to the program id, which is correct but unselective.

        Returns:
            Accounts a creation transaction is guaranteed to mention
        """
        return [self.get_program_id()]

    @abstractmethod
    def get_instruction_discriminators(self) -> list[bytes]:
        """Get instruction discriminators for token creation.

        Returns:
            List of discriminator bytes to match
        """
        pass

    # Migration detection. A platform whose curves do not migrate, or whose
    # migrations are not detected yet, keeps these defaults and never reports
    # a pool.

    def parse_pools_ready_from_logs(
        self,
        logs: Sequence[str],  # noqa: ARG002
        signature: str,  # noqa: ARG002
    ) -> list[PoolReady]:
        """Pools that a successful transaction's logs show a migration created.

        The caller has already dropped failed transactions: a reverted
        migration still leaves its logs.
        """
        return []

    def parse_pools_ready_from_block_transaction(
        self, transaction: dict[str, Any]
    ) -> list[PoolReady]:
        """Pools a successful blockSubscribe transaction's migrations created.

        `transaction` is one entry of a block's `transactions`, envelope and
        meta. The caller has dropped failed transactions and sets each
        result's signature. By default reads the logs.
        """
        meta = transaction.get("meta")
        if not isinstance(meta, dict):
            return []
        logs = meta.get("logMessages") or meta.get("log_messages")
        return self.parse_pools_ready_from_logs(logs, "") if logs else []

    def parse_pools_ready_from_geyser(
        self, transaction_info: object
    ) -> list[PoolReady]:
        """Pools a successful geyser transaction update's migrations created.

        `transaction_info` is the SubscribeUpdate, as for
        `parse_token_creation_from_geyser`. The caller has dropped failed
        transactions and sets each result's signature. By default reads the
        logs, in place.
        """
        logs = transaction_info.transaction.transaction.meta.log_messages
        return self.parse_pools_ready_from_logs(logs, "") if logs else []

    def parse_pool_ready_from_instruction(
        self,
        instruction_data: bytes,  # noqa: ARG002
        accounts: list[int],  # noqa: ARG002
        account_keys: list[bytes],  # noqa: ARG002
        signature: str,  # noqa: ARG002
    ) -> PoolReady | None:
        """The pool a top-level migration instruction moves the curve into.

        Read before execution, so the result has `pre_execution` set.
        """
        return None

    def get_migration_instruction_discriminators(self) -> list[bytes]:
        """Discriminators of the instructions that migrate a curve."""
        return []

    def get_migration_filter_accounts(self) -> list[Pubkey]:
        """Accounts every migration names and no trade does.

        The shreds listener subscribes on these, as it does on
        `get_creation_filter_accounts` for creations.
        """
        return []
