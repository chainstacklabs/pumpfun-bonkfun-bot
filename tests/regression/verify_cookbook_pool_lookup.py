"""Verify the cookbook finds PumpSwap pools and new coins without a program scan.

The PumpSwap scripts looked a coin's pool up with `getProgramAccounts`, and the
pool-account migration listeners loaded every existing pool the same way. RPC
nodes refuse that scan on a program as large as PumpSwap: the scripts stopped
with an error, and the listeners read the refusal as "no pools". The listeners
also filtered on an exact account size that new pools no longer have, so they
connected, printed nothing and reported no migration.

Offline machine checks, no network and no funds moved:

  A. Buy, sell and find_pool give the address of a real pool for a SOL-paired
     coin and for a USDC-paired one, from a client that refuses
     `getProgramAccounts`, and report a coin with no pool.
  B. The listeners subscribe with no `dataSize` filter.
  C. A pool's age is asked of its creator, not the pool, whose history a busy
     launch floods. One with no history yet, or whose first landed transaction
     is recent, is new, however late the check runs and however many attempts
     failed before. An old one is not, even behind full pages of later calls,
     which succeed without creating a pool. An RPC error is raised rather than
     read as either.
  D. The logs listeners report a transaction once, never one that reverted, and
     never the all-zero signature; a revert does not hide a later success.
  E. The comparison tool retries a failed age check, shares one answer between
     providers, and asks again after every attempt failed.
  F. A pool whose age check failed is not lost: the cookbook listener retries on
     its own, and both listeners check it again on its next notification, from
     the time it was first seen. The comparison names a detection it could not
     check in its summary.

Usage:
    uv run tests/regression/verify_cookbook_pool_lookup.py
"""

import asyncio
import base64
import contextlib
import importlib.util
import io
import itertools
import json
import os
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "cookbook" / "solana"))

from collections import OrderedDict  # noqa: E402

from _fakes import _logs_from_fixture  # noqa: E402
from solana.rpc.core import RPCException  # noqa: E402
from solders.keypair import Keypair  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402
from solders.signature import Signature  # noqa: E402

# The trade scripts read a key when imported; none is used here.
os.environ["SOLANA_PRIVATE_KEY"] = str(Keypair.from_seed(bytes(32)))

COOKBOOK = PROJECT_ROOT / "cookbook"
GRADUATION = COOKBOOK / "pumpfun" / "graduation"
POOL_LISTENERS = (
    GRADUATION / "pumpfun_listen_migrations_programsubscribe.py",
    PROJECT_ROOT / "tools" / "compare_migration_listeners.py",
)
LOGS_LISTENERS = (
    GRADUATION / "pumpfun_listen_migrations_logsubscribe.py",
    COOKBOOK / "pumpfun" / "listen" / "pumpfun_listen_tokens_logsubscribe.py",
)

# (mint, the curve's quote mint, pool), as they are on mainnet.
POOLS = (
    (
        "9Dhqtqn6CbMobNBcEZVDD6MUNJjsxdx4RNrtKWAUSoLC",
        None,
        "3EEzxPgc5z3Ezx1YmqmxYEko96hohke8DXpNQAq9qnTC",
    ),
    (
        "8wxkvAfEns76yBzu4MnbV7VnXWjg3iDPA9uwAQ6cpump",
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "Ak7hDCxDSocD2ZgJBCa1ZwLcuDQz5F6n747a7rQtpXE3",
    ),
)
CURVE_QUOTE_OFFSET = 83


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


class _RefusingClient:
    """Serves accounts by address and refuses a program scan, as RPC nodes do."""

    def __init__(self, accounts: dict[str, bytes]) -> None:
        self.accounts = accounts

    async def __aenter__(self) -> "_RefusingClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def get_account_info(self, key: Pubkey, **_kwargs: object) -> SimpleNamespace:
        data = self.accounts.get(str(key))
        return SimpleNamespace(value=data and SimpleNamespace(data=data))

    async def get_program_accounts(self, *_args: object, **_kwargs: object) -> None:
        raise RPCException("Too many accounts requested")  # noqa: TRY003


def _chain(mint: Pubkey, quote: str | None, pool: str) -> dict[str, bytes]:
    curve = Pubkey.find_program_address(
        [b"bonding-curve", bytes(mint)],
        Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"),
    )[0]
    quote_bytes = bytes(Pubkey.from_string(quote)) if quote else bytes(32)
    return {str(curve): bytes(CURVE_QUOTE_OFFSET) + quote_bytes, pool: b"pool"}


