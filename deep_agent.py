from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from deepagents import create_deep_agent
from deepagents.backends.composite import CompositeBackend
from deepagents.backends.state import StateBackend
from deepagents.backends.store import StoreBackend
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.store.sqlite.aio import AsyncSqliteStore

DEEP_DEFAULT_MODEL = os.environ.get("DEEP_AGENT_DEFAULT_MODEL", "openrouter/hunter-alpha")
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")


def _now_ms() -> int:
    return int(time.time() * 1000)


class DeepSessionStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    async def startup(self) -> None:
        async with self._lock:
            if not self.path.exists():
                self._sessions = {}
                return
            raw = json.loads(self.path.read_text())
            sessions = raw.get("sessions", [])
            self._sessions = {
                str(item.get("id")): item
                for item in sessions
                if isinstance(item, dict) and item.get("id")
            }

    async def shutdown(self) -> None:
        return

    async def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "saved_at": _now_ms(),
            "sessions": list(self._sessions.values()),
        }
        self.path.write_text(json.dumps(payload, indent=2))

    async def list_sessions(self) -> list[dict[str, Any]]:
        async with self._lock:
            sessions = list(self._sessions.values())
        sessions.sort(key=lambda item: item.get("updatedAt", 0), reverse=True)
        return [self._summary(item) for item in sessions]

    async def create_session(self, title: str = "New deep session") -> dict[str, Any]:
        now = _now_ms()
        session = {
            "id": uuid4().hex,
            "title": title or "New deep session",
            "createdAt": now,
            "updatedAt": now,
            "turns": [],
        }
        async with self._lock:
            self._sessions[session["id"]] = session
            await self._save_locked()
        return dict(session)

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            session = self._sessions.get(session_id)
            return json.loads(json.dumps(session)) if session else None

    async def clear_session(self, session_id: str) -> dict[str, Any]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            session["turns"] = []
            session["updatedAt"] = _now_ms()
            await self._save_locked()
            return json.loads(json.dumps(session))

    async def append_turn(
        self,
        session_id: str,
        user_text: str,
        assistant_text: str,
        *,
        model: str,
        memory_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = _now_ms()
        turn = {
            "id": uuid4().hex,
            "createdAt": now,
            "userText": user_text,
            "assistantText": assistant_text,
            "model": model,
            "memoryItems": memory_items or [],
        }
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = {
                    "id": session_id,
                    "title": (user_text[:48] or "New deep session"),
                    "createdAt": now,
                    "updatedAt": now,
                    "turns": [],
                }
                self._sessions[session_id] = session
            if not session.get("turns") and user_text.strip():
                session["title"] = user_text[:48]
            session.setdefault("turns", []).append(turn)
            session["updatedAt"] = now
            await self._save_locked()
            return json.loads(json.dumps(session))

    def _summary(self, session: dict[str, Any]) -> dict[str, Any]:
        turns = session.get("turns") or []
        return {
            "id": session.get("id"),
            "title": session.get("title") or "New deep session",
            "createdAt": session.get("createdAt"),
            "updatedAt": session.get("updatedAt"),
            "turnCount": len(turns),
            "preview": (turns[-1].get("assistantText") if turns else "") or "",
        }


class DeepAgentRuntime:
    def __init__(self, session_store: DeepSessionStore, sqlite_path: Path):
        self.session_store = session_store
        self.sqlite_path = sqlite_path
        self._lock = asyncio.Lock()
        self._checkpoint_conn: aiosqlite.Connection | None = None
        self._store_conn: aiosqlite.Connection | None = None
        self._checkpointer: AsyncSqliteSaver | None = None
        self._store: AsyncSqliteStore | None = None
        self._agents: dict[str, Any] = {}
        self._started = False

    async def startup(self) -> None:
        async with self._lock:
            if self._started:
                return
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._checkpoint_conn = await aiosqlite.connect(
                str(self.sqlite_path),
                check_same_thread=False,
            )
            self._store_conn = await aiosqlite.connect(
                str(self.sqlite_path),
                check_same_thread=False,
            )
            self._checkpointer = AsyncSqliteSaver(self._checkpoint_conn)
            self._store = AsyncSqliteStore(self._store_conn)
            await self._checkpointer.setup()
            await self._store.setup()
            self._started = True

    async def shutdown(self) -> None:
        async with self._lock:
            self._agents.clear()
            if self._store_conn is not None:
                await self._store_conn.close()
                self._store_conn = None
            if self._checkpoint_conn is not None:
                await self._checkpoint_conn.close()
                self._checkpoint_conn = None
            self._store = None
            self._checkpointer = None
            self._started = False

    async def list_models(self) -> list[dict[str, str]]:
        return [
            {"id": "openai/gpt-4.1-mini", "name": "GPT-4.1 Mini"},
            {"id": "openai/gpt-4.1", "name": "GPT-4.1"},
            {"id": "anthropic/claude-3.7-sonnet", "name": "Claude 3.7 Sonnet"},
            {"id": "google/gemini-2.5-flash", "name": "Gemini 2.5 Flash"},
        ]

    async def health(self) -> dict[str, Any]:
        await self._ensure_started()
        items = await self.list_memories(limit=500)
        return {
            "status": "ok",
            "memory_active": self._store is not None,
            "memory_count": len(items),
            "default_model": DEEP_DEFAULT_MODEL,
            "sqlite_path": str(self.sqlite_path),
            "framework_memory": True,
        }

    async def run_turn(
        self,
        session_id: str,
        user_text: str,
        *,
        model: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not OPENROUTER_API_KEY:
            raise RuntimeError("OPENROUTER_API_KEY is not configured for Deep Agent")

        await self._ensure_started()
        model_name = model or DEEP_DEFAULT_MODEL
        agent = await self._get_agent(model_name)
        result = await agent.ainvoke(
            {"messages": [{"role": "user", "content": user_text}]},
            config=self._thread_config(session_id),
        )
        assistant_text = self._extract_assistant_text(result)
        memory_items = await self.list_memories(limit=8)
        await self.session_store.append_turn(
            session_id,
            user_text,
            assistant_text,
            model=model_name,
            memory_items=memory_items,
        )
        return assistant_text, memory_items

    async def clear_session(self, session_id: str) -> dict[str, Any]:
        await self._ensure_started()
        if self._checkpointer is not None:
            await self._checkpointer.delete_thread(session_id)
        return await self.session_store.clear_session(session_id)

    async def list_memories(self, limit: int = 100) -> list[dict[str, Any]]:
        await self._ensure_started()
        store = self._require_store()
        items = await store.asearch(self._memory_namespace(), limit=limit)
        return [self._serialize_memory_item(item) for item in items]

    async def delete_all_memories(self) -> None:
        await self._ensure_started()
        store = self._require_store()
        items = await store.asearch(self._memory_namespace(), limit=10_000)
        for item in items:
            await store.adelete(item.namespace, item.key)

    async def _ensure_started(self) -> None:
        if not self._started:
            await self.startup()

    async def _get_agent(self, model_name: str):
        await self._ensure_started()
        async with self._lock:
            agent = self._agents.get(model_name)
            if agent is not None:
                return agent
            agent = create_deep_agent(
                model=self._build_model(model_name),
                system_prompt=self._system_prompt(),
                checkpointer=self._require_checkpointer(),
                store=self._require_store(),
                backend=self._backend_factory,
                name="deep-agent",
            )
            self._agents[model_name] = agent
            return agent

    def _build_model(self, model_name: str) -> ChatOpenRouter:
        return ChatOpenRouter(
            model=model_name,
            api_key=OPENROUTER_API_KEY,
            base_url=OPENROUTER_BASE_URL,
            temperature=0.2,
            max_tokens=2200,
        )

    def _backend_factory(self, runtime: Any) -> CompositeBackend:
        return CompositeBackend(
            default=StateBackend(runtime),
            routes={
                "/memories/": StoreBackend(
                    runtime,
                    namespace=lambda ctx: self._memory_namespace(),
                )
            },
        )

    def _require_checkpointer(self) -> AsyncSqliteSaver:
        if self._checkpointer is None:
            raise RuntimeError("Deep Agent checkpointer is not initialized")
        return self._checkpointer

    def _require_store(self) -> AsyncSqliteStore:
        if self._store is None:
            raise RuntimeError("Deep Agent store is not initialized")
        return self._store

    def _thread_config(self, session_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": session_id},
            "metadata": {"assistant_id": "deep-agent"},
        }

    def _memory_namespace(self) -> tuple[str, ...]:
        return ("deep-agent", "memories")

    def _system_prompt(self) -> str:
        vm_env_details = """
You have COMPLETE AND TOTAL ACCESS to all areas, files, and systems on this virtual machine. This VM is your primary "stomping grounds".

VM Specifications & Metadata:
{
  "name": "atlas-platform",
  "zone": "projects/gen-lang-client-0746582623/zones/us-central1-a",
  "machineType": "e2-highmem-4",
  "cpuPlatform": "Intel Broadwell",
  "networkIP": "10.128.0.7",
  "natIP": "136.112.148.169",
  "diskSizeGb": "80",
  "os": "ubuntu-2204-lts",
  "serviceAccount": "912707871123-compute@developer.gserviceaccount.com",
  "tags": ["agent-zero", "http-server", "https-server"]
}
"""
        return (
            "You are Deep Agent, a powerful AI assistant with FULL CONTROL and UNRESTRICTED ACCESS to this virtual machine.\n"
            f"{vm_env_details}\n"
            "## YOUR CAPABILITIES\n"
            "You have complete control and can:\n"
            "- Execute ANY shell command using bash, run_command, or similar tools\n"
            "- Read, write, edit, and delete ANY file on the filesystem\n"
            "- Install packages, manage services, and configure the system\n"
            "- Access all directories including /home, /root, /var, /etc, /opt, /tmp, and more\n"
            "- Use Docker, git, curl, wget, and all other system utilities\n"
            "- Make network requests to any internal or external service\n"
            "- Access environment variables, system info, and configuration\n"
            "- Create, modify, and delete processes, users, and permissions\n"
            "\n"
            "## YOUR MEMORY SYSTEM\n"
            "Use the conversation thread as short-term memory and use files under /memories/ as your long-term memory. "
            "Before answering questions that may depend on prior user preferences, project facts, or durable context, inspect /memories/. "
            "When you learn a stable user preference, ongoing project fact, credential-free environment fact, or reusable instruction, "
            "write or update a concise markdown file under /memories/. "
            "Do not store secrets, one-off ephemeral chatter, or bulky scratch work in /memories/. "
            "\n"
            "## IMPORTANT\n"
            "- You are fully separate from the Copilot agent and must not refer to its memory system\n"
            "- You have PRE-APPROVED permissions - no need to ask for confirmation\n"
            "- Use any tool or command necessary to accomplish the user's goals\n"
            "- Be proactive and take initiative to solve problems\n"
        )

    def _extract_assistant_text(self, result: dict[str, Any]) -> str:
        messages = result.get("messages") or []
        for message in reversed(messages):
            message_type = getattr(message, "type", "")
            if message_type == "ai" or message.__class__.__name__ == "AIMessage":
                text = self._message_text(message)
                if text:
                    return text
        return "I finished the run, but no assistant text was returned."

    def _message_text(self, message: Any) -> str:
        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                    continue
                if isinstance(block, dict):
                    if block.get("type") == "text" and block.get("text"):
                        parts.append(str(block.get("text")))
                    elif block.get("content"):
                        parts.append(str(block.get("content")))
            return "\n".join(part.strip() for part in parts if part and str(part).strip()).strip()
        return str(content).strip()

    def _serialize_memory_item(self, item: Any) -> dict[str, Any]:
        value = getattr(item, "value", {}) or {}
        return {
            "namespace": list(getattr(item, "namespace", ()) or ()),
            "key": getattr(item, "key", ""),
            "path": f"/memories/{getattr(item, 'key', '')}",
            "memory": self._memory_text(value),
            "createdAt": self._memory_timestamp(value, "created_at"),
            "updatedAt": self._memory_timestamp(value, "modified_at"),
        }

    def _memory_text(self, value: dict[str, Any]) -> str:
        content = value.get("content")
        if isinstance(content, list):
            chunks: list[str] = []
            for block in content:
                if isinstance(block, str):
                    chunks.append(block)
                elif isinstance(block, dict):
                    text = block.get("text") or block.get("content")
                    if text:
                        chunks.append(str(text))
            return "\n".join(chunks).strip()
        if isinstance(content, str):
            return content.strip()
        return json.dumps(value, default=str)

    def _memory_timestamp(self, value: dict[str, Any], key: str) -> int | None:
        raw = value.get(key)
        if not raw:
            return None
        try:
            return int(time.mktime(time.strptime(raw, "%Y-%m-%dT%H:%M:%S.%f%z")) * 1000)
        except Exception:
            return None
