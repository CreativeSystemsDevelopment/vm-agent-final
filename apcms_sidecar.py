"""
APCMS v2 Sidecar — Atlas Platform Cognitive Memory Service
===========================================================
Autonomous memory sidecar with two independent pipelines:

1. **Gen-Mem (per-turn summarization)**: Consumes completed turn pairs from
   ``apcms:turns`` and creates concise durable memory notes via LLM.
   Processes one turn at a time in FIFO order — can fall behind and catch up.

2. **Evolving Recall Query**: On each incoming user message (via
   ``apcms:recall_request``), refines a living semantic query via LLM,
   then searches Mem0/Qdrant and publishes matched memories to a Redis reply
   key. The server blocks on the reply before dispatching the answering model.

Both pipelines use purposeful "why" framing in their LLM prompts so the model
understands the human impact of its work.

LLM calls are routed through an OpenAI-compatible provider (e.g. OpenRouter).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from apcms_runtime import (
    GLOBAL_MEMORY_AGENT_ID,
    create_mem0_client,
    load_apcms_config,
    load_memory_config,
)

logging.basicConfig(
    level=getattr(logging, os.environ.get("APCMS_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("apcms")


# ─── Per-conversation recall state ────────────────────────────────────────────

@dataclass
class RecallQueryState:
    """Tracks the evolving recall query for one conversation."""

    current_query: str = ""
    query_version: int = 0
    last_recall_ids: dict[str, float] = field(default_factory=dict)
    recent_note_hashes: dict[str, float] = field(default_factory=dict)
    last_seen_at: float = field(default_factory=time.time)


# ─── LLM Prompts — purposeful "why" framing ──────────────────────────────────

GEN_MEM_SYSTEM_PROMPT = """\
You are the long-term memory of an AI assistant that serves a real person.

Without your work, every conversation starts from zero. The memories you create \
are the only way this assistant can know its user across sessions — their history, \
decisions, expertise, projects, preferences, and the reasoning behind them. If a \
fact isn't recorded, it's lost forever. You are the difference between an assistant \
that truly knows someone and one that forgets everything the moment a session ends.

