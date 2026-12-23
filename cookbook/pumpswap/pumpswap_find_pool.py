"""This module provides functionality to:
1. Find a coin's PumpSwap pool, and others opened against its mint
2. Fetch and parse market data (including pool addresses) from Pump AMM program accounts

Usage:
    uv run cookbook/pumpswap/pumpswap_find_pool.py <MINT>
"""

import argparse
import asyncio
import os
import struct

import base58
from dotenv import load_dotenv
from solana.rpc.async_api import AsyncClient
from solana.rpc.core import MemcmpOpts, RPCException
from solders.pubkey import Pubkey

load_dotenv()

RPC_ENDPOINT = os.environ.get("SOLANA_NODE_RPC_ENDPOINT")
PUMP_AMM_PROGRAM_ID = Pubkey.from_string("pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA")

PUMP_PROGRAM_ID = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
SOL = Pubkey.from_string("So11111111111111111111111111111111111111112")

# Pool.base_mint, discriminator included.
BASE_MINT_OFFSET = 43
# BondingCurve.quote_mint, discriminator included. SOL-paired coins leave it all
# zeros, and curves from before other quotes existed are too short to hold it.
CURVE_QUOTE_MINT_OFFSET = 83


async def get_canonical_pool(base_mint: Pubkey) -> Pubkey | None:
    """Derive the pool a pump.fun coin graduated into, or None if it has none.

    Migration creates it at index 0 under a PDA of the coin, so the mint and the
    curve's quote mint give its address without searching the program.
    """
    curve = Pubkey.find_program_address(
        [b"bonding-curve", bytes(base_mint)], PUMP_PROGRAM_ID
    )[0]
    pool_authority = Pubkey.find_program_address(
        [b"pool-authority", bytes(base_mint)], PUMP_PROGRAM_ID
    )[0]
    async with AsyncClient(RPC_ENDPOINT, timeout=120) as client:
        quote_mint = SOL
        curve_info = (await client.get_account_info(curve)).value
        if curve_info is not None:
            end = CURVE_QUOTE_MINT_OFFSET + 32
            raw = bytes(curve_info.data)[CURVE_QUOTE_MINT_OFFSET:end]
            if len(raw) == 32 and any(raw):  # noqa: PLR2004 - a pubkey's length
                quote_mint = Pubkey.from_bytes(raw)
        pool = Pubkey.find_program_address(
            [
                b"pool",
                struct.pack("<H", 0),
                bytes(pool_authority),
                bytes(base_mint),
                bytes(quote_mint),
            ],
            PUMP_AMM_PROGRAM_ID,
        )[0]
        exists = (await client.get_account_info(pool)).value is not None
    return pool if exists else None


async def get_other_pools(
    base_mint: Pubkey, canonical: Pubkey | None
) -> list[Pubkey] | None:
    """Find the pools anyone else opened against this mint.

    Only a program scan finds them, and many RPC nodes refuse one on a program
    as large as PumpSwap.

    Returns:
        The pools, or None if the RPC node refused the scan
    """
    async with AsyncClient(RPC_ENDPOINT, timeout=120) as client:
        try:
            response = await client.get_program_accounts(
                PUMP_AMM_PROGRAM_ID,
                encoding="base64",
                # MemcmpOpts takes the bytes base58-encoded, as a Pubkey's str is.
                filters=[MemcmpOpts(offset=BASE_MINT_OFFSET, bytes=str(base_mint))],
            )
        except RPCException:
            return None
    return [a.pubkey for a in response.value if a.pubkey != canonical]


# Same offset in SPL Token and Token-2022: extensions are appended after it.
_MINT_DECIMALS_OFFSET = 44


async def read_mint_decimals(mint: Pubkey) -> int:
    """Read a mint's decimals from chain.

    pump-amm pools do not all quote in SOL, so only the pool's own quote mint
    says what power of ten its reserves are in.

    Raises:
        ValueError: If the mint is missing or too short to be a mint
    """
    async with AsyncClient(RPC_ENDPOINT, timeout=120) as client:
        response = await client.get_account_info(mint, encoding="base64")
    if response.value is None:
        raise ValueError(f"Mint {mint} does not exist on chain")
    data = bytes(response.value.data)
    if len(data) <= _MINT_DECIMALS_OFFSET:
        raise ValueError(f"Account {mint} is too short to be a mint")
    return data[_MINT_DECIMALS_OFFSET]


