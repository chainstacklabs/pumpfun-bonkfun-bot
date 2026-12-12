"""Verify a pump.fun buy is sent once more when the curve's creator moved.

A fee-sharing setup moves `BondingCurve.creator` to the coin's sharing-config
PDA, often a slot or more after the create. A buy built for the creator the
listener reported then derives the wrong `creator_vault` and reverts with
ConstraintSeeds (2006); in extreme fast mode, which reads no curve, that was
the end of the trade.

Offline machine checks with a stub client and curve, no network and no funds
moved:

  A. A curve buy that reverts while the curve now names another creator is
     sent once more, built for that creator's vault, and the second attempt's
     outcome is what `execute` returns; it is not sent a third time. Checked
     in extreme fast mode and on the regular path, whose pre-buy read can
     precede the move.
  B. A reverted buy whose curve still names the same creator is not sent again.
  C. A curve that cannot be read after the revert leaves the revert standing,
     without raising.
  D. An unconfirmed buy is never sent again and the curve is not read: it may
     have landed.
  E. A revert on another platform, or of a buy sent to the AMM pool, reads no
     curve and is not sent again.
  F. The resend keeps the creator the recovery read found, even when its own
     pre-buy read comes from a node still showing the old one.
  G. A recovery read slower than `curve_refresh_budget` leaves the revert
     standing, though it would have shown the new creator.
  H. A resend that sends nothing, its own curve read failing, leaves the
     first buy's revert as the outcome, signature and all.

Usage:
    uv run tests/regression/verify_buy_creator_moved.py
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fakes import _check  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

from core.pubkeys import WSOL_MINT, SystemAddresses  # noqa: E402
from interfaces.core import (  # noqa: E402
    ConfirmationStatus,
    Platform,
    TokenInfo,
    TradeFailureReason,
)
from platforms import PlatformImplementations  # noqa: E402
from platforms.pumpfun.address_provider import (  # noqa: E402
    PumpFunAddresses,
    PumpFunAddressProvider,
)
from platforms.pumpfun.instruction_builder import (  # noqa: E402
    PumpFunInstructionBuilder,
)
from trading import platform_aware  # noqa: E402
from trading.base import TradeResult  # noqa: E402
from utils.idl_manager import get_idl_manager  # noqa: E402

PRICE = 0.00000004
TRADER = Pubkey.from_string("11111111111111111111111111111112")
PROVIDER = PumpFunAddressProvider()


class _Client:
    """Sends succeed; each confirmation answers the next status given."""

    def __init__(self, *statuses: ConfirmationStatus) -> None:
        self.statuses = list(statuses)
        self.sent: list = []

    async def build_and_send_transaction(
        self, instructions: list, *_a: object, **_k: object
    ) -> str:
        self.sent.append(instructions)
        return f"SIG{len(self.sent)}"

    async def confirm_transaction_detailed(
        self, *_a: object, **_k: object
    ) -> ConfirmationStatus:
        return self.statuses.pop(0)


class _Curve:
    """Answers each read with the next creator given; None fails the read."""

    def __init__(self, *creators: Pubkey | None, delay: float = 0.0) -> None:
        self.creators = list(creators)
        self.reads = 0
        self.delay = delay

    async def get_pool_state(self, _pool, commitment=None) -> dict:  # noqa: ANN001, ARG002
        self.reads += 1
        await asyncio.sleep(self.delay)
        creator = self.creators[min(self.reads, len(self.creators)) - 1]
        if creator is None:
            raise ValueError("account not found")  # noqa: TRY003
        return {
            "price_per_token": PRICE,
            "quote_mint": WSOL_MINT,
            "creator": str(creator),
            "is_mayhem_mode": False,
            "is_cashback_coin": False,
        }


async def _no_fee(_accounts: list) -> None:
    return None


def _coin(platform: Platform = Platform.PUMP_FUN) -> TokenInfo:
    mint = Pubkey.new_unique()
    curve = PROVIDER.derive_pool_address(mint)
    return TokenInfo(
        name="T",
        symbol="T",
        uri="",
        mint=mint,
        platform=platform,
        bonding_curve=curve,
        associated_bonding_curve=PROVIDER.derive_associated_bonding_curve(
            mint, curve, SystemAddresses.TOKEN_2022_PROGRAM
        ),
        user=TRADER,
        creator=TRADER,
        creator_vault=PROVIDER.derive_creator_vault(TRADER),
        token_program_id=SystemAddresses.TOKEN_2022_PROGRAM,
        quote_mint=WSOL_MINT,
        state_from_event=True,
    )


def _buyer(
    client: _Client, curve: _Curve, *, extreme_fast: bool = True
) -> platform_aware.PlatformAwareBuyer:
    platform_aware.get_platform_implementations = lambda _p, _c: (
        PlatformImplementations(
            address_provider=PROVIDER,
            instruction_builder=PumpFunInstructionBuilder(
                get_idl_manager().get_parser(Platform.PUMP_FUN)
            ),
            curve_manager=curve,
            event_parser=None,
        )
    )
    return platform_aware.PlatformAwareBuyer(
        client,
        SimpleNamespace(pubkey=TRADER, keypair=None),
        SimpleNamespace(calculate_priority_fee=_no_fee),
        amount=0.002,
        slippage=0.5,
        max_retries=1,
        extreme_fast_token_amount=50_000,
        extreme_fast_mode=extreme_fast,
        curve_refresh_budget=0.05,
    )


def _vaults(client: _Client) -> list[Pubkey]:
    """The creator vault each sent buy names, in send order."""
    vaults = []
    for instructions in client.sent:
        buy = next(i for i in instructions if i.program_id == PumpFunAddresses.PROGRAM)
        names = {meta.pubkey for meta in buy.accounts}
        vaults.append(
            next(
                (v for v in (_OLD_VAULT, _NEW_VAULT) if v in names),
                Pubkey.default(),
            )
        )
    return vaults


NEW_CREATOR = PumpFunAddresses.find_sharing_config(Pubkey.new_unique())
_OLD_VAULT = PROVIDER.derive_creator_vault(TRADER)
_NEW_VAULT = PROVIDER.derive_creator_vault(NEW_CREATOR)


def check_a_resent_for_new_creator() -> bool:
    print("A: a revert after the creator moved is sent once more, for the new one.")
    results = []
    for fast, reads in ((True, (NEW_CREATOR,)), (False, (TRADER, NEW_CREATOR))):
        mode = "extreme fast" if fast else "regular path"
        client = _Client(ConfirmationStatus.REVERTED, ConfirmationStatus.REVERTED)
        coin = _coin()
        result = asyncio.run(
            _buyer(client, _Curve(*reads), extreme_fast=fast).execute(coin)
        )
        vaults = _vaults(client)
        results.append(
            _check(
                f"{mode}: sent twice, old vault then new",
                vaults == [_OLD_VAULT, _NEW_VAULT],
                f"{len(client.sent)} sends",
            )
        )
        results.append(
            _check(
                f"{mode}: second attempt's outcome returned",
                result.tx_signature == "SIG2"
                and result.failure_reason is TradeFailureReason.REVERTED
                and coin.creator == NEW_CREATOR,
                f"{result.tx_signature}, creator {coin.creator}",
            )
        )
    return all(results)


def check_b_same_creator() -> bool:
    print("B: a revert with the creator unchanged is not sent again.")
    client = _Client(ConfirmationStatus.REVERTED)
    curve = _Curve(TRADER)
    result = asyncio.run(_buyer(client, curve).execute(_coin()))
    return _check(
        "one send, curve read once",
        len(client.sent) == 1 and curve.reads == 1 and result.tx_signature == "SIG1",
        f"{len(client.sent)} sends, {curve.reads} reads",
    )


def check_c_unreadable_curve() -> bool:
    print("C: an unreadable curve leaves the revert standing.")
    client = _Client(ConfirmationStatus.REVERTED)
    result = asyncio.run(_buyer(client, _Curve(None)).execute(_coin()))
    return _check(
        "one send, revert returned",
        len(client.sent) == 1 and result.failure_reason is TradeFailureReason.REVERTED,
        f"{len(client.sent)} sends, {result.failure_reason}",
    )


def check_d_unconfirmed() -> bool:
    print("D: an unconfirmed buy is never sent again.")
    client = _Client(ConfirmationStatus.UNCONFIRMED)
    curve = _Curve(NEW_CREATOR)
    result = asyncio.run(_buyer(client, curve).execute(_coin()))
    return _check(
        "one send, no curve read",
        len(client.sent) == 1
        and curve.reads == 0
        and result.failure_reason is TradeFailureReason.UNCONFIRMED,
        f"{len(client.sent)} sends, {curve.reads} reads",
    )


def check_e_other_venue_or_platform() -> bool:
    print("E: another platform, or the AMM pool, is not re-read or resent.")
    client = _Client(ConfirmationStatus.REVERTED)
    curve = _Curve(NEW_CREATOR)
    result = asyncio.run(_buyer(client, curve).execute(_coin(Platform.LETS_BONK)))
    other_platform = _check(
        "another platform: one send, no curve read",
        len(client.sent) == 1 and curve.reads == 0 and result.tx_signature == "SIG1",
        f"{len(client.sent)} sends, {curve.reads} reads",
    )
    curve = _Curve(NEW_CREATOR)
    buyer = _buyer(_Client(), curve)
    moved = asyncio.run(
        buyer._creator_moved(  # noqa: SLF001
            _coin(),
            TradeResult(
                success=False,
                platform=Platform.PUMP_FUN,
                failure_reason=TradeFailureReason.REVERTED,
                venue="PumpSwap",
            ),
        )
    )
    pool = _check(
        "a pool buy: no curve read",
        moved is False and curve.reads == 0,
        f"moved={moved}, {curve.reads} reads",
    )
    return other_platform and pool


def check_f_retry_keeps_creator() -> bool:
    print("F: the resend keeps the moved creator over a stale pre-buy read.")
    client = _Client(ConfirmationStatus.REVERTED, ConfirmationStatus.REVERTED)
    coin = _coin()
    # Regular path: pre-buy read, recovery read, then the resend's pre-buy read
    # from a node that has not seen the move yet.
    curve = _Curve(TRADER, NEW_CREATOR, TRADER)
    asyncio.run(_buyer(client, curve, extreme_fast=False).execute(coin))
    return _check(
        "second send for the new creator's vault",
        _vaults(client) == [_OLD_VAULT, _NEW_VAULT] and curve.reads == 3,  # noqa: PLR2004
        f"{len(client.sent)} sends, {curve.reads} reads",
    )


def check_g_slow_recovery_read() -> bool:
    print("G: a recovery read slower than the budget leaves the revert standing.")
    client = _Client(ConfirmationStatus.REVERTED)
    curve = _Curve(NEW_CREATOR, delay=0.2)
    result = asyncio.run(_buyer(client, curve).execute(_coin()))
    return _check(
        "one send, revert returned",
        len(client.sent) == 1 and result.tx_signature == "SIG1",
        f"{len(client.sent)} sends",
    )


def check_h_resend_sends_nothing() -> bool:
    print("H: a resend that sends nothing leaves the first revert standing.")
    client = _Client(ConfirmationStatus.REVERTED)
    # Regular path: pre-buy read, recovery read, then the resend's read fails.
    curve = _Curve(TRADER, NEW_CREATOR, None)
    result = asyncio.run(_buyer(client, curve, extreme_fast=False).execute(_coin()))
    return _check(
        "one send, its revert returned",
        len(client.sent) == 1
        and result.tx_signature == "SIG1"
        and result.failure_reason is TradeFailureReason.REVERTED,
        f"{len(client.sent)} sends, {result.tx_signature}, {result.failure_reason}",
    )


def main() -> int:
    results = [
        check_a_resent_for_new_creator(),
        check_b_same_creator(),
        check_c_unreadable_curve(),
        check_d_unconfirmed(),
        check_e_other_venue_or_platform(),
        check_f_retry_keeps_creator(),
        check_g_slow_recovery_read(),
        check_h_resend_sends_nothing(),
    ]
    for ok in results:
        print("  PASS" if ok else "  FAIL")
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