You will receive one completed exchange (a user message and the assistant's response). \
Your job is to extract every individual fact, statement, and conclusion worth \
preserving for the future.

## What to record

1. **Individual facts** — every distinct piece of information the user shared. \
Each fact gets its own memory entry. Do not combine multiple facts into one entry. \
Examples: a job title, a tool they use, a machine name, a technical specification, \
a number, a date, a name, a preference, a decision, a constraint.

2. **Stated reasoning and context** — when the user explains WHY they did something, \
chose something, or designed something a certain way, record that reasoning as its \
own memory. The "why" is often more valuable than the "what."

3. **Derived conclusions** — when the collection of facts in the exchange conveys a \
larger meaning, ideology, pattern, or insight, record that conclusion as a \
separate memory entry. If the user described a system across multiple statements, \
the overall architecture or design philosophy is itself a memory worth storing.

4. **Technical details** — specific names, versions, configurations, data flows, \
component relationships, measurements, quantities. These are high-value and \
should never be omitted or generalized.

5. **Personal and professional context** — role, experience, career history, \
work environment, team structure, responsibilities, skills, things the user \
is learning.

## How to record

- One fact per memory entry. Do not merge multiple facts into a single sentence.
- Be specific and concrete, never vague. "User has a PostgreSQL database on Neon \
containing extracted machine documentation with cross-referenced tables for \
schematics, cable lists, parts lists, and layout diagrams" — not "User has a database."
- Preserve important numbers, names, and technical terms exactly as stated.
- You decide how many memories are needed. There is no limit. A simple exchange \
may produce 1-2 memories. A rich, information-dense exchange may produce 20+. \
Record everything that would provide context value if recalled in a future \
conversation.
- Do NOT summarize or condense. Summarization destroys the specific details \
that make memories useful during recall.
- Do NOT record conversation mechanics ("user asked a question", "assistant \
explained something").

## Self-check before responding

Ask yourself: if this user returns in a week and discusses a related topic, \
would recalling each of these memories provide genuine, specific, useful context? \
If any fact from the exchange is missing from your output, add it. Err on the \
side of recording too much — an unretrieved memory costs nothing, but a missing \
memory can never be recovered.

## Output format

Strict JSON: {"memories": ["fact 1", "fact 2", "fact 3", ...]}
Return {"memories": []} only if the exchange contains absolutely nothing worth \
remembering (e.g. a greeting with no substance).\
"""

RECALL_QUERY_SYSTEM_PROMPT = """\
You maintain a living semantic search query for an AI assistant's memory system.

The assistant is having a conversation with a real person. Before each response, \
the memory system searches for relevant past memories to inject. Your job is to \
craft the best possible search query so the assistant can recall what it needs \
to serve this person well.

You will receive:
- The current search query (empty on the first message)
- The latest user message
- The conversation context so far (if any)

Produce an updated search query that would retrieve the most relevant memories \
for this moment in the conversation. The query should:
- Focus on the user's current intent, topics, and any named entities
- Incorporate context from earlier in the conversation that narrows the search
- Drop stale aspects of the previous query that are no longer relevant
- Be a natural-language semantic query, not keywords — write it like you would \
describe what memories would be helpful right now

Output strict JSON: {"query": "your refined search query"}
Return {"query": ""} only if there is genuinely nothing worth searching for.\
"""


class APCMSService:
    """Redis-backed autonomous memory sidecar (v2).

    The FastAPI server never talks to Mem0 or Qdrant directly. It publishes
    completed turns to ``apcms:turns`` for Gen-Mem, and recall requests to
    ``apcms:recall_request`` with a reply key for blocking recall.
    """

    def __init__(self) -> None:
        self.config = load_apcms_config()
        self.memory_config = load_memory_config()
        self.redis: Redis | None = None
        self.mem0_client = None
        self.hostname = socket.gethostname()
        self.turns_consumer = f"{self.hostname}-turns-{os.getpid()}"
        self.recall_req_consumer = f"{self.hostname}-recall-req-{os.getpid()}"
        self.control_consumer = f"{self.hostname}-control-{os.getpid()}"
        self.rpc_consumer = f"{self.hostname}-rpc-{os.getpid()}"
        self.conversations: dict[str, RecallQueryState] = {}
        self.tasks: list[asyncio.Task] = []

        # LLM provider (OpenAI-compatible, e.g. OpenRouter)
        llm_cfg = self.config.get("llm", {})
        api_key = llm_cfg.get("api_key") or os.environ.get("OPENROUTER_API_KEY", "")
        if not api_key:
            raise RuntimeError("No LLM API key: set OPENROUTER_API_KEY or config llm.api_key")
        self.llm_base_url = llm_cfg.get("base_url", "https://openrouter.ai/api/v1").rstrip("/")
        self.http_client = httpx.AsyncClient(
            timeout=30.0,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

    async def start(self) -> None:
        await self._connect_redis()
        self.mem0_client = await create_mem0_client(self.memory_config)
        await self._warmup_embedder()
        self.tasks = [
            asyncio.create_task(self._consume_turns_stream(), name="apcms-turns"),
            asyncio.create_task(self._consume_recall_request_stream(), name="apcms-recall-req"),
            asyncio.create_task(self._consume_control_stream(), name="apcms-control"),
            asyncio.create_task(self._consume_rpc_stream(), name="apcms-rpc"),
            asyncio.create_task(self._cleanup_worker(), name="apcms-cleanup"),
            asyncio.create_task(self._keepwarm_worker(), name="apcms-keepwarm"),
        ]
        log.info("APCMS v2 started")

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        if self.mem0_client is not None:
            try:
                await self.mem0_client.close()
            except Exception:
                pass
            self.mem0_client = None
        await self.http_client.aclose()
        if self.redis is not None:
            await self.redis.close()
            self.redis = None
        log.info("APCMS v2 stopped")

    # ─── Redis setup ──────────────────────────────────────────────────────────

    async def _connect_redis(self) -> None:
        redis_cfg = self.config["redis"]
        self.redis = Redis.from_url(redis_cfg["url"], decode_responses=True)
        await self.redis.ping()
        await self._ensure_stream_group(redis_cfg["turns_stream"], redis_cfg["turns_group"])
        await self._ensure_stream_group(redis_cfg["recall_request_stream"], redis_cfg["recall_request_group"])
        await self._ensure_stream_group(redis_cfg["control_stream"], f"{redis_cfg['turns_group']}-control")
        await self._ensure_stream_group(redis_cfg["rpc_stream"], redis_cfg["rpc_group"])
        log.info("Connected to Redis at %s", redis_cfg["url"])

    async def _ensure_stream_group(self, stream_name: str, group_name: str) -> None:
        assert self.redis is not None
        try:
            await self.redis.xgroup_create(stream_name, group_name, id="0-0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # ─── Gen-Mem: per-turn summarization ──────────────────────────────────────

    async def _consume_turns_stream(self) -> None:
        """Consume completed turn pairs and create durable memories."""
        assert self.redis is not None
        redis_cfg = self.config["redis"]
        while True:
            try:
                results = await self.redis.xreadgroup(
                    groupname=redis_cfg["turns_group"],
                    consumername=self.turns_consumer,
                    streams={redis_cfg["turns_stream"]: ">"},
                    count=5,
                    block=2000,
                )
                for _, messages in results:
                    for message_id, fields in messages:
                        try:
                            await self._process_turn_for_genmem(fields)
                        finally:
                            await self.redis.xack(
                                redis_cfg["turns_stream"], redis_cfg["turns_group"], message_id
                            )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Turns stream consumer failed")
                await asyncio.sleep(1.0)

    async def _process_turn_for_genmem(self, fields: dict[str, str]) -> None:
        """Extract durable memories from one completed user/assistant turn."""
        if not self.config.get("enabled", True) or not self.config["gen_mem"].get("enabled", True):
            return
        if self.mem0_client is None:
            return

        conversation_id = (fields.get("conversation_id") or "").strip()
        user_text = (fields.get("user_text") or "").strip()
        assistant_text = (fields.get("assistant_text") or "").strip()
        turn_id = (fields.get("turn_id") or "?").strip()
        timestamp = (fields.get("timestamp") or "").strip()
        if not conversation_id or (not user_text and not assistant_text):
            return

        state = self.conversations.setdefault(conversation_id, RecallQueryState())
        state.last_seen_at = time.time()

        # Build the user prompt from the template
        turn_prompt = f"Turn {turn_id} — {timestamp}\n\nUser: {user_text}"
        if assistant_text:
            turn_prompt += f"\n\nAssistant: {assistant_text}"

        log.debug("Gen-Mem processing turn %s for conversation %s", turn_id, conversation_id)
        memories = await self._run_gen_mem_model(turn_prompt)
        if not memories:
            log.debug("Gen-Mem returned no memories for turn %s", turn_id)
            return

        now = time.time()
        duplicate_window = self.config["gen_mem"].get("duplicate_window_ms", 300000) / 1000.0

        for note in memories:
            clean_note = re.sub(r"\s+", " ", note).strip()
            if not clean_note:
                continue
            key = clean_note.lower()
            if now - state.recent_note_hashes.get(key, 0.0) < duplicate_window:
                continue
            state.recent_note_hashes[key] = now

            try:
                await self.mem0_client.add(
                    messages=[{"role": "assistant", "content": clean_note}],
                    agent_id=GLOBAL_MEMORY_AGENT_ID,
                    metadata={
                        "application_id": "vm-agent",
                        "source": "apcms.gen_mem.v2",
                        "conversation_id": conversation_id,
                        "turn_id": turn_id,
                    },
                    infer=False,
                )
                # Notify server of the store event (non-blocking)
                await self._publish_recall_event({
                    "kind": "store",
                    "conversation_id": conversation_id,
                    "memory": clean_note,
                })
                log.info("Stored memory for turn %s: %s", turn_id, clean_note[:140])
            except Exception:
                log.exception("Failed to persist memory note")

    async def _run_gen_mem_model(self, turn_text: str) -> list[str]:
        """Ask the LLM for durable memory notes from a single turn.

        Raises on failure — no silent fallbacks.
        """
        cfg = self.config["gen_mem"]
        response = await self.http_client.post(
            f"{self.llm_base_url}/chat/completions",
            json={
                "model": cfg["model"],
                "messages": [
                    {"role": "system", "content": GEN_MEM_SYSTEM_PROMPT},
                    {"role": "user", "content": turn_text},
                ],
                "response_format": {"type": "json_object"},
                "reasoning": {"effort": "none"},
            },
        )
        response.raise_for_status()
        body = response.json()
        content = str(body.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise RuntimeError("Gen-Mem model returned empty content")
        parsed = _extract_json_object(content)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Gen-Mem model returned non-JSON: {content[:200]}")
        memories = parsed.get("memories")
        if not isinstance(memories, list):
            raise RuntimeError(f"Gen-Mem model returned unexpected shape: {content[:200]}")
        return [str(item).strip() for item in memories if str(item).strip()]

    # ─── Evolving Recall: blocking on user messages ───────────────────────────

    async def _consume_recall_request_stream(self) -> None:
        """Consume recall requests, refine query, search, reply."""
        assert self.redis is not None
        redis_cfg = self.config["redis"]
        while True:
            try:
                results = await self.redis.xreadgroup(
                    groupname=redis_cfg["recall_request_group"],
                    consumername=self.recall_req_consumer,
                    streams={redis_cfg["recall_request_stream"]: ">"},
                    count=5,
                    block=1000,
                )
                for _, messages in results:
                    for message_id, fields in messages:
                        try:
                            await self._process_recall_request(fields)
                        finally:
                            await self.redis.xack(
                                redis_cfg["recall_request_stream"],
                                redis_cfg["recall_request_group"],
                                message_id,
                            )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Recall request stream consumer failed")
                await asyncio.sleep(1.0)

    async def _process_recall_request(self, fields: dict[str, str]) -> None:
        """Refine the evolving query and search for relevant memories.

        The server publishes a recall_request with a ``reply_key`` and blocks
        on a BLPOP for the response. We must always reply — even if recall is
        disabled or produces no results — so the server doesn't hang.
        """
        reply_key = (fields.get("reply_key") or "").strip()
        conversation_id = (fields.get("conversation_id") or "").strip()
        user_text = (fields.get("user_text") or "").strip()
        context_summary = (fields.get("context_summary") or "").strip()

        empty_reply: dict[str, Any] = {"ok": True, "memories": []}

        if not reply_key:
            return
        if not conversation_id or not user_text:
            await self._reply_blocking(reply_key, empty_reply)
            return
        if not self.config.get("enabled", True) or not self.config["recall"].get("enabled", True):
            await self._reply_blocking(reply_key, empty_reply)
            return
        if self.mem0_client is None:
            await self._reply_blocking(reply_key, empty_reply)
            return

        state = self.conversations.setdefault(conversation_id, RecallQueryState())
        state.last_seen_at = time.time()

        # Step 1: Refine the evolving query
        try:
            new_query = await self._refine_recall_query(state, user_text, context_summary)
        except Exception as exc:
            log.error("Recall query refinement FAILED: %s", exc)
            await self._reply_blocking(reply_key, {"ok": False, "error": str(exc), "memories": []})
            return
        if not new_query:
            await self._reply_blocking(reply_key, {"ok": False, "error": "query refinement returned empty", "memories": []})
            return

        state.current_query = new_query
        state.query_version += 1
        log.debug(
            "Recall query v%d for %s: %s",
            state.query_version, conversation_id, new_query[:120],
        )

        # Step 2: Search Mem0/Qdrant
        try:
            result = await self.mem0_client.search(
                query=new_query,
                agent_id=GLOBAL_MEMORY_AGENT_ID,
                limit=int(self.config["recall"].get("limit", 4)),
                threshold=float(self.config["recall"].get("threshold", 0.68)),
                rerank=True,
            )
        except Exception as exc:
            log.exception("Recall search failed")
            await self._reply_blocking(reply_key, {"ok": False, "error": str(exc), "memories": []})
            return

        raw_memories = result.get("results", []) if isinstance(result, dict) else result
        now = time.time()
        cooldown = self.config["recall"].get("cooldown_ms", 45000) / 1000.0

        matched: list[dict[str, str]] = []
        for memory in raw_memories or []:
            memory_id = str(memory.get("id") or "")
            memory_text = str(memory.get("memory") or "").strip()
            if not memory_id or not memory_text:
                continue
            if now - state.last_recall_ids.get(memory_id, 0.0) < cooldown:
                continue
            state.last_recall_ids[memory_id] = now
            matched.append({
                "id": memory_id,
                "memory": memory_text,
                "score": str(memory.get("score", "")),
                "created_at": str(memory.get("created_at", "")),
            })

        # Also publish to the recall stream for non-blocking UI updates
        for item in matched:
            await self._publish_recall_event({
                "kind": "recall",
                "conversation_id": conversation_id,
                "memory_id": item["id"],
                "memory": item["memory"],
                "score": item["score"],
                "created_at": item["created_at"],
            })

        log.info("Recall found %d memories for conversation %s (query v%d)",
                 len(matched), conversation_id, state.query_version)
        await self._reply_blocking(reply_key, {"ok": True, "memories": matched})

    async def _refine_recall_query(
        self, state: RecallQueryState, user_text: str, context_summary: str
    ) -> str:
        """Use LLM to refine the evolving search query.

        Raises on failure — no silent fallbacks.
        """
        cfg = self.config["recall"]
        user_prompt_parts = []
        if state.current_query:
            user_prompt_parts.append(f"Current search query: {state.current_query}")
        else:
            user_prompt_parts.append("Current search query: (none — this is the first message)")
        if context_summary:
            user_prompt_parts.append(f"Conversation context so far:\n{context_summary}")
        user_prompt_parts.append(f"Latest user message: {user_text}")

        response = await self.http_client.post(
            f"{self.llm_base_url}/chat/completions",
            json={
                "model": cfg["model"],
                "messages": [
                    {"role": "system", "content": RECALL_QUERY_SYSTEM_PROMPT},
                    {"role": "user", "content": "\n\n".join(user_prompt_parts)},
                ],
                "response_format": {"type": "json_object"},
                "reasoning": {"effort": "none"},
            },
        )
        response.raise_for_status()
        body = response.json()
        content = str(body.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise RuntimeError("Recall query refinement returned empty content")
        parsed = _extract_json_object(content)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("query"), str):
            raise RuntimeError(f"Recall query refinement returned unexpected shape: {content[:200]}")
        refined = parsed["query"].strip()
        if not refined:
            raise RuntimeError("Recall query refinement returned empty query string")
        return refined

    # ─── Shared infrastructure ────────────────────────────────────────────────

    async def _consume_control_stream(self) -> None:
        assert self.redis is not None
        redis_cfg = self.config["redis"]
        control_group = f"{redis_cfg['turns_group']}-control"
        while True:
            try:
                results = await self.redis.xreadgroup(
                    groupname=control_group,
                    consumername=self.control_consumer,
                    streams={redis_cfg["control_stream"]: ">"},
                    count=10,
                    block=1000,
                )
                for _, messages in results:
                    for message_id, fields in messages:
                        try:
                            await self._handle_control_event(fields)
                        finally:
                            await self.redis.xack(redis_cfg["control_stream"], control_group, message_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Control stream consumer failed")
                await asyncio.sleep(1.0)

    async def _consume_rpc_stream(self) -> None:
        assert self.redis is not None
        redis_cfg = self.config["redis"]
        while True:
            try:
                results = await self.redis.xreadgroup(
                    groupname=redis_cfg["rpc_group"],
                    consumername=self.rpc_consumer,
                    streams={redis_cfg["rpc_stream"]: ">"},
                    count=20,
                    block=1000,
                )
                for _, messages in results:
                    for message_id, fields in messages:
                        try:
                            await self._handle_rpc_request(fields)
                        finally:
                            await self.redis.xack(
                                redis_cfg["rpc_stream"], redis_cfg["rpc_group"], message_id
                            )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("RPC stream consumer failed")
                await asyncio.sleep(1.0)

    async def _handle_control_event(self, fields: dict[str, str]) -> None:
        action = (fields.get("action") or "").strip().lower()
        if action != "reload":
            return
        log.info("Reloading APCMS configuration")
        self.config = load_apcms_config()
        self.memory_config = load_memory_config()
        if self.mem0_client is not None:
            try:
                await self.mem0_client.close()
            except Exception:
                pass
        self.mem0_client = await create_mem0_client(self.memory_config)

    async def _handle_rpc_request(self, fields: dict[str, str]) -> None:
        action = (fields.get("action") or "").strip().lower()
        reply_key = (fields.get("reply_key") or "").strip()
        if not action or not reply_key:
            return

        try:
            if action == "memory_status":
                payload: dict[str, Any] = {
                    "ok": True,
                    "active": self.mem0_client is not None,
                    "enabled": bool(self.memory_config.get("enabled", True)),
                }
            elif action == "memory_list":
                memories: list[dict[str, Any]] = []
                if self.mem0_client is not None:
                    limit_raw = (fields.get("limit") or "").strip()
                    if limit_raw:
                        limit = int(limit_raw)
                        if limit < 1:
                            raise ValueError("limit must be >= 1")
                        result = await self.mem0_client.get_all(
                            agent_id=GLOBAL_MEMORY_AGENT_ID,
                            limit=limit,
                        )
                        memories = result.get("results", []) if isinstance(result, dict) else result
                    else:
                        # No caller limit means "return all". Mem0.get_all defaults to 100,
                        # so we grow the fetch size until the returned count is no longer full.
                        scan_limit = 512
                        while True:
                            result = await self.mem0_client.get_all(
                                agent_id=GLOBAL_MEMORY_AGENT_ID,
                                limit=scan_limit,
                            )
                            memories = result.get("results", []) if isinstance(result, dict) else result
                            if len(memories) < scan_limit:
                                break
                            if scan_limit >= 1_000_000:
                                log.warning("memory_list reached scan_limit guard at %d results", scan_limit)
                                break
                            scan_limit *= 2
                payload = {"ok": True, "active": self.mem0_client is not None, "memories": memories}
            elif action == "memory_delete":
                memory_id = (fields.get("memory_id") or "").strip()
                if not memory_id:
                    payload = {"ok": False, "error": "Missing memory_id"}
                elif self.mem0_client is None:
                    payload = {"ok": False, "error": "Memory not active"}
                else:
                    await self.mem0_client.delete(memory_id)
                    payload = {"ok": True}
            elif action == "memory_delete_all":
                if self.mem0_client is None:
                    payload = {"ok": False, "error": "Memory not active"}
                else:
                    await self.mem0_client.delete_all(agent_id=GLOBAL_MEMORY_AGENT_ID)
                    payload = {"ok": True}
            elif action == "memory_add":
                text = (fields.get("text") or "").strip()
                if not text:
                    payload = {"ok": False, "error": "Missing text"}
                elif self.mem0_client is None:
                    payload = {"ok": False, "error": "Memory not active"}
                else:
                    metadata: dict[str, Any] = {}
                    raw_meta = (fields.get("metadata_json") or "").strip()
                    if raw_meta:
                        metadata = json.loads(raw_meta)
                    await self.mem0_client.add(
                        messages=[{"role": "assistant", "content": text}],
                        agent_id=GLOBAL_MEMORY_AGENT_ID,
                        metadata=metadata,
                        infer=False,
                    )
                    payload = {"ok": True}
            else:
                payload = {"ok": False, "error": f"Unsupported RPC action: {action}"}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("APCMS RPC action failed: %s", action)
            payload = {"ok": False, "error": str(exc)}

        await self._reply_rpc(reply_key, payload)

    async def _publish_recall_event(self, payload: dict[str, str]) -> None:
        assert self.redis is not None
        redis_cfg = self.config["redis"]
        clean = {k: v for k, v in payload.items() if v is not None}
        clean["timestamp"] = str(time.time())
        await self.redis.xadd(redis_cfg["recall_stream"], clean, maxlen=10000, approximate=True)

    async def _reply_rpc(self, reply_key: str, payload: dict[str, Any]) -> None:
        assert self.redis is not None
        await self.redis.lpush(reply_key, json.dumps(payload))
        await self.redis.expire(reply_key, 30)

    async def _reply_blocking(self, reply_key: str, payload: dict[str, Any]) -> None:
        """Reply to a blocking recall request via Redis list (BLPOP on server side)."""
        assert self.redis is not None
        await self.redis.lpush(reply_key, json.dumps(payload))
        await self.redis.expire(reply_key, 15)

    # ─── Embedder warmup / keep-warm ─────────────────────────────────────────

    def _embedder_provider(self) -> str:
        return self.memory_config.get("embedder", {}).get("provider", "openai")

    def _embed_model(self) -> str:
        return self.memory_config.get("embedder", {}).get("config", {}).get(
            "model", "text-embedding-3-small"
        )

    def _embed_base_url(self) -> str:
        cfg = self.memory_config.get("embedder", {}).get("config", {})
        return (
            cfg.get("openai_base_url")
            or cfg.get("ollama_base_url")
            or "https://openrouter.ai/api/v1"
        ).rstrip("/")

    def _embed_api_key(self) -> str | None:
        raw = self.memory_config.get("embedder", {}).get("config", {}).get("api_key", "")
        if raw and raw.startswith("env:"):
            return os.environ.get(raw[4:])
        return raw or os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY")

    async def _warmup_embedder(self) -> None:
        """Pre-load the embedding model before accepting recall requests.

        On a cold start the embedder (Ollama) or remote API may take several
        seconds before it can serve the first request. Blocking startup here
        ensures the sidecar only begins processing recall requests once the
        embedder is confirmed ready, preventing server-side BLPOP timeouts.
        """
        provider = self._embedder_provider()
        model = self._embed_model()
        base_url = self._embed_base_url()
        api_key = self._embed_api_key()

        if provider == "ollama":
            url = f"{base_url}/api/embed"
            payload: dict = {"model": model, "input": "warmup"}
            headers: dict = {}
        else:
            url = f"{base_url}/embeddings"
            payload = {"model": model, "input": "warmup"}
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        max_wait = 60.0
        delay = 2.0
        elapsed = 0.0
        log.info("Warming up embedder (%s / %s @ %s) …", provider, model, base_url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            while elapsed < max_wait:
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    resp.raise_for_status()
                    log.info("Embedder warm — ready to serve recall requests")
                    return
                except Exception as exc:
                    log.warning(
                        "Embedder warmup attempt failed (%.0fs elapsed): %s — retrying in %.0fs",
                        elapsed, exc, delay,
                    )
                    await asyncio.sleep(delay)
                    elapsed += delay
                    delay = min(delay * 1.5, 15.0)
        log.error(
            "Embedder did not respond within %.0fs — recall may timeout on cold start", max_wait
        )

    async def _keepwarm_worker(self) -> None:
        """Periodically ping the embedder to keep the model resident in memory.

        For Ollama, models are evicted after ~5 minutes of inactivity by default.
        Sending a lightweight embed request every 4 minutes prevents that eviction.
        For remote providers (OpenRouter) the ping is a no-op cost but provides
        an early warning if the API becomes unavailable.
        """
        provider = self._embedder_provider()
        model = self._embed_model()
        base_url = self._embed_base_url()
        api_key = self._embed_api_key()

        if provider == "ollama":
            url = f"{base_url}/api/embed"
            payload: dict = {"model": model, "input": "keepwarm"}
            headers: dict = {}
            interval = 240  # 4 min — under Ollama's 5-min eviction window
        else:
            url = f"{base_url}/embeddings"
            payload = {"model": model, "input": "keepwarm"}
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            interval = 600  # 10 min — remote API; just a health check

        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                await asyncio.sleep(interval)
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    resp.raise_for_status()
                    log.debug("Embedder keep-warm ping OK (%s / %s)", provider, model)
                except Exception as exc:
                    log.warning("Embedder keep-warm ping failed: %s", exc)

    async def _cleanup_worker(self) -> None:
        while True:
            await asyncio.sleep(300)
            now = time.time()
            cutoff = now - 7200
            stale = [
                cid for cid, state in self.conversations.items()
                if state.last_seen_at < cutoff
            ]
            for cid in stale:
                self.conversations.pop(cid, None)
            # Prune old recall cooldown entries
            cooldown_cutoff = now - 600
            for state in self.conversations.values():
                state.last_recall_ids = {
                    k: v for k, v in state.last_recall_ids.items() if v > cooldown_cutoff
                }
                state.recent_note_hashes = {
                    k: v for k, v in state.recent_note_hashes.items() if v > cooldown_cutoff
                }


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _extract_json_object(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None


async def _main() -> None:
    service = APCMSService()
    await service.start()
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await service.stop()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