async def get_market_data(market_address: Pubkey):
    async with AsyncClient(RPC_ENDPOINT, timeout=120) as client:
        response = await client.get_account_info(market_address, encoding="base64")
        data = response.value.data
        parsed_data = {}

        offset = 8
        # Fields end at 261; live pool accounts are 301 bytes with trailing padding.
        # virtual_quote_reserves is an i128, not a u64 — reading only 8 bytes happens
        # to work while the high half is zero, and silently breaks when it isn't.
        fields = [
            ("pool_bump", "u8"),
            ("index", "u16"),
            ("creator", "pubkey"),
            ("base_mint", "pubkey"),
            ("quote_mint", "pubkey"),
            ("lp_mint", "pubkey"),
            ("pool_base_token_account", "pubkey"),
            ("pool_quote_token_account", "pubkey"),
            ("lp_supply", "u64"),
            ("coin_creator", "pubkey"),
            ("is_mayhem_mode", "bool"),
            ("is_cashback_coin", "bool"),
            ("virtual_quote_reserves", "i128"),
        ]

        for field_name, field_type in fields:
            if field_type == "pubkey":
                value = data[offset : offset + 32]
                parsed_data[field_name] = base58.b58encode(value).decode("utf-8")
                offset += 32
            elif field_type in {"u64", "i64"}:
                value = (
                    struct.unpack("<Q", data[offset : offset + 8])[0]
                    if field_type == "u64"
                    else struct.unpack("<q", data[offset : offset + 8])[0]
                )
                parsed_data[field_name] = value
                offset += 8
            elif field_type == "i128":
                if len(data) < offset + 16:
                    parsed_data[field_name] = 0
                    continue
                parsed_data[field_name] = int.from_bytes(
                    data[offset : offset + 16], "little", signed=True
                )
                offset += 16
            elif field_type == "u16":
                value = struct.unpack("<H", data[offset : offset + 2])[0]
                parsed_data[field_name] = value
                offset += 2
            elif field_type == "u8":
                value = data[offset]
                parsed_data[field_name] = value
                offset += 1
            elif field_type == "bool":
                parsed_data[field_name] = (
                    bool(data[offset]) if len(data) > offset else False
                )
                offset += 1

        return parsed_data


def print_other_pools(others: list[Pubkey] | None) -> None:
    """Print the pools that carry the coin's mint but were not made by graduation."""
    if others is None:
        print("\nThe RPC node refused to search for other pools with this mint.")
    elif others:
        print(
            f"\n{len(others)} further pool(s) carry this base mint and are not "
            "canonical. Trading one means passing --pool to the buy/sell scripts:"
        )
        for pool in others:
            print(f"  {pool}")


async def show_pool(token_mint: Pubkey) -> None:
    """Find and print one coin's PumpSwap pool.

    Args:
        token_mint: The coin whose pool to look up
    """
    market_address = await get_canonical_pool(token_mint)
    others = await get_other_pools(token_mint, market_address)
    if market_address is None:
        print(
            f"No canonical pool for {token_mint}: it has not graduated off its "
            "bonding curve.\nTrade it with cookbook/pumpfun/trade/pumpfun_buy_token.py."
        )
        print_other_pools(others)
        return

    print(market_address)
    market_data = await get_market_data(market_address)
    for key, value in market_data.items():
        print(f"  {key}: {value}")
    print_other_pools(others)

    # Quote against effective reserves: the vault balance plus the signed
    # virtual_quote_reserves. It is positive on a boosted pool and negative while
    # trade fees wait in the vault for a sweep, so the raw vault balance
    # mis-prices either way.
    virtual = market_data.get("virtual_quote_reserves", 0)
    if virtual:
        quote_mint = Pubkey.from_string(market_data["quote_mint"])
        quote_decimals = await read_mint_decimals(quote_mint)
        print(
            f"\nNote: this pool carries {virtual / 10**quote_decimals:.9f} "
            f"of virtual quote reserves ({quote_mint}, {quote_decimals} decimals). "
            "Add them to pool_quote_token_account.amount before quoting."
        )


def main() -> None:
    """Parse the command line and print the pool."""
    parser = argparse.ArgumentParser(description="Find a coin's PumpSwap pool")
    parser.add_argument("mint", help="The coin's mint address")
    args = parser.parse_args()

    asyncio.run(show_pool(Pubkey.from_string(args.mint)))


if __name__ == "__main__":
    main()