async def check_a_pool_is_derived() -> bool:
    ok = True
    finder = _load(COOKBOOK / "pumpswap" / "pumpswap_find_pool.py")
    traders = [
        _load(COOKBOOK / "pumpswap" / f"pumpswap_{side}_token.py")
        for side in ("buy", "sell")
    ]
    for mint_text, quote, pool in POOLS:
        mint = Pubkey.from_string(mint_text)
        client = _RefusingClient(_chain(mint, quote, pool))
        finder.AsyncClient = lambda *_a, c=client, **_k: c
        ok &= str(await finder.get_canonical_pool(mint)) == pool
        ok &= await finder.get_other_pools(mint, None) is None
        for module in traders:
            found = await module.get_market_address_by_base_mint(
                client, mint, module.PUMP_AMM_PROGRAM_ID
            )
            ok &= str(found) == pool

    empty = _RefusingClient({})
    finder.AsyncClient = lambda *_a, **_k: empty
    ok &= await finder.get_canonical_pool(mint) is None
    for module in traders:
        try:
            await module.get_market_address_by_base_mint(
                empty, mint, module.PUMP_AMM_PROGRAM_ID
            )
            ok = False
        except ValueError:
            pass
    return ok


def check_b_no_account_size_filter() -> bool:
    return all('"dataSize"' not in path.read_text() for path in POOL_LISTENERS)


class _Session:
    """An aiohttp session serving one address's history in pages, or an error."""

    def __init__(self, history: list[dict], error: dict | None = None) -> None:
        self.history = [{**e, "signature": str(i)} for i, e in enumerate(history)]
        self.error = error
        self.reply: dict = {}
        self.asked: set[str] = set()

    def post(self, _url: str | None, json: dict) -> "_Session":
        address, options = json["params"]
        self.asked.add(address)
        start = int(options["before"]) + 1 if "before" in options else 0
        page = self.history[start : start + options["limit"]]
        self.reply = {"error": self.error} if self.error else {"result": page}
        return self

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def json(self) -> dict:
        return self.reply


async def check_c_new_pools_by_history() -> bool:
    now = int(time.time())
    ok = True
    for path in POOL_LISTENERS:
        module = _load(path)
        full = module.AGE_CHECK_SIGNATURES
        # The cookbook listener takes when the pool was seen and allows it a
        # minute; the comparison takes the time its run started.
        allowed = getattr(module, "NEW_POOL_MAX_AGE_SECONDS", 0)
        fresh, failed = {"blockTime": now}, {"blockTime": now, "err": {}}
        old = {"blockTime": now - 86_400}
        cases = (
            ([], now, True),
            ([fresh, {"blockTime": now - 5}], now, True),
            ([{"blockTime": now - 600}], now - 599, True),
            ([fresh, {"blockTime": now - 90, "err": {}}], now, True),
            ([{"blockTime": now - 61}], now, False),
            ([fresh, old], now, False),
            ([fresh, *[failed] * (full - 1)], now, True),
            ([old, {"blockTime": None}], now, False),
            ([failed] * full, now, True),
            ([*[failed] * full, fresh], now, True),
            ([*[failed] * full, old], now, False),
            ([*[fresh] * full, old], now, False),
            ([*[fresh] * full * 2, old], now, False),
        )
        for history, seen, expected in cases:
            session = _Session(history)
            since = seen if allowed else seen - 60
            ok &= await module.is_new_pool(session, "creator", since) is expected
            ok &= session.asked == {"creator"}
        try:
            await module.is_new_pool(_Session([], {"code": 429}), "creator", now)
            ok = False
        except RuntimeError:
            pass
    return ok


class _Socket:
    """A websocket that serves scripted frames, then cancels its reader."""

    def __init__(self, frames: list[dict]) -> None:
        self.frames = iter([{"result": 1}, *frames])

    async def __aenter__(self) -> "_Socket":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def send(self, _message: str) -> None:
        return None

    async def recv(self) -> str:
        for _ in range(50):  # let the checks the last frame started finish
            await asyncio.sleep(0)
        for frame in self.frames:
            return json.dumps(frame)
        raise asyncio.CancelledError


def _reports(module: ModuleType, listen: str, logs: list[str]) -> list[str]:
    """The signatures a listener reports out of a scripted stream."""
    good, late = str(Signature.new_unique()), str(Signature.new_unique())
    revert = {"InstructionError": [0, {"Custom": 1}]}
    stream = (
        (late, revert),
        (good, None),
        (good, None),
        (str(Signature.default()), None),
        (late, None),
    )
    frames = [
        {
            "method": "logsNotification",
            "params": {
                "result": {"value": {"signature": sig, "err": err, "logs": logs}}
            },
        }
        for sig, err in stream
    ]
    module.websockets = SimpleNamespace(connect=lambda *_a, **_k: _Socket(frames))
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(asyncio.CancelledError):
        asyncio.run(getattr(module, listen)())
    names = {good: "good", late: "late"}
    return [
        names.get(line.split()[-1], "unsigned")
        for line in out.getvalue().splitlines()
        if line.startswith(("Signature: ", "[INFO] Transaction signature: "))
    ]


