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
  C. A pool with no history yet, or a short one that just began, is new; one
     with a full page of history, or an old one, is not; an RPC error is raised
     rather than read as either.
  D. The logs listeners take a signature once, and never the all-zero one.

Usage:
    uv run tests/regression/verify_cookbook_pool_lookup.py
"""

import asyncio
import importlib.util
import os
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "cookbook" / "solana"))

from collections import OrderedDict  # noqa: E402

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
    """An aiohttp session whose every POST returns one JSON reply."""

    def __init__(self, reply: dict) -> None:
        self.reply = reply

    def post(self, *_args: object, **_kwargs: object) -> "_Session":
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
        cases = (
            ([], True),
            ([{"blockTime": now}, {"blockTime": now - 5}], True),
            ([{"blockTime": now}, {"blockTime": now - 86_400}], False),
            ([{"blockTime": now}] * full, False),
        )
        for history, expected in cases:
            session = _Session({"result": history})
            ok &= await module.is_new_pool(session, "pool") is expected
        try:
            await module.is_new_pool(_Session({"error": {"code": 429}}), "pool")
            ok = False
        except RuntimeError:
            pass
    return ok


def check_d_transactions_once() -> bool:
    ok = True
    for path in LOGS_LISTENERS:
        module = _load(path)
        module.SEEN_SIGNATURES_LIMIT = 2
        seen: OrderedDict[str, None] = OrderedDict()
        ok &= [module.first_time(seen, s) for s in "aab"] == [True, False, True]
        ok &= not module.first_time(seen, str(Signature.default()))
        module.first_time(seen, "c")
        ok &= list(seen) == ["b", "c"]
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
        "D: each transaction once, the all-zero signature never": check_d_transactions_once(),
    }
    for name, passed in results.items():
        print(f"{'PASS' if passed else 'FAIL'} {name}")
    print(f"\n{sum(results.values())}/{len(results)} checks passed")
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    main()
