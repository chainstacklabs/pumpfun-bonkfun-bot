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
  E. `SlotClock.wait_past` returns as soon as the estimated slot passes the
     creation slot, gives up after its budget when no reading moves past it,
     and waits one slot for an unknown slot, with no RPC call of its own.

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
from core.pubkeys import WSOL_MINT  # noqa: E402
from core.slot_clock import SLOT_SECONDS, SlotClock  # noqa: E402
from core.trade_deltas import TradeDeltas, read_trade_deltas  # noqa: E402
from interfaces.core import EventParser, Platform, TokenInfo  # noqa: E402
from platforms.pumpfun.curve_manager import decode_bonding_curve  # noqa: E402
from platforms.pumpfun.event_parser import PumpFunEventParser  # noqa: E402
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
    print("D: trade.block0 is validated, defaults to pay, and skip runs a clock.")
    return _report(_config_problems() + _trader_problems())


class _Client:
    """Fails any RPC call: waiting must not make one."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_slot(self) -> int:
        self.calls += 1
        raise RuntimeError("no RPC expected")  # noqa: TRY003


async def _wait_problems() -> list[str]:
    problems = []
    client = _Client()
    created = 5_000

    clock = SlotClock(client)
    clock._readings["stream"] = (created, slot_clock_module.monotonic())  # noqa: SLF001
    start = monotonic()
    passed = await clock.wait_past(created, budget=2.0)
    took = monotonic() - start
    if not passed or not SLOT_SECONDS * 0.8 <= took < SLOT_SECONDS + 0.2:
        problems.append(f"one slot later: passed={passed} after {took:.3f}s")

    stale = SlotClock(client)
    stale._readings["node"] = (  # noqa: SLF001
        created,
        slot_clock_module.monotonic() - SlotClock.STALE_SECONDS - 1,
    )
    start = monotonic()
    passed = await stale.wait_past(created, budget=STALE_BUDGET)
    took = monotonic() - start
    if passed or not STALE_BUDGET * 0.9 <= took < STALE_BUDGET + STALE_TOLERANCE:
        problems.append(f"no fresh reading: passed={passed} after {took:.3f}s")

    start = monotonic()
    passed = await clock.wait_past(None, budget=2.0)
    took = monotonic() - start
    if passed or not SLOT_SECONDS * 0.9 <= took < SLOT_SECONDS + 0.2:
        problems.append(f"unknown slot: passed={passed} after {took:.3f}s")
    if client.calls:
        problems.append(f"{client.calls} RPC calls while waiting")
    return problems


def check_e_wait() -> bool:
    print("E: skip waits for the creation slot to pass, bounded, with no RPC.")
    return _report(asyncio.run(_wait_problems()))


def main() -> int:
    results = [
        check_a_layouts(),
        check_b_fee_read(),
        check_c_log_line(),
        check_d_config(),
        check_e_wait(),
    ]
    for ok in results:
        print("  PASS" if ok else "  FAIL")
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
