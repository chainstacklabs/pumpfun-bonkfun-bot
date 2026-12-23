"""Monitors Solana for new Pump AMM markets via WebSocket.
Every trade in an existing market notifies too, so each unseen one is checked against its creator's history and only
a market created moments ago is printed. Parses market account data (e.g., mints, token accounts, creator) and excludes
user-created markets. May also detect non-migration-based markets (if they created by a program).

Usage:
    uv run cookbook/pumpfun/graduation/pumpfun_listen_migrations_programsubscribe.py

Note: this method consumes HUGE AMOUNT OF MESSAGES from a WebSocket.
"""

import asyncio
import base64
import json
import os
import struct
import time

import aiohttp
import base58
import websockets
from dotenv import load_dotenv
from solders.pubkey import Pubkey

load_dotenv()

WSS_ENDPOINT = os.environ.get("SOLANA_NODE_WSS_ENDPOINT")

# Solana's blockSubscribe (and a busy logsSubscribe) sends frames well past
# websockets' 1 MiB default, which kills the connection with a 1009 close
# instead of delivering the message. Same value the bot's own listeners use.
WEBSOCKET_MAX_MESSAGE_BYTES = 32 * 1024 * 1024
RPC_ENDPOINT = os.environ.get("SOLANA_NODE_RPC_ENDPOINT")
PUMP_AMM_PROGRAM_ID = Pubkey.from_string("pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA")

# Old pools notify on every trade, so each unseen one is looked up once. Its age is
# read off its creator, the coin's own pool authority, which no trade names: a new
# pool itself can collect hundreds of transactions within seconds.
AGE_CHECK_SIGNATURES = 1000
NEW_POOL_MAX_AGE_SECONDS = 60
MAX_CONCURRENT_AGE_CHECKS = 10
AGE_CHECK_ATTEMPTS = 3
AGE_CHECK_RETRY_SECONDS = 1
MARKET_DISCRIMINATOR = base58.b58encode(b"\xf1\x9am\x04\x11\xb1m\xbc").decode()
QUOTE_MINT_SOL = base58.b58encode(
    bytes(Pubkey.from_string("So11111111111111111111111111111111111111112"))
).decode()


async def is_new_pool(
    session: aiohttp.ClientSession, creator: str, seen: float
) -> bool:
    """Whether a pool was created moments before `seen`, from its creator's history.

    A creator the RPC node has no landed transaction for yet counts as new: the
    notification arrives at `processed`, ahead of the history.

    Raises:
        RuntimeError: If the RPC node returns an error
    """
    options = {"limit": AGE_CHECK_SIGNATURES, "commitment": "confirmed"}
    while True:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getSignaturesForAddress",
            "params": [creator, options],
        }
        async with session.post(RPC_ENDPOINT, json=body) as response:
            reply = await response.json()
        if "result" not in reply:
            raise RuntimeError(f"getSignaturesForAddress failed: {reply.get('error')}")
        page = reply["result"]
        # Failed attempts to migrate can come before the one that created the pool.
        if any(
            entry.get("err") is None
            and entry.get("blockTime")
            and entry["blockTime"] < seen - NEW_POOL_MAX_AGE_SECONDS
            for entry in page
        ):
            return False
        if len(page) < AGE_CHECK_SIGNATURES:
            return True
        # Later calls can fill a page: they succeed without creating a pool.
        options = {**options, "before": page[-1]["signature"]}


def parse_market_account_data(data):
    """Parse Pool account data according to pump_swap_idl.json structure.

    Total 11 fields including the new is_mayhem_mode field added with mayhem update.
    """
    parsed_data = {}
    offset = 8  # Discriminator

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
    ]

    try:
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
            elif field_type == "u16":
                value = struct.unpack("<H", data[offset : offset + 2])[0]
                parsed_data[field_name] = value
                offset += 2
            elif field_type == "u8":
                value = data[offset]
                parsed_data[field_name] = value
                offset += 1
            elif field_type == "bool":
                value = bool(data[offset])
                parsed_data[field_name] = value
                offset += 1
    except Exception as e:
        print(f"[ERROR] Failed to parse market data: {e}")

    return parsed_data


