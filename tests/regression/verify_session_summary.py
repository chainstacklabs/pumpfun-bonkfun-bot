"""Verify the session summary printed when a bot stops.

A session ended with no summary: how it went had to be added up from the
per-trade lines by hand, and `trades/trades.log` rows did not say which bot,
of several run from one folder, made each trade.

Offline machine checks, no network and no funds moved; trades are logged in a
temporary folder:

  A. Each `trades.log` row names its bot; outside a bot's session, null.
  B. The session counts buys and sales, totals the priced sales' PnL by quote
     asset, counts estimated and unpriced sales apart, and adds up network
     fees and rent into and back from token accounts.
  C. A position's exit counts what triggered it: take profit or stop loss
     under `tp_sl`, `time_based` when the wait ran out. A stopped exit counts
     none.
  D. Each token account cleanup closes counts, with the rent it returned.
  E. `report` logs the summary, with the positions held and buys pending
     left for the next start, and appends it as one JSON line to
     `trades/sessions.log`; without a session it does nothing. The summary
     lines show on the terminal without `--verbose`.
  F. At shutdown the trader reports the positions its file still holds and
     the buys still pending there; a position sold and waiting for its close,
     or a pending buy cleared as never landed, counts as neither.
  G. Fees no trade row carries count too: a transaction the client signed
     that reverts, whichever confirmation path saw it, and a burn or account
     close that landed. Each counts once, however often it is checked; a
     revert already read to name its error is not read again, and one that
     was not is read in the background, counted as unread until then, so no
     caller waits on it, and closing the client lets such a read land first;
     a later check that reads one still unread fills it in, and a close
     confirmed by reading its transaction counts that read's fee without
     reading it again. One signed in an
     earlier run, resolved now, does not count; an unreadable fee stays unread
     and out of the sum. The summary's
     network fees include them and say how much of it they are.

Usage:
    uv run tests/regression/verify_session_summary.py
"""

import asyncio
import json
import logging
import os
import struct
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import base58  # noqa: E402
from _fakes import _report  # noqa: E402
from solders.hash import Hash  # noqa: E402
from solders.keypair import Keypair  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

from cleanup.manager import AccountCleanupManager  # noqa: E402
from core.client import SolanaClient  # noqa: E402
from core import session  # noqa: E402
from core.pubkeys import TOKEN_PROGRAM, USDC_MINT, WSOL_MINT, quote_symbol  # noqa: E402
from core.trade_deltas import TradeDeltas  # noqa: E402
from interfaces.core import ConfirmationStatus, Platform, TokenInfo  # noqa: E402
from trading import trade_log  # noqa: E402
from trading.base import PendingBuy, TradeResult  # noqa: E402
from trading.pnl import SalePnl  # noqa: E402
from trading.position_manager import PositionManager  # noqa: E402
from trading.position_store import PositionStore  # noqa: E402
from trading.settings import TraderSettings  # noqa: E402
from trading.universal_trader import UniversalTrader  # noqa: E402
from utils import console  # noqa: E402

KEY = base58.b58encode(bytes(Keypair())).decode()
SOL = 1_000_000_000
RENT = 2_039_280


def _coin(quote: Pubkey = WSOL_MINT) -> TokenInfo:
    return TokenInfo(
        name="C",
        symbol="C",
        uri="",
        mint=Pubkey.new_unique(),
        platform=Platform.PUMP_FUN,
        quote_mint=quote,
        token_program_id=TOKEN_PROGRAM,
    )


def _rows() -> list[dict]:
    path = Path("trades") / "trades.log"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _sale(pnl: float, *, from_chain: bool = True, sol: bool = True) -> SalePnl:
    return SalePnl(
        pnl=pnl,
        pct=0.0,
        sold=1.0,
        sale_from_chain=from_chain,
        cost_from_chain=True,
        sol_quote=sol,
    )


def check_a_rows_name_their_bot() -> bool:
    print("A: each trades.log row names its bot.")
    problems = []
    session._current = session.Session()  # noqa: SLF001 - no session started
    trade_log.log_trade("buy", _coin(), 1.0, 1.0, "s")
    session.start("bot-one")
    trade_log.log_trade("buy", _coin(), 1.0, 1.0, "s")
    bots = [row.get("bot", "missing") for row in _rows()]
    if bots != [None, "bot-one"]:
        problems.append(f"rows name {bots}, want [None, 'bot-one']")
    return _report(problems)


