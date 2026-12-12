"""Verify the bot reads pump.fun's block 0 tax and honours `trade.block0`.

pump.fun charges a tax on a trade that lands in a coin's creation slot, by
anyone but the coin's tax-exempt creator: `Global.block0_tax_bps` is added to
the protocol fee, and `TradeEvent.block0_fee` says how much of `fee` it was.
The vendored IDL predated it, so nothing decoded the rate, the curve's
`created_at_slot` / `tax_exempt_creator` or the event's `block0_fee`, and a
sniper paid the tax without saying so.

Offline machine checks against a recorded mainnet Global account, curve and
two buys of one coin (`recorded_block0_tax_from_mainnet.json`), no network and
no funds moved:

  A. The IDL decodes `Global.block0_tax_bps` from the account's last eight
     bytes, and a 206-byte curve's `created_at_slot` and `tax_exempt_creator`
     through the curve decoder; a curve too old to have them reads them as 0
     and the default pubkey.
  B. The buy in the creation slot reads its tax off pump.fun's `TradeEvent`
     (1% of the spend, matching the event's own field) into
     `TradeDeltas.block0_fee_raw`, the IDL decoding the whole event, its
     `vec` of shareholders included, instead of misreading every field past
     the vec; the buy one slot later reads 0; another
     mint, or the same event emitted by another program, reads 0; a platform
     with no tax reads 0 through the default `EventParser` method, and so
     does a read given no reader.
  C. A landed buy that paid the tax logs one line saying so; one that paid
     none logs nothing about it.
  D. `trade.block0` must be `pay` or `skip`, `pay` by default; under `skip`
     the trader keeps its own slot clock, under `pay` none, so the zero-RPC
     buy path is untouched; neither makes age count from the chain, and a
     trader built without `__init__` is on `pay`.
  E. `SlotClock.wait_past` releases only on a slot reading past the creation
     slot, polling the node while it waits: never on elapsed time, which
     released live while the node still showed the creation slot. A later slot
     already seen releases it with no read; a failing node or one stuck on the
     creation slot runs out the budget without raising; an unknown slot waits
     one slot.
     Shutdown cancels the clock and the tax-rate refresh without awaiting
     either, so a second Ctrl+C cannot skip closing positions and cleanup.
  F. `Block0TaxRate` reads the rate off the recorded Global, reads 0 off a
     Global from before the tax, keeps the last rate when a read fails, and
     answers `current()` with no RPC call; the trader keeps one only for a
     pump.fun launch bot under `pay`. A rate never read is None, apart from
     a read 0; startup reads once without holding the bot up, and the
     background refresh retries every `RETRY_SECONDS` until a read lands,
     rather than once a minute.
  H. A buy recovered after an unconfirmed send (`PositionManager._landed_buy`)
     reads and logs its tax like one confirmed at once, so trades.log does not
     record 0 for it.
  G. Under `pay`, a pump.fun curve buy's `max_sol_cost` makes room for the
     tax on top of slippage, in extreme fast mode and on the regular path, so
     a buy that lands in the creation slot is not refused for it; without a
     rate (`skip`) the cap is as before; while the tracker has read no rate
     yet, the buy is refused before anything is sent.

Usage:
    uv run tests/regression/verify_block0_tax.py
"""

import asyncio
import base64
import copy
import json
import logging
import sys
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import base58
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fakes import _check, _report  # noqa: E402
from solders.keypair import Keypair  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

