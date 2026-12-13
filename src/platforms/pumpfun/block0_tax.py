"""pump.fun's block 0 tax rate, read off `Global` and kept fresh in the background."""

import asyncio

from core.client import SolanaClient
from platforms.pumpfun.address_provider import PumpFunAddresses
from utils.logger import get_logger

logger = get_logger(__name__)

#: `Global.block0_tax_bps` is the account's last field: a u64 at these bytes.
BLOCK0_TAX_OFFSET = 1096
GLOBAL_LEN_WITH_TAX = BLOCK0_TAX_OFFSET + 8


def block0_tax_bps(global_data: bytes) -> int:
    """The tax rate in basis points; 0 for a `Global` from before the tax existed."""
    if len(global_data) < GLOBAL_LEN_WITH_TAX:
        return 0
    return int.from_bytes(global_data[BLOCK0_TAX_OFFSET:GLOBAL_LEN_WITH_TAX], "little")


class Block0TaxRate:
    """The current block 0 tax rate, for sizing buys without an RPC call.

    `read_at_startup` before trading, then `start` refreshes it every
    `REFRESH_SECONDS`, or every `RETRY_SECONDS` while no read has landed: until
    one does, `current()` is None and the buyer refuses the buys that would
    need room for the tax. pump.fun changes the rate without notice, and its
    docs have shown a different rate from the chain's, so it is never
    hardcoded.
    """

    REFRESH_SECONDS = 60.0
    RETRY_SECONDS = 2.0

    def __init__(self, client: SolanaClient) -> None:
        self._client = client
        #: None until the first read lands; a failed read keeps the last value.
        self.bps: int | None = None
        self._task: asyncio.Task | None = None

    def current(self) -> int | None:
        """The last rate read; None before any read succeeded."""
        return self.bps

    async def read(self) -> int | None:
        """Read the rate now; the last known rate when the read fails."""
        try:
            account = await self._client.get_account_info(
                PumpFunAddresses.GLOBAL, commitment="confirmed"
            )
        except Exception as e:  # noqa: BLE001 - the last reading stays in use
            logger.warning(f"Could not read pump.fun's block 0 tax rate: {e!s}")
            return self.bps
        bps = block0_tax_bps(bytes(account.data))
        if bps != self.bps:
            logger.info(f"pump.fun block 0 tax: {bps} bps")
        self.bps = bps
        return bps

    async def read_at_startup(self) -> int | None:
        """Read the rate once, saying so when it fails; None until one lands.

        Not retried here, which would hold up the bot's start: `start` retries
        every `RETRY_SECONDS` until a read lands.
        """
        if await self.read() is None:
            logger.warning(
                "No block 0 tax rate read yet: new pump.fun coins are not bought "
                f"until one lands; retrying every {self.RETRY_SECONDS:g}s"
            )
        return self.bps

    def start(self) -> None:
        """Refresh in the background; a second call does nothing."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="block0-tax")

    def cancel(self) -> None:
        """Stop refreshing without waiting, so shutdown has nothing to await."""
        if self._task is not None:
            self._task.cancel()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(
                self.REFRESH_SECONDS if self.bps is not None else self.RETRY_SECONDS
            )
            await self.read()
