"""
APCMS Timeline Observer
========================
Standalone service that reads memories chronologically and synthesizes
narrative observations — the "bigger picture" arc of conversations.

Dual storage:
1. **Qdrant** (via Mem0 through sidecar RPC) — observations are semantically
   searchable and appear during recall alongside individual facts.
2. **SQLite** — sequential table for the animated timeline UI component.

The observer:
- On startup, reads the last observation's end_time as its bookmark.
- Queries all memories after that timestamp via sidecar RPC, sorted by created_at.
- Feeds them to the LLM in natural batches, asking it to identify narrative arcs.
- Stores each observation with start/end timestamps and source memory IDs.
- Sleeps and repeats.

Run: python apcms_timeline.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from redis.asyncio import Redis

logging.basicConfig(
    level=getattr(logging, os.environ.get("APCMS_TIMELINE_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("apcms.timeline")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "timeline.sqlite"

# ─── Config ──────────────────────────────────────────────────────────────────

REDIS_URL = os.environ.get("APCMS_REDIS_URL", "redis://127.0.0.1:6380/0")
RPC_STREAM = "apcms:rpc"

# How often to check for new unprocessed memories
POLL_INTERVAL = 120  # seconds

# Minimum memories before attempting synthesis
MIN_MEMORIES_FOR_OBSERVATION = 3

# LLM config — read from apcms_config.json
def _load_llm_config() -> dict[str, Any]:
    config_path = DATA_DIR / "apcms_config.json"
    if config_path.exists():
        with open(config_path) as f:
            cfg = json.load(f)
        return cfg
    return {}


# ─── Timeline SQLite ────────────────────────────────────────────────────────

def _init_db() -> sqlite3.Connection:
    """Create the timeline table if it doesn't exist."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS timeline_observations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            observation TEXT    NOT NULL,
            start_time  TEXT    NOT NULL,
            end_time    TEXT    NOT NULL,
            memory_ids  TEXT    NOT NULL,
            created_at  TEXT    NOT NULL
        )
    """)
    conn.commit()
    return conn


def _get_last_end_time(conn: sqlite3.Connection) -> str | None:
    """Return the end_time of the most recent observation, or None."""
    row = conn.execute(
        "SELECT end_time FROM timeline_observations ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def _get_last_observations(conn: sqlite3.Connection, n: int = 3) -> list[str]:
    """Return the last N observations as text, oldest first."""
    rows = conn.execute(
        "SELECT observation FROM timeline_observations ORDER BY id DESC LIMIT ?",
        (n,)
    ).fetchall()
    return [r[0] for r in reversed(rows)]


def _insert_observation(
    conn: sqlite3.Connection,
    observation: str,
    start_time: str,
    end_time: str,
    memory_ids: list[str],
) -> int:
    """Insert an observation and return its row id."""
    now = datetime.now(tz=__import__('datetime').timezone.utc).isoformat()
    cursor = conn.execute(
        """INSERT INTO timeline_observations
           (observation, start_time, end_time, memory_ids, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (observation, start_time, end_time, json.dumps(memory_ids), now),
    )
    conn.commit()
    return cursor.lastrowid


# ─── LLM Prompt ─────────────────────────────────────────────────────────────

TIMELINE_SYSTEM_PROMPT = """\
You are the narrative observer for an AI assistant's memory system.

Individual memories capture specific facts — your job is different. You read \
memories in chronological order and identify the larger narrative arcs: what \
the user is working on, how their focus shifts, what they're trying to achieve, \
and how different threads connect.

You will receive:
- Your previous observations (if any), so you have continuity
- A chronological batch of individual memories to process

Your task: identify the next coherent narrative observation from these memories. \
A narrative observation captures meaning that emerges across multiple memories — \
things like:
- "User began explaining their career trajectory at Aisin Automotive Casting, \
establishing context for why they're building Atlas"
- "Development focus shifted from data extraction to cloud platform architecture \
after a hardware failure forced a re-evaluation of local tooling"
- "User revealed a pattern: each technical challenge led to inventing a novel \
solution (fingerprint system, APCMS, circuit trace overlays) rather than using \
existing tools"

Rules:
- Each observation should be 3-5 sentences that capture a narrative arc.
- Focus on the MEANING and TRAJECTORY, not individual facts (those are already stored).
- Identify pivots, shifts in focus, connections between topics, evolving goals.
- If the memories are all on one continuous topic, synthesize the arc of that topic.
- If there's a natural break or topic shift in the memories, synthesize up to \
the break point and stop there.
- Report how many memories you consumed for this observation. You don't have to \
use all of them — stop at a natural narrative boundary.

Output strict JSON:
{
  "observation": "Your 3-5 sentence narrative observation",
  "memories_consumed": 8
}

If the memories don't yet form a coherent narrative arc (too few, too scattered, \
or all trivial), return:
{"observation": null, "memories_consumed": 0}\
"""


