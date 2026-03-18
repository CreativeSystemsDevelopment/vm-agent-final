"""
One-time backfill: wipe old low-quality memories, then replay all session turns
through the apcms:turns stream so the sidecar re-processes them with the new
Gen-Mem prompt (no cap, fact-extraction mode).

Usage: python backfill_memories.py [--no-wipe]
  --no-wipe  Skip wiping existing memories (add to existing)
"""

import asyncio
import json
import re
import sys
import time
import uuid

from html.parser import HTMLParser
from redis.asyncio import Redis


SESSIONS_FILE = "data/chat_sessions.json"
REDIS_URL = "redis://127.0.0.1:6380/0"
TURNS_STREAM = "apcms:turns"
RPC_STREAM = "apcms:rpc"

# Delay between publishing turns so the sidecar isn't overwhelmed
TURN_DELAY = 2.0


class HTMLStripper(HTMLParser):
    """Strip HTML tags, return plain text."""
    def __init__(self):
        super().__init__()
        self._parts = []
    def handle_data(self, data):
        self._parts.append(data)
    def get_text(self):
        return "".join(self._parts).strip()


def strip_html(html: str) -> str:
    s = HTMLStripper()
    s.feed(html or "")
    return s.get_text()


async def wipe_memories(redis: Redis) -> None:
    """Send memory_delete_all RPC to sidecar and wait for confirmation."""
    reply_key = f"rpc:reply:{uuid.uuid4()}"
    await redis.xadd(RPC_STREAM, {
        "action": "memory_delete_all",
        "reply_key": reply_key,
    })
    result = await redis.blpop(reply_key, timeout=15)
    if result:
        data = json.loads(result[1])
        if data.get("ok"):
            print("Wiped all existing memories")
        else:
            print(f"Wipe failed: {data.get('error')}")
            sys.exit(1)
    else:
        print("No response from sidecar for wipe — is apcms.service running?")
        sys.exit(1)


async def get_memory_count(redis: Redis) -> int:
    reply_key = f"rpc:reply:{uuid.uuid4()}"
    await redis.xadd(RPC_STREAM, {
        "action": "memory_list",
        "reply_key": reply_key,
        "limit": "1",
    })
    result = await redis.blpop(reply_key, timeout=10)
    if result:
        data = json.loads(result[1])
        # The count from get_all with limit=1 won't give total, check via status
        memories = data.get("memories", [])
        return len(memories)
    return -1


async def main():
    no_wipe = "--no-wipe" in sys.argv

    with open(SESSIONS_FILE) as f:
        data = json.load(f)
    sessions = data.get("sessions", [])

    # Collect all turns across all sessions
    all_turns = []
    for sess in sessions:
        sid = sess["id"]
        turns = sess.get("turns", [])
        for i, turn in enumerate(turns):
            user_text = (turn.get("userText") or "").strip()
            agent_html = turn.get("agentHtml") or ""
            assistant_text = strip_html(agent_html)
            if not user_text and not assistant_text:
                continue
            all_turns.append({
                "conversation_id": sid,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "turn_id": str(i + 1),
                "turn_index": i,
                "session_title": sess.get("title", "Untitled"),
            })

    print(f"Found {len(sessions)} sessions with {len(all_turns)} non-empty turns")

    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    await redis.ping()

    if not no_wipe:
        print("Wiping existing memories before backfill...")
        await wipe_memories(redis)
        await asyncio.sleep(2)

    print(f"Publishing {len(all_turns)} turns to {TURNS_STREAM}...")
    for i, turn in enumerate(all_turns):
        await redis.xadd(
            TURNS_STREAM,
            {
                "conversation_id": turn["conversation_id"],
                "user_text": turn["user_text"],
                "assistant_text": turn["assistant_text"],
                "turn_id": turn["turn_id"],
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            },
            maxlen=10000,
            approximate=True,
        )
        sess_title = turn["session_title"][:40]
        print(f"  [{i+1}/{len(all_turns)}] Session '{sess_title}' turn {turn['turn_id']}")
        await asyncio.sleep(TURN_DELAY)

    print(f"\nAll {len(all_turns)} turns published. The sidecar will process them over the next few minutes.")
    print("Monitor with: sudo journalctl -u apcms.service -f | grep 'Stored memory'")
    await redis.aclose()


if __name__ == "__main__":
    asyncio.run(main())