def check_d_transactions_once() -> bool:
    ok = True
    create_logs = next(
        logs
        for path in sorted((COOKBOOK / "pumpfun" / "decode").glob("raw_create*.json"))
        if (logs := _logs_from_fixture(path))
        and any("Instruction: Create" in line for line in logs)
    )
    for path, listen in zip(
        LOGS_LISTENERS, ("listen_for_migrations", "listen_for_new_tokens"), strict=True
    ):
        module = _load(path)
        ok &= _reports(module, listen, create_logs) == ["good", "late"]
        module.SEEN_SIGNATURES_LIMIT = 2
        seen: OrderedDict[str, None] = OrderedDict()
        ok &= [module.first_time(seen, s) for s in "aab"] == [True, False, True]
        ok &= not module.first_time(seen, str(Signature.default()))
        module.first_time(seen, "c")
        ok &= list(seen) == ["b", "c"]
    return ok


async def check_e_failed_age_checks_are_retried() -> bool:
    module = _load(POOL_LISTENERS[1])
    module.AGE_CHECK_RETRY_SECONDS = 0
    outcomes: list[bool | None] = []
    calls = 0

    async def scripted(*_args: object) -> bool:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        outcome = outcomes.pop(0)
        if outcome is None:
            raise RuntimeError
        return outcome

    module.is_new_pool = scripted
    ages = module.PoolAges(None, 0)
    outcomes[:] = [None, True]
    answers = await asyncio.gather(ages.is_new("a"), ages.is_new("a"))
    ok = answers == [True, True] and calls == 2  # noqa: PLR2004 - one retry
    outcomes[:] = [None] * module.AGE_CHECK_ATTEMPTS
    try:
        await ages.is_new("b")
        ok = False
    except RuntimeError:
        pass
    outcomes[:] = [True]
    return ok and await ages.is_new("b")


def _pool_frame(pubkey: str, base_mint: Pubkey) -> dict:
    """A programSubscribe notification for a pool a program created."""
    creator = Pubkey.find_program_address([b"pool-authority"], base_mint)[0]
    keys = (creator, base_mint, *[Pubkey.default()] * 5)
    data = bytes(11) + b"".join(map(bytes, keys)) + bytes(42)
    account = {"data": [base64.b64encode(data).decode(), "base64"]}
    value = {"pubkey": pubkey, "account": account}
    return {
        "method": "programNotification",
        "params": {"result": {"context": {"slot": 1}, "value": value}},
    }


async def _run_pool_listener(
    module: ModuleType, listen: str, args: tuple, failures: int, notifications: int
) -> tuple[list[float], str]:
    """Feed a listener one pool whose first `failures` age checks fail.

    Returns:
        The time given to each check that the cookbook made, and the output
    """
    times: list[float] = []

    async def scripted(_session: object, _creator: str, since: float) -> bool:
        times.append(since)
        if len(times) <= failures:
            raise RuntimeError
        return True

    clock = itertools.count(1000)
    frames = [_pool_frame("pool", Pubkey.from_string(POOLS[0][0]))] * notifications
    module.is_new_pool = scripted
    module.AGE_CHECK_RETRY_SECONDS = 0
    module.time = SimpleNamespace(time=lambda: next(clock))
    module.websockets = SimpleNamespace(
        connect=lambda *_a, **_k: _Socket(frames),
        ConnectionClosed=ConnectionError,
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(asyncio.CancelledError):
        await getattr(module, listen)(*args)
    return times, out.getvalue()


async def check_f_a_failed_check_loses_no_pool() -> bool:
    mint = POOLS[0][0]
    ok = True
    # (failed checks, notifications, whether the pool is reported)
    for failures, notifications, reported in (
        (2, 1, True),
        (3, 1, False),
        (3, 2, True),
    ):
        module = _load(POOL_LISTENERS[0])
        times, out = await _run_pool_listener(
            module, "_listen", (None,), failures, notifications
        )
        ok &= out.count("New market account detected") == int(reported)
        ok &= len(set(times)) == 1

        module = _load(POOL_LISTENERS[1])
        tracker = module.DetectionTracker()
        ages = module.PoolAges(None, 0)
        await _run_pool_listener(
            module,
            "listen_for_markets",
            ("", "provider", tracker, ages),
            failures,
            notifications,
        )
        # The scripted clock starts at 1000, when the first frame arrives.
        ok &= tracker.markets == ({mint: {"provider": 1000}} if reported else {})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tracker.print_summary()
        ok &= (f"{mint} (provider)" in out.getvalue()) is not reported
    return ok


def main() -> None:
    results = {
        "A: pools derived without a program scan": asyncio.run(
            check_a_pool_is_derived()
        ),
        "B: no account size filter": check_b_no_account_size_filter(),
        "C: new pools told by their history": asyncio.run(
            check_c_new_pools_by_history()
        ),
        "D: each transaction once, no reverted or unsigned one": check_d_transactions_once(),
        "E: failed age checks are retried": asyncio.run(
            check_e_failed_age_checks_are_retried()
        ),
        "F: a failed age check loses no pool": asyncio.run(
            check_f_a_failed_check_loses_no_pool()
        ),
    }
    for name, passed in results.items():
        print(f"{'PASS' if passed else 'FAIL'} {name}")
    print(f"\n{sum(results.values())}/{len(results)} checks passed")
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    main()