import config_loader  # noqa: E402
from core import slot_clock as slot_clock_module  # noqa: E402
from core.pubkeys import WSOL_MINT, SystemAddresses  # noqa: E402
from core.slot_clock import SLOT_SECONDS, SlotClock  # noqa: E402
from core.trade_deltas import TradeDeltas, read_trade_deltas  # noqa: E402
from interfaces.core import (  # noqa: E402
    ConfirmationStatus,
    EventParser,
    Platform,
    TokenInfo,
)
from platforms import PlatformImplementations  # noqa: E402
from platforms.pumpfun.address_provider import (  # noqa: E402
    PumpFunAddresses,
    PumpFunAddressProvider,
)
from platforms.pumpfun.block0_tax import Block0TaxRate, block0_tax_bps  # noqa: E402
from platforms.pumpfun.curve_manager import decode_bonding_curve  # noqa: E402
from platforms.pumpfun.event_parser import PumpFunEventParser  # noqa: E402
from platforms.pumpfun.instruction_builder import (  # noqa: E402
    PumpFunInstructionBuilder,
)
from trading import platform_aware  # noqa: E402
from trading.settings import TraderSettings  # noqa: E402
from utils.idl_manager import get_idl_manager  # noqa: E402
from utils.idl_parser import IDLParser  # noqa: E402

FIXTURE = Path(__file__).with_name("recorded_block0_tax_from_mainnet.json")
LOGS_CONFIG = PROJECT_ROOT / "bots" / "bot-sniper-2-logs.yaml"
KEY = base58.b58encode(bytes(Keypair())).decode()
DEFAULT_PUBKEY = str(Pubkey.default())
TAX_BPS = 100
GLOBAL_TAX_OFFSET = 1096
# The curve length before the tax upgrade appended its two fields.
CURVE_LEN_BEFORE_TAX = 166
# How long a wait with nothing to wait for may take: its budget, give or take
# the scheduler.
STALE_BUDGET = 0.1
STALE_TOLERANCE = 0.2


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text())


def _idl() -> IDLParser:
    return get_idl_manager().get_parser(Platform.PUMP_FUN)


def check_a_layouts() -> bool:
    print("A: Global and the curve decode the tax fields.")
    fx = _fixture()
    idl = _idl()
    problems = []
    raw_global = base64.b64decode(fx["global"]["data_base64"])
    decoded = idl.decode_account_data(raw_global, "Global", skip_discriminator=True)
    tail = int.from_bytes(raw_global[GLOBAL_TAX_OFFSET:], "little")
    rate = (decoded or {}).get("block0_tax_bps")
    if rate != tail:
        problems.append(f"Global.block0_tax_bps {rate} != its bytes {tail}")
    if tail != TAX_BPS:
        problems.append(f"recorded tax {tail} bps, expected {TAX_BPS}")

    raw_curve = base64.b64decode(fx["curve"]["data_base64"])
    curve = decode_bonding_curve(idl, raw_curve) or {}
    if curve.get("created_at_slot") != fx["curve"]["created_at_slot"]:
        problems.append(f"created_at_slot {curve.get('created_at_slot')}")
    if str(curve.get("tax_exempt_creator")) != fx["curve"]["create_signer"]:
        problems.append(f"tax_exempt_creator {curve.get('tax_exempt_creator')}")
    old = decode_bonding_curve(idl, raw_curve[:CURVE_LEN_BEFORE_TAX]) or {}
    if old.get("created_at_slot") != 0 or str(old.get("tax_exempt_creator")) != (
        DEFAULT_PUBKEY
    ):
        problems.append(
            f"pre-tax curve read {old.get('created_at_slot')}, "
            f"{old.get('tax_exempt_creator')}"
        )
    return _report(problems)


def _deltas(trade: dict, parser: EventParser, mint: str) -> TradeDeltas | None:
    return read_trade_deltas(
        trade["transaction"],
        Pubkey.from_string(trade["wallet"]),
        Pubkey.from_string(trade["mint"]),
        WSOL_MINT,
        block0_fee=lambda logs: parser.block0_fee_raw(logs, Pubkey.from_string(mint)),
    )