def check_b_totals() -> bool:
    print("B: the session totals its trades.")
    problems = []
    session.start("bot-two")
    buy = TradeDeltas(1_000_000, -SOL // 100, 10_000, rent_deposited_lamports=RENT)
    sell = TradeDeltas(-1_000_000, SOL // 50, 5_000, rent_refunded_lamports=0)
    trade_log.log_trade("buy", _coin(), 1.0, 1.0, "b", deltas=buy)
    trade_log.log_trade("sell", _coin(), 1.0, 1.0, "s", deltas=sell, pnl=_sale(0.01))
    trade_log.log_trade(
        "sell", _coin(), 1.0, 1.0, "s", pnl=_sale(-0.004, from_chain=False)
    )
    trade_log.log_trade(
        "sell", _coin(USDC_MINT), 1.0, 1.0, "s", pnl=_sale(1.5, sol=False)
    )
    trade_log.log_trade("sell", _coin(), 1.0, 1.0, "s")
    s = session.current()
    got = (s.buys, s.sales, s.unpriced, s.estimated)
    if got != (1, 4, 1, 1):
        problems.append(f"buys, sales, unpriced, estimated = {got}")
    usdc = quote_symbol(USDC_MINT)
    if abs(s.pnl.get("SOL", 0) - 0.006) > 1e-12 or s.pnl.get(usdc) != 1.5:  # noqa: PLR2004
        problems.append(f"PnL by quote {s.pnl}")
    if abs(s.network_fees_sol - 15_000 / SOL) > 1e-15:  # noqa: PLR2004
        problems.append(f"network fees {s.network_fees_sol}")
    if abs(s.rent_deposited_sol - RENT / SOL) > 1e-15:  # noqa: PLR2004
        problems.append(f"rent deposited {s.rent_deposited_sol}")
    return _report(problems)


class _Seller:
    async def execute(self, _token_info: TokenInfo, **kw: object) -> TradeResult:
        return TradeResult(
            success=True,
            tx_signature="sold",
            amount=kw["token_amount"],
            amount_raw=kw.get("token_amount_raw"),
            price=kw["token_price"],
        )


def _manager(**settings: object) -> PositionManager:
    async def price(_token: TokenInfo) -> float:
        return settings.pop("_price", 3.0)

    fields = {
        "rpc_endpoint": "",
        "wss_endpoint": "",
        "private_key": KEY,
        "buy_amount": 0.01,
        "buy_slippage": 0.1,
        "sell_slippage": 0.1,
        "take_profit_percentage": 0.5,
        "stop_loss_percentage": 0.4,
        "max_hold_time": 60,
        "price_check_interval": 0.01,
        "wait_time_after_buy": 0,
    }
    manager = PositionManager(
        TraderSettings(**(fields | settings)),
        seller=_Seller(),
        solana_client=SimpleNamespace(),
        wallet=SimpleNamespace(pubkey=Pubkey.new_unique()),
        priority_fee_manager=None,
        platform_implementations=SimpleNamespace(
            curve_market=SimpleNamespace(get_price=price), graduated_market=None
        ),
    )

    async def read_sale(
        _token: TokenInfo, _sell: TradeResult, price: float, *_a: object
    ) -> TradeResult:
        return TradeResult(success=True, tx_signature="sold", amount=1.0, price=price)

    manager._read_sale = read_sale  # noqa: SLF001
    return manager


async def _exits() -> list[str]:
    problems = []
    buy = TradeResult(success=True, price=1.0, amount=1.0, amount_raw=1_000_000)
    session.start("bot-three")
    tp = _manager(exit_strategy="tp_sl")
    await asyncio.wait_for(tp.manage(_coin(), buy), 5)
    timed = _manager(exit_strategy="time_based")
    await asyncio.wait_for(timed.manage(_coin(), buy), 5)
    await tp.wait_all()
    await timed.wait_all()
    exits = dict(session.current().exits)
    if exits != {"take_profit": 1, "time_based": 1}:
        problems.append(f"exits {exits}")
    return problems


def check_c_exits() -> bool:
    print("C: each exit counts what triggered it.")
    return _report(asyncio.run(_exits()))


class _CloseClient:
    """One emptied token account, closed on the first send."""

    def __init__(self, mint: Pubkey, owner: Pubkey) -> None:
        data = bytearray(165)
        data[0:32], data[32:64] = bytes(mint), bytes(owner)
        struct.pack_into("<Q", data, 64, 0)
        data[108] = 1
        self.account = SimpleNamespace(
            data=bytes(data), owner=TOKEN_PROGRAM, lamports=RENT
        )

    async def get_account_info(self, *_a: object, **_k: object) -> SimpleNamespace:
        return self.account

    async def build_and_send_transaction(self, *_a: object, **_k: object) -> str:
        return "closed"

    async def confirm_transaction(self, *_a: object, **_k: object) -> bool:
        return True

    def record_untraded_fee(self, signature: str) -> None:
        session.current().add_fee(signature, 5_000)


def check_d_closes() -> bool:
    print("D: each account close counts with the rent it returned.")
    session.start("bot-four")
    mint, owner = Pubkey.new_unique(), Pubkey.new_unique()
    address = Pubkey.new_unique()
    wallet = SimpleNamespace(
        pubkey=owner, keypair=None, get_associated_token_address=lambda *_a: address
    )
    manager = AccountCleanupManager(
        _CloseClient(mint, owner), wallet, priority_fee_manager=None
    )
    asyncio.run(manager.cleanup_ata(mint, TOKEN_PROGRAM, after_slot=1))
    s = session.current()
    problems = []
    if (s.closes, s.rent_closed_sol) != (1, RENT / SOL):
        problems.append(f"closes {s.closes}, rent back {s.rent_closed_sol}")
    return _report(problems)


class _Rpc:
    """A client's RPC answers: a reverted transaction per signature, or none."""

    def __init__(self, fees: dict[str, int | None], slow: str = "") -> None:
        self.fees = fees
        self.slow = slow
        self.reads: list[str] = []

    async def get_transaction(self, signature: str, **_k: object) -> dict | None:
        self.reads.append(signature)
        if signature == self.slow:
            await asyncio.sleep(SLOW_READ)
        fee = self.fees.get(signature)
        if fee is None:
            return None
        return {
            "meta": {"err": {"InstructionError": [0, {"Custom": 2006}]}, "fee": fee}
        }

    async def status(self, _body: dict, **_k: object) -> dict:
        return {
            "result": {
                "value": [
                    {"slot": 1, "confirmationStatus": "confirmed", "err": {"x": 1}}
                ]
            }
        }


SLOW_READ = 0.3


def _client(rpc: _Rpc) -> SolanaClient:
    client = SolanaClient.__new__(SolanaClient)
    client._fee_reads = set()  # noqa: SLF001
    client._blockhash_updater_task = None  # noqa: SLF001
    client._client = None  # noqa: SLF001
    client._session = None  # noqa: SLF001
    client._get_transaction_result = rpc.get_transaction  # noqa: SLF001
    client.post_rpc = rpc.status
    return client


async def _signed_by_client() -> str:
    """Sign through `build_and_send_transaction`, as the bot does."""

    class _Node:
        async def send_transaction(self, transaction: object, _opts: object) -> object:
            return SimpleNamespace(value=transaction.signatures[0])

    class _Limiter:
        async def acquire(self) -> None:
            return None

    client = SolanaClient.__new__(SolanaClient)
    client._client = _Node()  # noqa: SLF001
    client._cached_blockhash = Hash.default()  # noqa: SLF001
    client._cached_last_valid_block_height = 1  # noqa: SLF001
    client._blockhash_lock = asyncio.Lock()  # noqa: SLF001
    client._rate_limiter = _Limiter()  # noqa: SLF001

    async def get_client() -> _Node:
        return client._client  # noqa: SLF001

    client.get_client = get_client
    signature = await client.build_and_send_transaction([], Keypair(), max_retries=1)
    return str(signature)


def _revert_problems() -> list[str]:
    """Reverts on every confirmation path, signed here, earlier or unreadable."""
    problems = []
    session.start("bot-seven")
    tally = session.current()
    signed = asyncio.run(_signed_by_client())
    if not tally.wants_fee(signed):
        problems.append("a transaction the client signed is not this session's")
    named, status, unread, earlier = "named", "status", "unread", "earlier"
    for signature in (named, status, unread):
        tally.note_signed(signature)
    rpc = _Rpc(
        {signed: 7_000, named: 11_000, status: 13_000, earlier: 17_000}, slow=status
    )
    client = _client(rpc)

    reads_to_name: list[int] = []
    waited: list[float] = []
    unread_meanwhile: list[int] = []

    async def run() -> None:
        # The status path, its error named from the transaction it read.
        await client._name_status_revert(  # noqa: SLF001
            named, {"InstructionError": [0, {"Custom": 2006}]}, None
        )
        reads_to_name.append(rpc.reads.count(named))
        # Seen again by a later check: counted once.
        await client.verify_transaction_status(named, on_revert=lambda _e: None)
        await client.verify_transaction_status(signed, on_revert=lambda _e: None)
        # A revert seen with no transaction read: its fee is read in the
        # background, so the slow read holds nothing up.
        started = monotonic()
        await client.get_signature_outcome(status)
        waited.append(monotonic() - started)
        unread_meanwhile.append(tally.untraded_fees_unread)
        client.record_untraded_fee(unread)
        await client.get_signature_outcome(earlier)
        # Shutdown closes the client: a fee still being read lands first.
        await client.close()
        # By now any background read has run: the naming read and the later
        # check's own, no third one to count the fee.
        reads_to_name.append(rpc.reads.count(named))

    asyncio.run(run())
    if reads_to_name != [1, 2]:
        problems.append(
            f"reads of a named revert, after naming and at shutdown: "
            f"{reads_to_name}, want [1, 2]"
        )
    if waited[0] >= SLOW_READ:
        problems.append(f"a revert check waited {waited[0]:.2f}s for its fee read")
    if unread_meanwhile != [1]:
        problems.append(f"a fee being read counted {unread_meanwhile}, want unread")
    if earlier in rpc.reads:
        problems.append("read the fee of a transaction signed in an earlier run")
    want = (7_000 + 11_000 + 13_000) / SOL
    got = (tally.untraded_transactions, tally.untraded_fees_unread)
    if got != (4, 1) or abs(tally.untraded_fees_sol - want) > 1e-15:  # noqa: PLR2004
        problems.append(
            f"counted {got[0]} ({got[1]} unread), {tally.untraded_fees_sol} SOL; "
            f"want 4 (1 unread), {want}"
        )
    return problems + _summary_problems(tally, want)


def _summary_problems(tally: session.Session, want: float) -> list[str]:
    """The costs line and sessions.log include the untraded fees."""
    problems = []
    tally.network_fees_sol = 2 / SOL
    line = next(
        x for x in tally.lines(held=0, pending=0) if x.startswith("Session costs")
    )
    total = f"network fees {(2 / SOL) + want:.6f} SOL"
    share = f"({want:.6f} of it on 4 transaction(s) that traded nothing"
    if total not in line or share not in line or "1 unread" not in line:
        problems.append(f"costs line: {line}")
    logged = tally.as_dict(held=0, pending=0)["network_fees_sol"]
    if abs(logged - (2 / SOL + want)) > 1e-15:  # noqa: PLR2004
        problems.append("sessions.log network_fees_sol leaves them out")
    return problems


def _close_problems() -> list[str]:
    """A landed close counts its fee only when signed this session."""
    problems = []
    session.start("bot-eight")
    mint, owner = Pubkey.new_unique(), Pubkey.new_unique()
    wallet = SimpleNamespace(
        pubkey=owner, keypair=None, get_associated_token_address=lambda *_a: owner
    )
    asyncio.run(
        AccountCleanupManager(
            _CloseClient(mint, owner), wallet, priority_fee_manager=None
        ).cleanup_ata(mint, TOKEN_PROGRAM, after_slot=1)
    )
    s = session.current()
    if (s.untraded_transactions, s.untraded_fees_sol) != (0, 0.0):
        problems.append("a close not signed this session was counted")
    session.start("bot-nine")
    session.current().note_signed("closed")
    asyncio.run(
        AccountCleanupManager(
            _CloseClient(mint, owner), wallet, priority_fee_manager=None
        ).cleanup_ata(mint, TOKEN_PROGRAM, after_slot=1)
    )
    s = session.current()
    if (s.untraded_transactions, s.untraded_fees_sol) != (1, 5_000 / SOL):
        problems.append(f"a landed close counted {s.untraded_transactions}")
    return problems


def _settle_problems() -> list[str]:
    """A fee left unread is filled in by a later check that reads it."""
    session.start("bot-ten")
    tally = session.current()
    tally.note_signed("late")
    rpc = _Rpc({})
    client = _client(rpc)

    async def run() -> None:
        client.record_untraded_fee("late")
        await client.close()
        rpc.fees["late"] = 19_000
        for _ in range(2):
            await client.verify_transaction_status("late", on_revert=lambda _e: None)

    asyncio.run(run())
    got = (tally.untraded_transactions, tally.untraded_fees_unread)
    if got != (1, 0) or tally.untraded_fees_sol != 19_000 / SOL:
        return [
            f"a fee read later: counted {got[0]} ({got[1]} unread), "
            f"{tally.untraded_fees_sol} SOL; want 1 (0 unread), {19_000 / SOL}"
        ]
    return []


def _kept_fee_problems() -> list[str]:
    """A close confirmed by reading its transaction counts that read's fee."""
    session.start("bot-eleven")
    tally = session.current()
    tally.note_signed("closed")
    reads: list[str] = []
    client = _client(_Rpc({}))

    async def read_once(signature: str, **_k: object) -> dict | None:
        reads.append(signature)
        if reads.count(signature) > 1:
            return None
        return {"meta": {"err": None, "fee": 5_000}}

    client._get_transaction_result = read_once  # noqa: SLF001

    async def run() -> list:
        statuses = [
            await client.verify_transaction_status("closed"),
            await client.verify_transaction_status("not-ours"),
        ]
        client.record_untraded_fee("closed")
        await client.close()
        return statuses

    statuses = asyncio.run(run())
    problems = []
    if statuses != [ConfirmationStatus.SUCCESS] * 2:
        problems.append(f"confirmations read {statuses}")
    got = (tally.untraded_transactions, tally.untraded_fees_unread)
    if got != (1, 0) or tally.untraded_fees_sol != 5_000 / SOL:
        problems.append(
            f"a confirmed close: counted {got[0]} ({got[1]} unread), "
            f"{tally.untraded_fees_sol} SOL; want 1 (0 unread), {5_000 / SOL}"
        )
    if reads.count("closed") != 1:
        problems.append(f"a confirmed close was read {reads.count('closed')} times")
    if tally._landed:  # noqa: SLF001
        problems.append(f"fees held after counting: {tally._landed}")  # noqa: SLF001
    return problems


def check_g_untraded_fees() -> bool:
    print("G: reverts, burns and closes count their fees, once each.")
    return _report(
        _revert_problems()
        + _settle_problems()
        + _kept_fee_problems()
        + _close_problems()
    )


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def check_e_report() -> bool:
    print("E: report logs the summary and appends it to sessions.log.")
    problems = []
    lines = _Lines()
    logging.getLogger().addHandler(lines)
    try:
        session._current = session.Session()  # noqa: SLF001
        session.report(held=0, pending=0)
        if Path("trades/sessions.log").exists() or lines.records:
            problems.append("reported without a session")
        session.start("bot-five")
        trade_log.log_trade("sell", _coin(), 1.0, 1.0, "s", pnl=_sale(0.02))
        session.current().add_exit("stop_loss")
        session.report(held=2, pending=1)
    finally:
        logging.getLogger().removeHandler(lines)
    texts = [r.getMessage() for r in lines.records]
    if not any(t.startswith("Session summary") and "1 stop_loss" in t for t in texts):
        problems.append(f"no summary line naming the exit: {texts}")
    if not any("2 position(s) held and 1 buy(s) pending" in t for t in texts):
        problems.append("no line naming what is left for the next start")
    hidden = [
        r.getMessage()
        for r in lines.records
        if console.classify(r.name, r.getMessage())[1]
    ]
    if hidden:
        problems.append(f"summary lines hidden without --verbose: {hidden}")
    rows = [json.loads(x) for x in Path("trades/sessions.log").read_text().splitlines()]
    if (
        len(rows) != 1
        or rows[0]["bot"] != "bot-five"
        or rows[0]["pnl"] != {"SOL": 0.02}
    ):
        problems.append(f"sessions.log holds {rows}")
    elif (rows[0]["positions_held"], rows[0]["buys_pending"]) != (2, 1):
        problems.append(f"sessions.log counts {rows[0]}")
    return _report(problems)


def check_f_trader_reports_what_is_left() -> bool:
    print("F: the trader reports what its positions file still holds.")
    session.start("bot-six")
    store = PositionStore(Path("f.json"))
    buy = TradeResult(success=True, price=1.0, amount=1.0, tx_signature="b")
    held, pending, sold, cleared = _coin(), _coin(), _coin(), _coin()
    now = datetime(2026, 1, 1)
    store.add(held, buy, now)
    store.add(pending, buy, now, pending=PendingBuy())
    store.add(sold, buy, now)
    store.mark_sold(sold.mint)
    store.add(cleared, buy, now, pending=PendingBuy())
    store.mark_sold(cleared.mint)
    trader = object.__new__(UniversalTrader)
    trader.positions = SimpleNamespace(store=store)
    trader._report_session()  # noqa: SLF001
    row = json.loads(Path("trades/sessions.log").read_text().splitlines()[-1])
    problems = []
    if (row["bot"], row["positions_held"], row["buys_pending"]) != ("bot-six", 1, 1):
        problems.append(f"reported {row}")
    return _report(problems)


def main() -> int:
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            results = [
                check_a_rows_name_their_bot(),
                check_b_totals(),
                check_c_exits(),
                check_d_closes(),
                check_e_report(),
                check_f_trader_reports_what_is_left(),
                check_g_untraded_fees(),
            ]
        finally:
            os.chdir(cwd)
    for ok in results:
        print("  PASS" if ok else "  FAIL")
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