async def report_if_new(
    session: aiohttp.ClientSession,
    checks: asyncio.Semaphore,
    known_pubkeys: set[str],
    pubkey: str,
    slot: int,
    seen: float,
    parsed: dict,
) -> None:
    """Print a pool seen for the first time, unless it is an old one trading."""
    for attempt in range(1, AGE_CHECK_ATTEMPTS + 1):
        try:
            async with checks:
                is_new = await is_new_pool(session, parsed["creator"], seen)
            break
        except Exception as e:
            if attempt == AGE_CHECK_ATTEMPTS:
                # Forget it, so its next notification is checked again.
                known_pubkeys.discard(pubkey)
                print(
                    f"[ERROR] Could not check the age of {pubkey}: {type(e).__name__}"
                )
                return
        await asyncio.sleep(AGE_CHECK_RETRY_SECONDS)
    if not is_new:
        return
    print("\n[INFO] New market account detected:")
    print(f"  pubkey: {pubkey}")
    print(f"  slot: {slot}")
    for k, v in parsed.items():
        print(f"  {k}: {v}")


async def listen_new_markets():
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15)
    ) as session:
        await _listen(session)


async def _listen(session: aiohttp.ClientSession) -> None:
    known_pubkeys: set[str] = set()
    # Kept when a check fails, so a later one still measures from the first sight.
    first_seen: dict[str, float] = {}
    checks = asyncio.Semaphore(MAX_CONCURRENT_AGE_CHECKS)
    # asyncio keeps only weak references to tasks; hold them until they finish.
    tasks: set[asyncio.Task] = set()

    while True:
        try:
            print("[INFO] Connecting to WebSocket...")
            async with websockets.connect(
                WSS_ENDPOINT, max_size=WEBSOCKET_MAX_MESSAGE_BYTES
            ) as ws:
                sub_msg = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "programSubscribe",
                        "params": [
                            str(PUMP_AMM_PROGRAM_ID),
                            {
                                "commitment": "processed",
                                "encoding": "base64",
                                "filters": [
                                    {
                                        "memcmp": {
                                            "offset": 0,
                                            "bytes": MARKET_DISCRIMINATOR,
                                        }
                                    },
                                    {"memcmp": {"offset": 75, "bytes": QUOTE_MINT_SOL}},
                                ],
                            },
                        ],
                    }
                )
                await ws.send(sub_msg)
                print(f"[INFO] Subscribed to: {PUMP_AMM_PROGRAM_ID}")

                while True:
                    msg = await ws.recv()
                    data = json.loads(msg)

                    if "method" in data and data["method"] == "programNotification":
                        message_value = data["params"]["result"]["value"]
                        pubkey = message_value["pubkey"]
                        raw_account_data = message_value["account"].get("data", [None])[
                            0
                        ]
                        slot = data["params"]["result"]["context"]["slot"]

                        if pubkey in known_pubkeys:
                            continue
                        known_pubkeys.add(pubkey)
                        seen = first_seen.setdefault(pubkey, time.time())

                        if not raw_account_data:
                            print("[ERROR] Account data is empty")
                            continue

                        try:
                            account_data = base64.b64decode(raw_account_data)
                            parsed = parse_market_account_data(account_data)

                            if Pubkey.from_string(
                                parsed.get("creator", "")
                            ).is_on_curve():
                                continue  # skip user-created pool

                            task = asyncio.create_task(
                                report_if_new(
                                    session,
                                    checks,
                                    known_pubkeys,
                                    pubkey,
                                    slot,
                                    seen,
                                    parsed,
                                )
                            )
                            tasks.add(task)
                            task.add_done_callback(tasks.discard)
                        except Exception as e:
                            print(f"[ERROR] Failed to decode account: {e}")

        except Exception as e:
            print(f"[ERROR] Connection error: {e}")
            print("[INFO] Reconnecting in 5 seconds...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(listen_new_markets())