def check_b_fee_read() -> bool:
    print("B: the tax paid is read off pump.fun's own TradeEvent.")
    fx = _fixture()
    parser = PumpFunEventParser(_idl())
    taxed, untaxed = fx["trades"]
    mint = fx["curve"]["mint"]
    logs = taxed["transaction"]["meta"]["logMessages"]
    want = taxed["sol_amount"] * TAX_BPS // 10_000

    d0 = _deltas(taxed, parser, mint)
    d1 = _deltas(untaxed, parser, mint)
    other = _deltas(taxed, parser, str(Pubkey.new_unique()))
    pump = str(parser.get_program_id())
    impostor = str(Pubkey.new_unique())
    moved = parser.block0_fee_raw(
        [line.replace(pump, impostor) for line in logs], Pubkey.from_string(mint)
    )
    # The interface's own method, as a platform that does not override it gets.
    default = EventParser.block0_fee_raw(
        SimpleNamespace(), logs, Pubkey.from_string(mint)
    )
    event = next(
        (
            e
            for line in logs
            if line.startswith("Program data: ")
            and (
                e := _idl().decode_event_data(
                    base64.b64decode(line[len("Program data: ") :]), "TradeEvent"
                )
            )
        ),
        None,
    )
    fields = (event or {}).get("fields", {})
    without = read_trade_deltas(
        taxed["transaction"],
        Pubkey.from_string(taxed["wallet"]),
        Pubkey.from_string(mint),
        WSOL_MINT,
    )
    return all(
        [
            _check(
                "creation-slot buy",
                d0 is not None and d0.block0_fee_raw == taxed["block0_fee"] == want,
                f"{d0 and d0.block0_fee_raw} of {taxed['sol_amount']}",
            ),
            _check(
                "whole event decodes, past its vec of shareholders",
                fields.get("shareholders") == []
                and fields.get("quote_amount") == taxed["sol_amount"]
                and fields.get("block0_fee") == taxed["block0_fee"],
                f"shareholders {fields.get('shareholders')}, quote_amount "
                f"{fields.get('quote_amount')}, block0_fee {fields.get('block0_fee')}",
            ),
            _check(
                "next-slot buy",
                d1 is not None and d1.block0_fee_raw == 0,
                f"{d1 and d1.block0_fee_raw}",
            ),
            _check(
                "another mint",
                other is not None and other.block0_fee_raw == 0,
                f"{other and other.block0_fee_raw}",
            ),
            _check("emitted by another program", moved == 0, f"{moved}"),
            _check("platform without a tax", default == 0, f"{default}"),
            _check(
                "no reader given",
                without is not None and without.block0_fee_raw == 0,
                f"{without and without.block0_fee_raw}",
            ),
        ]
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def check_c_log_line() -> bool:
    print("C: a buy that paid the tax says so; one that did not stays quiet.")
    coin = TokenInfo(
        name="C",
        symbol="C",
        uri="",
        mint=Pubkey.new_unique(),
        platform=Platform.PUMP_FUN,
        quote_mint=WSOL_MINT,
    )
    capture = _Capture()
    platform_aware.logger.addHandler(capture)
    try:
        platform_aware.log_block0_fee(
            coin,
            TradeDeltas(
                tokens_raw=1,
                quote_raw=-10,
                network_fee_lamports=0,
                block0_fee_raw=98_765,
            ),
        )
        paid = list(capture.lines)
        capture.lines.clear()
        platform_aware.log_block0_fee(
            coin, TradeDeltas(tokens_raw=1, quote_raw=-10, network_fee_lamports=0)
        )
        quiet = list(capture.lines)
    finally:
        platform_aware.logger.removeHandler(capture)
    return all(
        [
            _check(
                "taxed",
                len(paid) == 1
                and "0.000098765 SOL" in paid[0]
                and "block 0 tax" in paid[0],
                f"{paid}",
            ),
            _check("untaxed", not quiet, f"{quiet}"),
        ]
    )


def _settings(block0: str | None = None) -> TraderSettings:
    extra = {} if block0 is None else {"block0": block0}
    return TraderSettings(
        rpc_endpoint="",
        wss_endpoint="",
        private_key=KEY,
        buy_amount=0.01,
        buy_slippage=0.1,
        sell_slippage=0.1,
        **extra,
    )


def _config_problems() -> list[str]:
    problems = []
    base = yaml.safe_load(LOGS_CONFIG.read_text())
    base["private_key"] = KEY
    for value, ok in (("pay", True), ("skip", True), ("wait", False), (None, True)):
        config = copy.deepcopy(base)
        if value is None:
            config["trade"].pop("block0", None)
        else:
            config["trade"]["block0"] = value
        try:
            config_loader.validate_config(config)
            accepted = True
        except ValueError:
            accepted = False
        if accepted != ok:
            problems.append(f"block0 {value!r}: accepted={accepted}")
    if _settings().block0 != "pay":
        problems.append(f"default {_settings().block0!r}, not 'pay'")
    return problems


def _trader_problems() -> list[str]:
    from trading import universal_trader  # noqa: PLC0415 - patched below

    problems = []
    originals = (
        universal_trader.SolanaClient,
        universal_trader.ListenerFactory.create_listener,
    )
    universal_trader.SolanaClient = lambda *_a, **_k: SimpleNamespace(rpc_endpoint="")
    universal_trader.ListenerFactory.create_listener = staticmethod(
        lambda **_k: SimpleNamespace()
    )
    try:
        for block0, want in (("skip", True), ("pay", False)):
            trader = universal_trader.UniversalTrader(_settings(block0))
            if (trader.block0_clock is not None) != want:
                problems.append(f"{block0}: clock {trader.block0_clock}")
            if trader.intake.slot_clock is not None:
                problems.append(f"{block0}: age counts from the chain under detection")
        bare = universal_trader.UniversalTrader.__new__(
            universal_trader.UniversalTrader
        )
        if (bare.block0, bare.block0_clock) != ("pay", None):
            problems.append("a trader built without __init__ is not on pay")
    finally:
        universal_trader.SolanaClient = originals[0]
        universal_trader.ListenerFactory.create_listener = staticmethod(originals[1])
    return problems


def check_d_config() -> bool:
    print("D: trade.block0 is validated, defaults to pay, and skip keeps a clock.")
    return _report(_config_problems() + _trader_problems())


class _Client:
    """Answers `get_slot` from `slots`, the last one repeating; can fail."""

    def __init__(self, *slots: int, fail: bool = False) -> None:
        self.slots = list(slots)
        self.fail = fail
        self.calls = 0

    async def get_slot(self) -> int:
        self.calls += 1
        if self.fail or not self.slots:
            raise RuntimeError("node unavailable")  # noqa: TRY003
        return self.slots.pop(0) if len(self.slots) > 1 else self.slots[0]


async def _timed(clock: SlotClock, slot: int | None, budget: float) -> tuple:
    start = monotonic()
    passed = await clock.wait_past(slot, budget=budget)
    return passed, monotonic() - start


async def _wait_problems() -> list[str]:
    problems = []
    created = 5_000

    # The node shows the creation slot twice, then the next one: release on
    # the third read, not on elapsed time.
    reads = (created, created, created + 1)
    node = _Client(*reads)
    passed, took = await _timed(SlotClock(node), created, 2.0)
    if not passed or node.calls != len(reads):
        problems.append(f"release on the read past it: {passed}, {node.calls} reads")

    # A reading long ago at the creation slot: an estimate would say many slots
    # have passed. Without a read past it, the wait must not release.
    old = SlotClock(_Client(created))
    old._readings["stream"] = (created, slot_clock_module.monotonic() - 30)  # noqa: SLF001
    passed, took = await _timed(old, created, STALE_BUDGET)
    if passed or not STALE_BUDGET * 0.9 <= took < STALE_BUDGET + STALE_TOLERANCE:
        problems.append(f"elapsed time alone released it: {passed} after {took:.3f}s")

    # A later slot already seen is proof: no read needed.
    seen = _Client(fail=True)
    clock = SlotClock(seen)
    clock.observe(created + 3)
    passed, took = await _timed(clock, created, 2.0)
    if not passed or seen.calls:
        problems.append(f"a later slot already seen: {passed}, {seen.calls} reads")

    # A failing node: bounded by the budget, no exception.
    passed, took = await _timed(SlotClock(_Client(fail=True)), created, STALE_BUDGET)
    if passed or not STALE_BUDGET * 0.9 <= took < STALE_BUDGET + STALE_TOLERANCE:
        problems.append(f"failing node: {passed} after {took:.3f}s")

    passed, took = await _timed(SlotClock(_Client(fail=True)), None, 2.0)
    if passed or not SLOT_SECONDS * 0.9 <= took < SLOT_SECONDS + 0.2:
        problems.append(f"unknown slot: passed={passed} after {took:.3f}s")
    return problems


async def _cancel_problems() -> list[str]:
    import inspect  # noqa: PLC0415 - only this check reads source

    from trading import universal_trader  # noqa: PLC0415

    problems = []
    clock = SlotClock(_Client(fail=True))
    rate = Block0TaxRate(_GlobalClient(None))
    clock.start()
    rate.start()
    for name, reader in (("slot clock", clock), ("tax rate", rate)):
        if inspect.iscoroutinefunction(reader.cancel):
            problems.append(f"{name}.cancel must not be awaited")
        task = reader._task  # noqa: SLF001
        reader.cancel()
        await asyncio.sleep(0)
        if not task.cancelled():
            problems.append(f"{name}: cancel() left its task running")
    start = inspect.getsource(universal_trader.UniversalTrader.start)
    for awaited in ("await self.block0_clock", "await self.block0_tax"):
        if awaited in start:
            problems.append(f"shutdown awaits {awaited.split('.')[-1]}")
    return problems


def check_e_wait() -> bool:
    print("E: skip releases only on a slot reading past the creation slot.")
    return _report(asyncio.run(_wait_problems()) + asyncio.run(_cancel_problems()))


class _GlobalClient:
    """Serves the recorded Global, or fails, the first `fail_first` reads too."""

    def __init__(self, data: bytes | None, fail_first: int = 0) -> None:
        self.data = data
        self.fail_first = fail_first
        self.calls = 0

    async def get_account_info(self, *_a: object, **_k: object) -> SimpleNamespace:
        self.calls += 1
        if self.data is None or self.calls <= self.fail_first:
            raise RuntimeError("node unavailable")  # noqa: TRY003
        return SimpleNamespace(data=self.data)


def _quick(rate: Block0TaxRate) -> Block0TaxRate:
    rate.RETRY_SECONDS = 0.01
    return rate


async def _rate_problems() -> list[str]:
    problems = []
    raw = base64.b64decode(_fixture()["global"]["data_base64"])
    if block0_tax_bps(raw) != TAX_BPS or block0_tax_bps(raw[:GLOBAL_TAX_OFFSET]) != 0:
        problems.append("block0_tax_bps off the recorded or a pre-tax Global")
    client = _GlobalClient(raw)
    rate = Block0TaxRate(client)
    if rate.current() is not None:
        problems.append(f"before any read: {rate.current()}, want None")
    await rate.read()
    client.data = None
    await rate.read()
    calls = client.calls
    if rate.current() != TAX_BPS or client.calls != calls:
        problems.append(f"after a failed read: {rate.current()}, calls {client.calls}")
    rate.current()
    if client.calls != calls:
        problems.append("current() made an RPC call")
    return problems + await _startup_problems(raw)


async def _startup_problems(raw: bytes) -> list[str]:
    problems = []
    down = _GlobalClient(None)
    rate = _quick(Block0TaxRate(down))
    if await rate.read_at_startup() is not None or rate.bps is not None:
        problems.append(f"a node that never answers read as {rate.bps}")
    if down.calls != 1 or rate.current() is not None:
        problems.append(f"startup read {down.calls} times, current {rate.current()}")
    zero = _quick(Block0TaxRate(_GlobalClient(raw[:GLOBAL_TAX_OFFSET])))
    if await zero.read_at_startup() != 0 or zero.bps != 0:
        problems.append(f"a zero rate read as {zero.bps}, not 0")
    late = _GlobalClient(raw, fail_first=2)
    rate = _quick(Block0TaxRate(late))
    await rate.read_at_startup()
    rate.start()
    try:
        await asyncio.sleep(0.2)
    finally:
        rate.cancel()
    if rate.bps != TAX_BPS:
        problems.append(
            f"unread after startup, the refresh waited a full {rate.REFRESH_SECONDS:g}s"
        )
    return problems


def _tracker_problems() -> list[str]:
    from trading import universal_trader  # noqa: PLC0415 - patched below

    problems = []
    originals = (
        universal_trader.SolanaClient,
        universal_trader.ListenerFactory.create_listener,
    )
    universal_trader.SolanaClient = lambda *_a, **_k: SimpleNamespace(rpc_endpoint="")
    universal_trader.ListenerFactory.create_listener = staticmethod(
        lambda **_k: SimpleNamespace()
    )
    try:
        for block0, want in (("pay", True), ("skip", False)):
            trader = universal_trader.UniversalTrader(_settings(block0))
            if (trader.block0_tax is not None) != want:
                problems.append(f"{block0}: tax tracker {trader.block0_tax}")
            if (trader.buyer.block0_tax_bps is not None) != want:
                problems.append(f"{block0}: buyer rate {trader.buyer.block0_tax_bps}")
    finally:
        universal_trader.SolanaClient = originals[0]
        universal_trader.ListenerFactory.create_listener = staticmethod(originals[1])
    return problems


def check_f_rate() -> bool:
    print("F: the rate is read off Global and kept without a call per buy.")
    return _report(asyncio.run(_rate_problems()) + _tracker_problems())


BUY_AMOUNT = 0.002
SLIPPAGE = 0.5
FAST_TOKENS = 50_000
PRICE = 0.00000004
TRADER = Pubkey.from_string("11111111111111111111111111111112")


class _SendClient:
    def __init__(self) -> None:
        self.sent: list = []

    async def build_and_send_transaction(
        self, instructions: list, *_a: object, **_k: object
    ) -> str:
        self.sent.append(instructions)
        return "STUB_SIGNATURE"

    async def confirm_transaction_detailed(
        self, *_a: object, **_k: object
    ) -> ConfirmationStatus:
        return ConfirmationStatus.REVERTED


class _Curve:
    async def get_pool_state(self, _pool, commitment=None) -> dict:  # noqa: ANN001, ARG002
        return {
            "price_per_token": PRICE,
            "quote_mint": WSOL_MINT,
            "creator": str(TRADER),
            "is_mayhem_mode": False,
            "is_cashback_coin": False,
        }


async def _no_fee(_accounts: list) -> None:
    return None


def _max_sol_cost(*, extreme_fast: bool, rate: int | None) -> int:
    provider = PumpFunAddressProvider()
    mint = Pubkey.new_unique()
    curve = provider.derive_pool_address(mint)
    coin = TokenInfo(
        name="T",
        symbol="T",
        uri="",
        mint=mint,
        platform=Platform.PUMP_FUN,
        bonding_curve=curve,
        associated_bonding_curve=provider.derive_associated_bonding_curve(
            mint, curve, SystemAddresses.TOKEN_2022_PROGRAM
        ),
        user=TRADER,
        creator=TRADER,
        creator_vault=provider.derive_creator_vault(TRADER),
        token_program_id=SystemAddresses.TOKEN_2022_PROGRAM,
        quote_mint=WSOL_MINT,
        state_from_event=True,
    )
    platform_aware.get_platform_implementations = lambda _p, _c: (
        PlatformImplementations(
            address_provider=provider,
            instruction_builder=PumpFunInstructionBuilder(_idl()),
            curve_manager=_Curve(),
            event_parser=None,
        )
    )
    client = _SendClient()
    buyer = platform_aware.PlatformAwareBuyer(
        client,
        SimpleNamespace(pubkey=TRADER, keypair=None),
        SimpleNamespace(calculate_priority_fee=_no_fee),
        amount=BUY_AMOUNT,
        slippage=SLIPPAGE,
        max_retries=1,
        extreme_fast_token_amount=FAST_TOKENS,
        extreme_fast_mode=extreme_fast,
        block0_tax_bps=None if rate is None else (lambda: None if rate < 0 else rate),
    )
    result = asyncio.run(buyer.execute(coin))
    if not client.sent:
        print(f"    not sent: {result.error_message}")
        # Refused for the missing rate, not failed some other way.
        return -1 if "tax rate is not read yet" in (result.error_message or "") else -2
    buy = next(ix for ix in client.sent[0] if ix.program_id == PumpFunAddresses.PROGRAM)
    return int.from_bytes(bytes(buy.data)[16:24], "little")


#: `_max_sol_cost`'s stand-in for a rate the tracker answers None for.
UNREAD = -1


def check_g_cost_cap() -> bool:
    print("G: under pay a curve buy's cost cap makes room for the tax.")
    base = int(BUY_AMOUNT * 1e9 * (1 + SLIPPAGE))
    taxed = int(BUY_AMOUNT * 1e9 * (1 + SLIPPAGE) * (1 + TAX_BPS / 10_000))
    results = []
    for fast in (True, False):
        mode = "extreme fast" if fast else "regular path"
        with_rate = _max_sol_cost(extreme_fast=fast, rate=TAX_BPS)
        without = _max_sol_cost(extreme_fast=fast, rate=None)
        results.append(
            _check(f"{mode}, pay", with_rate == taxed, f"{with_rate} want {taxed}")
        )
        results.append(
            _check(f"{mode}, no rate", without == base, f"{without} want {base}")
        )
        # A rate the tracker has not read yet (`UNREAD`): refused, not sent.
        unread = _max_sol_cost(extreme_fast=fast, rate=UNREAD)
        results.append(_check(f"{mode}, rate unread", unread == -1, f"{unread}"))
    return all(results)


class _RecoveredChain:
    """Reads the recorded taxed buy back, as `get_trade_deltas` does."""

    def __init__(self, trade: dict, mint: str) -> None:
        self.trade, self.mint = trade, mint

    async def get_trade_deltas(self, *_a: object, block0_fee=None, **_k: object):  # noqa: ANN001, ANN202
        return read_trade_deltas(
            self.trade["transaction"],
            Pubkey.from_string(self.trade["wallet"]),
            Pubkey.from_string(self.mint),
            WSOL_MINT,
            block0_fee=block0_fee,
        )


def check_h_recovered_buy() -> bool:
    print("H: a buy recovered after an unconfirmed send reads its tax too.")
    from trading.position_manager import PositionManager  # noqa: PLC0415

    fx = _fixture()
    taxed = fx["trades"][0]
    mint = fx["curve"]["mint"]
    manager = PositionManager.__new__(PositionManager)
    manager.solana_client = _RecoveredChain(taxed, mint)
    manager.wallet = SimpleNamespace(pubkey=Pubkey.from_string(taxed["wallet"]))
    manager.platform_implementations = SimpleNamespace(
        event_parser=PumpFunEventParser(_idl())
    )

    async def held(*_a: object) -> int:
        return 10**15

    manager._held_raw = held  # noqa: SLF001
    coin = TokenInfo(
        name="T",
        symbol="T",
        uri="",
        mint=Pubkey.from_string(mint),
        platform=Platform.PUMP_FUN,
        quote_mint=WSOL_MINT,
    )
    lines = _Capture()
    platform_aware.logger.addHandler(lines)
    try:
        result = asyncio.run(
            manager._landed_buy(  # noqa: SLF001
                coin,
                SimpleNamespace(tx_signature="SIG"),
                SimpleNamespace(quote_destination=None, spend_raw=None),
                "T",
                None,
            )
        )
    finally:
        platform_aware.logger.removeHandler(lines)
    want = taxed["sol_amount"] * TAX_BPS // 10_000
    got = (
        None
        if result is None or result.deltas is None
        else result.deltas.block0_fee_raw
    )
    logged = any("paid the block 0 tax" in line for line in lines.lines)
    return _report(
        ([] if got == want else [f"recovered buy read a tax of {got}, want {want}"])
        + ([] if logged else ["no tax line for the recovered buy"])
    )


def main() -> int:
    results = [
        check_a_layouts(),
        check_b_fee_read(),
        check_c_log_line(),
        check_d_config(),
        check_e_wait(),
        check_f_rate(),
        check_g_cost_cap(),
        check_h_recovered_buy(),
    ]
    for ok in results:
        print("  PASS" if ok else "  FAIL")
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