# ─── Service ─────────────────────────────────────────────────────────────────

class TimelineObserver:
    def __init__(self) -> None:
        self.redis: Redis | None = None
        self.db: sqlite3.Connection | None = None
        self.http_client: httpx.AsyncClient | None = None
        self.llm_base_url: str = ""
        self.llm_model: str = ""

    async def start(self) -> None:
        cfg = _load_llm_config()
        llm_cfg = cfg.get("llm", {})
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        if not api_key:
            raise RuntimeError("OPENROUTER_API_KEY not set")

        self.llm_base_url = llm_cfg.get("base_url", "https://openrouter.ai/api/v1").rstrip("/")
        self.llm_model = cfg.get("gen_mem", {}).get("model", "nvidia/llama-3.3-nemotron-super-49b-v1.5")

        self.http_client = httpx.AsyncClient(
            timeout=60.0,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

        self.redis = Redis.from_url(REDIS_URL, decode_responses=True)
        await self.redis.ping()

        self.db = _init_db()
        log.info("Timeline Observer started")

    async def stop(self) -> None:
        if self.http_client:
            await self.http_client.aclose()
        if self.redis:
            await self.redis.aclose()
        if self.db:
            self.db.close()
        log.info("Timeline Observer stopped")

    async def _fetch_all_memories(self) -> list[dict[str, Any]]:
        """Fetch all memories from the sidecar via RPC, sorted by created_at."""
        assert self.redis is not None
        import uuid
        reply_key = f"rpc:reply:{uuid.uuid4()}"
        await self.redis.xadd(RPC_STREAM, {
            "action": "memory_list",
            "reply_key": reply_key,
        })
        result = await self.redis.blpop(reply_key, timeout=15)
        if not result:
            log.warning("No response from sidecar RPC for memory_list")
            return []

        data = json.loads(result[1])
        if not data.get("ok"):
            log.error("memory_list RPC failed: %s", data.get("error"))
            return []

        memories = data.get("memories", [])

        # Sort by created_at (ISO 8601)
        def sort_key(m: dict) -> str:
            return m.get("created_at") or ""

        memories.sort(key=sort_key)
        return memories

    async def _store_observation_to_qdrant(
        self, observation: str, start_time: str, end_time: str, memory_ids: list[str]
    ) -> None:
        """Store the observation in Qdrant via sidecar RPC (as a memory)."""
        assert self.redis is not None
        # We publish to the turns stream so the sidecar's Gen-Mem processes it.
        # But that would re-extract facts from our observation text.
        # Instead, we use RPC with a direct memory_add if available,
        # or publish the observation as a turn where the "user" is the timeline.
        #
        # The simplest approach: xadd to apcms:turns with a special source marker.
        # The sidecar will run Gen-Mem on it and create memories from the observation.
        # But that defeats the purpose — we want the observation stored verbatim.
        #
        # Best approach: add a new RPC action. But that requires editing the sidecar.
        # Compromise: publish directly as a turn where both user and assistant are
        # the observation, and let Gen-Mem handle it. The observation IS the memory.
        #
        # Actually, the cleanest non-invasive approach: we write directly via the
        # same Redis pattern but as a "store this exact text" operation.
        # The sidecar already has mem0_client.add() — we just need an RPC for it.
        #
        # For now, let's add a minimal RPC action to the sidecar. This is the ONE
        # small addition to apcms_sidecar.py — a "memory_add" RPC action.
        import uuid
        reply_key = f"rpc:reply:{uuid.uuid4()}"
        await self.redis.xadd(RPC_STREAM, {
            "action": "memory_add",
            "reply_key": reply_key,
            "text": observation,
            "source": "apcms.timeline",
            "metadata_json": json.dumps({
                "application_id": "vm-agent",
                "source": "apcms.timeline",
                "type": "observation",
                "start_time": start_time,
                "end_time": end_time,
                "memory_ids": ",".join(memory_ids),
            }),
        })
        result = await self.redis.blpop(reply_key, timeout=15)
        if result:
            data = json.loads(result[1])
            if not data.get("ok"):
                log.error("memory_add RPC failed: %s", data.get("error"))
        else:
            log.warning("No response from sidecar for memory_add RPC")

    async def run_cycle(self) -> None:
        """Run one observation cycle."""
        assert self.db is not None

        all_memories = await self._fetch_all_memories()
        if not all_memories:
            log.debug("No memories available")
            return

        # Find where we left off
        last_end = _get_last_end_time(self.db)
        if last_end:
            # Filter to memories after our bookmark
            unprocessed = [
                m for m in all_memories
                if (m.get("created_at") or "") > last_end
            ]
        else:
            unprocessed = all_memories

        if len(unprocessed) < MIN_MEMORIES_FOR_OBSERVATION:
            log.debug("Only %d unprocessed memories, need %d — skipping",
                      len(unprocessed), MIN_MEMORIES_FOR_OBSERVATION)
            return

        log.info("Processing %d unprocessed memories for timeline observations", len(unprocessed))

        # Get previous observations for context continuity
        prev_observations = _get_last_observations(self.db, n=3)

        # Process in a loop — the LLM tells us how many it consumed each time
        cursor = 0
        while cursor < len(unprocessed):
            remaining = unprocessed[cursor:]
            if len(remaining) < MIN_MEMORIES_FOR_OBSERVATION:
                break

            # Cap the batch sent to the LLM — it picks a natural boundary within
            batch = remaining[:30]
            observation = await self._synthesize_observation(prev_observations, batch)
            if observation is None:
                # LLM said not enough coherent material — stop for now
                log.debug("LLM found no coherent arc in remaining %d memories", len(remaining))
                break

            obs_text = observation["observation"]
            consumed = observation["memories_consumed"]
            if consumed <= 0:
                break

            consumed_memories = remaining[:consumed]
            memory_ids = [m.get("id", "") for m in consumed_memories]
            start_time = consumed_memories[0].get("created_at", "")
            end_time = consumed_memories[-1].get("created_at", "")

            # Store to SQLite (for UI)
            row_id = _insert_observation(self.db, obs_text, start_time, end_time, memory_ids)
            log.info("Timeline observation #%d (%d memories): %s", row_id, consumed, obs_text[:120])

            # Store to Qdrant (for semantic recall)
            await self._store_observation_to_qdrant(obs_text, start_time, end_time, memory_ids)

            # Update context for next iteration
            prev_observations.append(obs_text)
            if len(prev_observations) > 3:
                prev_observations = prev_observations[-3:]

            cursor += consumed

    async def _synthesize_observation(
        self, prev_observations: list[str], memories: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Ask the LLM to identify the next narrative arc from a batch of memories."""
        assert self.http_client is not None

        # Build the user prompt
        parts = []
        if prev_observations:
            parts.append("## Your previous observations (for continuity)\n")
            for i, obs in enumerate(prev_observations, 1):
                parts.append(f"{i}. {obs}\n")
            parts.append("")

        parts.append("## Memories to process (chronological order)\n")
        for i, mem in enumerate(memories, 1):
            text = mem.get("memory", "")
            ts = mem.get("created_at", "")
            parts.append(f"{i}. [{ts}] {text}")

        user_prompt = "\n".join(parts)

        response = await self.http_client.post(
            f"{self.llm_base_url}/chat/completions",
            json={
                "model": self.llm_model,
                "messages": [
                    {"role": "system", "content": TIMELINE_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                "response_format": {"type": "json_object"},
                "reasoning": {"effort": "none"},
            },
        )
        response.raise_for_status()
        body = response.json()
        content = str(body.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise RuntimeError("Timeline LLM returned empty content")

        parsed = _extract_json_object(content)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Timeline LLM returned non-JSON: {content[:200]}")

        obs = parsed.get("observation")
        consumed = int(parsed.get("memories_consumed", 0))

        if obs is None or consumed <= 0:
            return None

        return {"observation": str(obs).strip(), "memories_consumed": consumed}


def _extract_json_object(text: str) -> Any:
    import re
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        import re
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None


async def _main() -> None:
    observer = TimelineObserver()
    await observer.start()
    try:
        while True:
            try:
                await observer.run_cycle()
            except Exception:
                log.exception("Timeline observation cycle failed")
            await asyncio.sleep(POLL_INTERVAL)
    finally:
        await observer.stop()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        log.info("Timeline Observer stopped")
