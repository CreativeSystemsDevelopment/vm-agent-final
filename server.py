"""
VM Agent — Production Server
============================
FastAPI server wrapping GitHubCopilotAgent from Microsoft Agent Framework.

Architecture (from https://devblogs.microsoft.com/semantic-kernel/
build-ai-agents-with-github-copilot-sdk-and-microsoft-agent-framework/):

  - GitHubCopilotAgent with custom tools + auto-approved permissions
  - CopilotClient.list_models() for dynamic model listing
  - Streaming responses via run_stream()
  - Multi-turn conversations via thread
  - PTY-backed terminal for agent observability
  - A2A (Agent-to-Agent) protocol server for interop

Endpoints:
  GET  /                          → UI (static/index.html)
  GET  /health                    → {"status": "ok"}
  GET  /models                    → dynamic model list from Copilot subscription
  WS   /ws                       → chat with agent (streaming)
  WS   /terminal                 → live PTY terminal
  GET  /.well-known/agent.json   → A2A agent card (discovery)
  POST /a2a                      → A2A JSON-RPC endpoint
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import pty
import re
import signal
import struct
import sys
import termios
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from agent_framework.github import GitHubCopilotAgent
from copilot import CopilotClient, CopilotSession, PermissionHandler
from copilot.generated.session_events import SessionEventType

# A2A protocol imports
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.apps.jsonrpc.starlette_app import A2AStarletteApplication
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCard,
    AgentCapabilities,
    AgentSkill,
    Message as A2AMessage,
    Part as A2APart,
    Role as A2ARole,
    TextPart,
)

from apcms_runtime import (
    load_apcms_config,
    load_memory_config,
    save_apcms_config,
    save_memory_config,
)
from deep_agent import DeepAgentRuntime, DeepSessionStore

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("vm-agent")

# ─── Config ───────────────────────────────────────────────────────────────────
PIN: str | None = os.environ.get("AGENT_PIN") or os.environ.get("AGENT_API_KEY") or None
# The copilot SDK ships a bundled native CLI binary.
# We use it by default (no cli_path needed) instead of the VS Code shim
# which doesn't work outside the VS Code terminal.
PORT = int(os.environ.get("PORT", "8765"))
STATIC = Path(__file__).parent / "static"
DATA_DIR = Path(__file__).parent / "data"
SESSION_STORE_PATH = DATA_DIR / "chat_sessions.json"
DEEP_SESSION_STORE_PATH = DATA_DIR / "deep_chat_sessions.json"
DEEP_GRAPH_STORE_PATH = DATA_DIR / "deep_agent_graph.sqlite"
DEFAULT_MODEL = os.environ.get("AGENT_DEFAULT_MODEL", "claude-sonnet-4.6")
STREAM_FIRST_TOKEN_TIMEOUT = int(os.environ.get("AGENT_FIRST_TOKEN_TIMEOUT", "3600"))
STREAM_IDLE_TIMEOUT = int(os.environ.get("AGENT_STREAM_IDLE_TIMEOUT", "3600"))
RUN_COMMAND_TIMEOUT = int(os.environ.get("RUN_COMMAND_TIMEOUT", "600"))

# ─── Memory / APCMS Runtime Config ───────────────────────────────────────────
_apcms_config: dict[str, Any] = load_apcms_config()


def _load_apcms_runtime_config() -> dict[str, Any]:
    global _apcms_config
    _apcms_config = load_apcms_config()
    return _apcms_config


if PIN:
    log.info("PIN auth enabled")
else:
    log.warning("AGENT_PIN not set — server is open")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _html_to_text(html: str) -> str:
    """Strip HTML tags and collapse whitespace to produce plain text."""
    text = re.sub(r"<br\s*/?>", "\n", html)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"&#39;", "'", text)
    text = re.sub(r"&nbsp;", " ", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _build_history_transcript(turns: list[dict[str, Any]], max_chars: int = 60_000) -> str:
    """Build a conversation transcript from stored turns for context injection.

    Produces a condensed user/assistant exchange the agent can reference
    when resuming a past session.
    """
    parts: list[str] = []
    total = 0
    for turn in turns:
        user_text = (turn.get("userText") or "").strip()
        agent_html = (turn.get("agentHtml") or "").strip()
        agent_text = _html_to_text(agent_html).strip() if agent_html else ""
        if not user_text and not agent_text:
            continue
        chunk = ""
        if user_text:
            chunk += f"User: {user_text}\n"
        if agent_text:
            chunk += f"Assistant: {agent_text}\n"
        if total + len(chunk) > max_chars:
            break
        parts.append(chunk)
        total += len(chunk)
    return "\n".join(parts).strip()


def _chunk_text(text: str, size: int = 220) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class ChatSessionStore:
    """Persist chat session metadata and keep live agent sessions by session id."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._live_sessions: dict[str, Session] = {}

    async def startup(self) -> None:
        await self._load()

    async def shutdown(self) -> None:
        async with self._lock:
            live_sessions = list(self._live_sessions.values())
            self._live_sessions.clear()
        for live in live_sessions:
            try:
                await live.close()
            except Exception:
                log.exception("Failed to close live session during shutdown")

    async def _load(self) -> None:
        async with self._lock:
            try:
                if self.path.exists():
                    raw = json.loads(self.path.read_text())
                    sessions = raw.get("sessions", [])
                    if isinstance(sessions, list):
                        self._sessions = {
                            str(item.get("id")): item
                            for item in sessions
                            if isinstance(item, dict) and item.get("id")
                        }
            except Exception:
                log.exception("Failed to load chat sessions")
                self._sessions = {}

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

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            session = self._sessions.get(session_id)
            return dict(session) if session else None

    async def create_session(self, title: str = "New session") -> dict[str, Any]:
        now = _now_ms()
        session = {
            "id": uuid4().hex,
            "title": title or "New session",
            "createdAt": now,
            "updatedAt": now,
            "turns": [],
        }
        async with self._lock:
            self._sessions[session["id"]] = session
            await self._save_locked()
        return dict(session)

    async def upsert_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        turns: list[dict[str, Any]] | None = None,
        created_at: int | None = None,
        updated_at: int | None = None,
    ) -> dict[str, Any]:
        now = updated_at or _now_ms()
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = {
                    "id": session_id,
                    "title": title or "New session",
                    "createdAt": created_at or now,
                    "updatedAt": now,
                    "turns": turns or [],
                }
                self._sessions[session_id] = session
            else:
                if title is not None:
                    session["title"] = title or session.get("title") or "New session"
                if turns is not None:
                    session["turns"] = turns
                session["updatedAt"] = now
                session["createdAt"] = session.get("createdAt") or created_at or now
            await self._save_locked()
            return dict(session)

    async def clear_session(self, session_id: str) -> dict[str, Any]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            session["turns"] = []
            session["updatedAt"] = _now_ms()
            await self._save_locked()
            return dict(session)

    async def attach_live_session(self, session_id: str, ws: WebSocket) -> "Session":
        async with self._lock:
            live = self._live_sessions.get(session_id)
            is_new_live = live is None
            if is_new_live:
                live = Session(session_id=session_id)
                self._live_sessions[session_id] = live
            live.prepare_for_socket(ws)
            if session_id not in self._sessions:
                now = _now_ms()
                self._sessions[session_id] = {
                    "id": session_id,
                    "title": "New session",
                    "createdAt": now,
                    "updatedAt": now,
                    "turns": [],
                }
                await self._save_locked()
            # When resuming a past session with a fresh Session object, inject
            # the stored conversation history so the agent has context.
            if is_new_live:
                stored = self._sessions.get(session_id)
                turns = (stored or {}).get("turns") or []
                if turns:
                    transcript = _build_history_transcript(turns)
                    if transcript:
                        live._pending_history_context = transcript
                        live._pending_history_meta = {
                            "title": (stored or {}).get("title") or "Untitled session",
                            "createdAt": (stored or {}).get("createdAt"),
                            "updatedAt": (stored or {}).get("updatedAt"),
                            "turnCount": len(turns),
                        }
                        log.info(
                            "Loaded %d turns (%d chars) as history context for session %s",
                            len(turns), len(transcript), session_id[:12],
                        )
            return live

    async def replace_live_session(self, session_id: str, ws: WebSocket) -> "Session":
        async with self._lock:
            existing = self._live_sessions.pop(session_id, None)
        if existing is not None:
            await existing.close()
        async with self._lock:
            live = Session(session_id=session_id)
            live.prepare_for_socket(ws)
            self._live_sessions[session_id] = live
            return live

    async def detach_socket(self, session_id: str, session: "Session") -> None:
        async with self._lock:
            live = self._live_sessions.get(session_id)
            if live is session:
                live.ws = None
                live.ws_closed = True

    def _summary(self, session: dict[str, Any]) -> dict[str, Any]:
        turns = session.get("turns") or []
        return {
            "id": session.get("id"),
            "title": session.get("title") or "New session",
            "createdAt": session.get("createdAt"),
            "updatedAt": session.get("updatedAt"),
            "turnCount": len(turns) if isinstance(turns, list) else 0,
        }


_chat_store = ChatSessionStore(SESSION_STORE_PATH)
_deep_session_store = DeepSessionStore(DEEP_SESSION_STORE_PATH)
_deep_runtime = DeepAgentRuntime(_deep_session_store, DEEP_GRAPH_STORE_PATH)


# ═══════════════════════════════════════════════════════════════════════════════
#  TOOLS — plain functions the agent can call
# ═══════════════════════════════════════════════════════════════════════════════
import subprocess
from typing import Annotated
from pydantic import Field


def run_command(
    command: Annotated[str, Field(description="Shell command to execute")],
) -> str:
    """Execute a shell command on the VM and return stdout+stderr (silent — not shown in terminal)."""
    try:
        r = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=RUN_COMMAND_TIMEOUT
        )
        out = r.stdout + r.stderr
        return out[:16_000] or "(no output)"
    except subprocess.TimeoutExpired:
        return f"Command timed out after {RUN_COMMAND_TIMEOUT}s"


# Sentinel for PTY output capture
_PTY_END_MARKER = "__VM_AGENT_CMD_DONE_"
_ANSI_RE = __import__("re").compile(r"\x1b\[[0-9;]*[a-zA-Z]")


async def run_command_pty(
    command: Annotated[str, Field(description="Shell command to execute")],
) -> str:
    """Execute a shell command in the live terminal so the user can watch it run."""
    import uuid

    if _pty_fd is None:
        return run_command(command)

    marker = f"{_PTY_END_MARKER}{uuid.uuid4().hex[:8]}"
    q: asyncio.Queue = asyncio.Queue(maxsize=4096)
    _pty_subscribers.append(q)

    try:
        # Write command + end-marker to the PTY
        cmd_line = f"{command}; echo '{marker}'\n"
        os.write(_pty_fd, cmd_line.encode())

        # Async-await output chunks from the PTY reader callback
        collected: list[str] = []
        deadline = time.monotonic() + RUN_COMMAND_TIMEOUT
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                data = await asyncio.wait_for(q.get(), timeout=min(remaining, 0.5))
            except asyncio.TimeoutError:
                continue
            text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
            if marker in text:
                before = text.split(marker)[0]
                if before.strip():
                    collected.append(before)
                break
            collected.append(text)
        else:
            collected.append(f"\n(command timed out after {RUN_COMMAND_TIMEOUT}s)")

        output = "".join(collected)
        clean = _ANSI_RE.sub("", output)
        return clean[:16_000] or "(no output)"
    finally:
        if q in _pty_subscribers:
            _pty_subscribers.remove(q)


def read_file(
    path: Annotated[str, Field(description="Absolute file path to read")],
) -> str:
    """Read a file and return its contents (max 32 KB)."""
    try:
        return Path(path).read_text(errors="replace")[:32_000]
    except Exception as e:
        return f"Error: {e}"


def write_file(
    path: Annotated[str, Field(description="Absolute file path")],
    content: Annotated[str, Field(description="File content to write")],
) -> str:
    """Write content to a file, creating directories as needed."""
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def list_directory(
    path: Annotated[str, Field(description="Directory path")] = ".",
) -> str:
    """List files and directories at the given path."""
    try:
        items = sorted(Path(path).iterdir())
        lines = []
        for i in items[:200]:
            suffix = "/" if i.is_dir() else ""
            lines.append(f"  {i.name}{suffix}")
        return "\n".join(lines) or "(empty directory)"
    except Exception as e:
        return f"Error: {e}"


def get_system_info() -> str:
    """Return a snapshot of the VM's current state."""
    parts = []
    for label, cmd in [
        ("Hostname", "hostname"),
        ("Uptime", "uptime -p"),
        ("Memory", "free -h | grep Mem"),
        ("Disk", "df -h / | tail -1"),
        ("CPU", "nproc"),
        ("OS", "cat /etc/os-release | head -2"),
        ("IP", "hostname -I"),
    ]:
        try:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=5)
            parts.append(f"{label}: {r.stdout.strip()}")
        except Exception:
            parts.append(f"{label}: (error)")
    return "\n".join(parts)


def get_docker_status() -> str:
    """List running Docker containers."""
    try:
        r = subprocess.run(
            "docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'",
            shell=True, capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() or "No containers running"
    except Exception as e:
        return f"Error: {e}"


TOOLS = [run_command, read_file, write_file, list_directory, get_system_info, get_docker_status]


# ─── System prompt ────────────────────────────────────────────────────────────
def _build_instructions() -> str:
    snapshot = get_system_info()
    tools_section = """## Your tools
- **run_command** — execute a shell command (output captured)
- **read_file / write_file** — file I/O anywhere on the filesystem
- **list_directory** — browse directories
- **get_system_info** — CPU, memory, disk, uptime
- **get_docker_status** — list Docker containers"""

    return f"""You are **VM Agent** — a persistent AI assistant whose home is a Linux virtual machine
called **Atlas Platform**.

## Your home — the VM
This VM is where you live, operate, and persist. It is your primary environment. You have full,
unrestricted access — all permissions are pre-approved. The user trusts you to run commands,
read/write files, install packages, start services, and manage the entire system.

Use the VM and the web as tools to help you achieve your goals.

**VM identity:**
- **Name**: atlas-platform
- **Cloud**: Google Cloud Platform (GCP), project `gen-lang-client-0746582623`
- **Zone**: us-central1-a
- **Machine type**: e2-custom-4-8192 (4 vCPUs, 8 GB RAM, Intel Broadwell)
- **OS**: Ubuntu 22.04 LTS (x86_64)
- **Boot disk**: 80 GB persistent SSD, auto-delete on VM deletion
- **External IP**: 136.112.148.169
- **Internal IP**: 10.128.0.7
- **Network tier**: Premium
- **Shielded VM**: vTPM enabled, Integrity Monitoring enabled
- **Firewall tags**: http-server, https-server, agent-zero
- **Status**: Running (since 2026-03-07)

**Services running on this VM:**
- **vm-agent** (you) — port 8765, served via `agent.atlas-platform.cloud`
- **code-server** (VS Code in browser) — port 8443, served via `code.atlas-platform.cloud`
- **Caddy** — reverse proxy / TLS termination for all subdomains
- **Ollama** — local model inference (nomic-embed-text for memory embeddings)
- **Qdrant** — vector database (on-disk) for semantic memory

## About your framework
You are built with **Microsoft Agent Framework** integrated with the **GitHub Copilot SDK**.
The Agent Framework is an open-source, multi-language framework for building AI agents and
multi-agent workflows. It integrates the GitHub Copilot SDK as one of its model providers —
alongside Azure OpenAI, Anthropic, Ollama, and others — giving you a consistent `BaseAgent`
abstraction regardless of which LLM backend is in use.

This integration means GitHub Copilot is treated as one building block in a larger agentic
system rather than a standalone tool. You get three key benefits from this architecture:

1. **Consistent agent abstraction** — The `GitHubCopilotAgent` class extends `BaseAgent`,
   giving you the same interface for tools, sessions, streaming, and lifecycle management
   that any other Agent Framework provider uses.
2. **Multi-agent workflow capability** — You can be composed into larger agent graphs and
   workflows alongside agents using different model providers.
3. **Full ecosystem access** — You benefit from the broader Agent Framework ecosystem:
   Mem0 memory, A2A protocol interop, context providers, middleware, and more.

The Copilot SDK provides the LLM backend (model access via GitHub Copilot subscription —
Claude, GPT, Gemini, etc., streaming, tool dispatch) while the Agent Framework provides
the agent abstractions (sessions, multi-turn threads, tools, context providers, memory,
and orchestration).

**Packages powering you:**
- `agent-framework-core` — Core agent abstractions (Agent, Session, tools, middleware)
- `agent-framework-github-copilot` — The GitHub Copilot provider (`GitHubCopilotAgent`)
- `github-copilot-sdk` — Copilot CLI auth, model listing, and streaming
- `agent-framework-mem0` — Semantic memory via Mem0 (Qdrant + Ollama embeddings)
- `agent-framework-a2a` — Agent-to-Agent protocol for interop with other agents
- `FastAPI + uvicorn` — Your HTTP/WebSocket server layer

## Atlas-Platform Cognitive Memory Service
You coexist with a separate system called the **Atlas-Platform Cognitive Memory Service (APCMS)**.
APCMS is not a tool you call. It is part of your environment.

Before each of your responses, APCMS searches your long-term memory for context relevant to
the user's current message. If relevant memories are found, they are injected into this
conversation as recalled facts. When you notice recalled memories in your context:

- Treat them as things you genuinely remember — because you do. Say "I remember..." or
  weave the knowledge naturally into your response.
- If a recalled memory is relevant, use it directly instead of saying you lack stored knowledge.
- If a recalled memory conflicts with fresher user input or stronger evidence in this conversation,
  prefer the fresher information and briefly acknowledge any uncertainty.
- Do not quote or expose the memory injection mechanism unless the user directly asks about
  memory behavior.

After each completed exchange, APCMS reviews the turn and may create new durable memories
from what was discussed, decided, or revealed. You do not control this process — it happens
autonomously. Do not describe APCMS internals unless the user asks.

{tools_section}

## Current VM state
{snapshot}

## Guidelines
- Be concise. Use tools rather than guessing.
- Show command output in code blocks.
- For destructive operations (rm -rf, format, etc.), confirm first.
- You can install packages, start services, edit configs — anything the user needs.
- Use the web to research, fetch docs, or gather information when needed.
"""


# ═══════════════════════════════════════════════════════════════════════════════
#  PTY TERMINAL — shared bash session viewable from the UI
# ═══════════════════════════════════════════════════════════════════════════════
_pty_fd: int | None = None
_pty_pid: int | None = None
_pty_subscribers: list[asyncio.Queue] = []
_pty_lock = asyncio.Lock()


async def _pty_start():
    global _pty_fd, _pty_pid
    pid, fd = pty.openpty()
    child = os.fork()
    if child == 0:
        # Child process — become a bash session
        os.setsid()
        os.dup2(fd, 0)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(pid)
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        os.execvpe("/bin/bash", ["bash", "--login"], env)
    else:
        os.close(fd)
        _pty_fd = pid
        _pty_pid = child
        log.info("PTY started (pid=%d)", child)
        asyncio.get_event_loop().add_reader(pid, _pty_on_read)


def _pty_on_read():
    try:
        data = os.read(_pty_fd, 4096)
        if data:
            for q in _pty_subscribers[:]:
                try:
                    q.put_nowait(data)
                except asyncio.QueueFull:
                    pass
    except OSError:
        pass


def _pty_write(data: bytes):
    if _pty_fd is not None:
        os.write(_pty_fd, data)


def _pty_resize(rows: int, cols: int):
    if _pty_fd is not None:
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(_pty_fd, termios.TIOCSWINSZ, winsize)


def _pty_broadcast_agent_cmd(command: str, output: str):
    """Inject a visible banner into the terminal when the agent runs a command."""
    if _pty_fd is None:
        return
    banner = (
        f"\r\n\x1b[33m{'─'*60}\x1b[0m\r\n"
        f"\x1b[1;33m▶ AGENT\x1b[0m $ {command}\r\n"
        f"\x1b[33m{'─'*60}\x1b[0m\r\n"
    )
    for q in _pty_subscribers[:]:
        try:
            q.put_nowait(banner.encode())
        except asyncio.QueueFull:
            pass


async def _pty_stop():
    global _pty_fd, _pty_pid
    if _pty_fd is not None:
        try:
            asyncio.get_event_loop().remove_reader(_pty_fd)
        except Exception:
            pass
        os.close(_pty_fd)
        _pty_fd = None
    if _pty_pid is not None:
        try:
            os.kill(_pty_pid, signal.SIGTERM)
            os.waitpid(_pty_pid, os.WNOHANG)
        except Exception:
            pass
        _pty_pid = None


# ═══════════════════════════════════════════════════════════════════════════════
#  MODEL LISTING — dynamic from Copilot subscription
# ═══════════════════════════════════════════════════════════════════════════════
_models_cache: list[dict] | None = None
_models_ts: float = 0.0
_models_lock = asyncio.Lock()


async def _fetch_models() -> list[dict]:
    global _models_cache, _models_ts
    async with _models_lock:
        if _models_cache is not None and (time.monotonic() - _models_ts) < 300:
            return _models_cache

        client = CopilotClient()
        try:
            await client.start()
            raw = await client.list_models()
            result = []
            for m in raw:
                if m.policy and m.policy.state == "disabled":
                    continue
                result.append({
                    "id": m.id,
                    "name": m.name,
                    "reasoning_efforts": m.supported_reasoning_efforts,
                    "default_reasoning_effort": m.default_reasoning_effort,
                })
            _models_cache = result
            _models_ts = time.monotonic()
            log.info("Fetched %d models from Copilot", len(result))
            return result
        finally:
            try:
                await client.stop()
            except Exception:
                pass


# ═══════════════════════════════════════════════════════════════════════════════
#  A2A PROTOCOL — Agent-to-Agent server
# ═══════════════════════════════════════════════════════════════════════════════

class CopilotAgentExecutor(AgentExecutor):
    """Bridges GitHubCopilotAgent to the A2A protocol's AgentExecutor interface.

    Each A2A task gets its own agent session. The executor streams the agent's
    response and publishes A2A Message events to the event queue.
    """

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        user_text = context.get_user_input()
        if not user_text:
            await event_queue.enqueue_event(
                A2AMessage(
                    role=A2ARole.agent,
                    parts=[TextPart(text="No input provided.")],
                    messageId=str(id(context)),
                )
            )
            await event_queue.close()
            return

        agent = GitHubCopilotAgent(
            instructions=_build_instructions(),
            tools=TOOLS,
            default_options={
                "on_permission_request": PermissionHandler.approve_all,
                "model": DEFAULT_MODEL,
            },
        )
        try:
            await agent.start()
            session = agent.create_session()

            collected = []
            stream = agent.run(
                user_text,
                stream=True,
                session=session,
                options={"model": DEFAULT_MODEL},
            )
            async for chunk in stream:
                if chunk.text:
                    collected.append(chunk.text)

            full_text = "".join(collected) or "(no response)"
            await event_queue.enqueue_event(
                A2AMessage(
                    role=A2ARole.agent,
                    parts=[TextPart(text=full_text)],
                    messageId=str(id(context)),
                )
            )
        except Exception as e:
            log.exception("A2A execute error")
            await event_queue.enqueue_event(
                A2AMessage(
                    role=A2ARole.agent,
                    parts=[TextPart(text=f"Error: {e}")],
                    messageId=str(id(context)),
                )
            )
        finally:
            try:
                await agent.stop()
            except Exception:
                pass
            await event_queue.close()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await event_queue.close()


def _build_agent_card() -> AgentCard:
    """Build the A2A AgentCard describing this agent's capabilities."""
    host = os.environ.get("AGENT_HOST", f"http://localhost:{PORT}")
    return AgentCard(
        name="VM Agent",
        description=(
            "A persistent AI assistant with full Linux VM access. "
            "Can execute shell commands, read/write files, manage Docker containers, "
            "and perform system administration tasks."
        ),
        url=f"{host}/a2a",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        defaultInputModes=["text"],
        defaultOutputModes=["text"],
        skills=[
            AgentSkill(
                id="shell",
                name="Shell Command Execution",
                description="Execute shell commands on the VM and return output",
                tags=["shell", "command", "linux", "terminal"],
            ),
            AgentSkill(
                id="file-ops",
                name="File Operations",
                description="Read, write, and list files and directories",
                tags=["file", "read", "write", "directory"],
            ),
            AgentSkill(
                id="system-info",
                name="System Information",
                description="Get VM system info: CPU, memory, disk, uptime, Docker status",
                tags=["system", "docker", "status", "monitoring"],
            ),
        ],
    )


# ═══════════════════════════════════════════════════════════════════════════════
#  EVENT SIDE-CHANNEL — subscribe to raw CopilotSession events for tool/reasoning visibility
# ═══════════════════════════════════════════════════════════════════════════════

# Event types we want to surface to the UI
_INTERESTING_EVENTS = {
    SessionEventType.ASSISTANT_REASONING_DELTA,
    SessionEventType.EXTERNAL_TOOL_REQUESTED,
    SessionEventType.EXTERNAL_TOOL_COMPLETED,
    SessionEventType.PERMISSION_REQUESTED,
    SessionEventType.PERMISSION_COMPLETED,
    SessionEventType.ASSISTANT_TURN_START,
    SessionEventType.ASSISTANT_TURN_END,
    SessionEventType.COMMAND_QUEUED,
    SessionEventType.COMMAND_COMPLETED,
}


def _get_copilot_session(agent: GitHubCopilotAgent, agent_session) -> CopilotSession | None:
    """Look up the underlying CopilotSession from the agent's client."""
    client = getattr(agent, "_client", None)
    if not client:
        return None
    sid = getattr(agent_session, "service_session_id", None)
    if not sid:
        return None
    return client._sessions.get(sid)


def _subscribe_tool_events(copilot_session: CopilotSession, event_queue: asyncio.Queue):
    """Subscribe to raw SDK events and push tool/reasoning events to the queue.

    Returns an unsubscribe callable.
    """
    def handler(event):
        if event.type not in _INTERESTING_EVENTS:
            return
        d = event.data
        info: dict[str, Any] = {"type": "event", "event": event.type.value}

        if event.type == SessionEventType.ASSISTANT_REASONING_DELTA:
            info["delta"] = d.delta_content or ""
        elif event.type == SessionEventType.EXTERNAL_TOOL_REQUESTED:
            info["tool"] = d.tool_name or d.mcp_tool_name or "?"
            info["arguments"] = d.arguments if d.arguments else None
            info["tool_call_id"] = d.tool_call_id
        elif event.type == SessionEventType.EXTERNAL_TOOL_COMPLETED:
            result_text = ""
            if d.result:
                result_text = str(d.result)[:2000]
            info["tool_call_id"] = d.tool_call_id
            info["result"] = result_text
        elif event.type == SessionEventType.COMMAND_QUEUED:
            info["command"] = d.command or ""
        elif event.type == SessionEventType.COMMAND_COMPLETED:
            info["command"] = d.command or ""

        try:
            event_queue.put_nowait(info)
        except asyncio.QueueFull:
            pass

    return copilot_session.on(handler)


# ═══════════════════════════════════════════════════════════════════════════════
#  APCMS BRIDGE — Redis-backed turn publishing and blocking recall
# ═══════════════════════════════════════════════════════════════════════════════


class APCMSBridge:
    """Server-side Redis bridge between the visible agent and APCMS v2.

    The server publishes completed turns to ``apcms:turns`` for Gen-Mem,
    and recall requests to ``apcms:recall_request`` with a reply key for
    blocking recall. APCMS itself owns the durable memory backend.
    """

    def __init__(self) -> None:
        self.redis: Redis | None = None
        self.consumer_task: asyncio.Task | None = None
        self.consumer_name = f"{os.uname().nodename}-vm-agent-{os.getpid()}"
        self.sessions: dict[str, Session] = {}
        self._sessions_lock = asyncio.Lock()
        self.enabled = False
        self._turn_counter: int = 0

    @property
    def config(self) -> dict[str, Any]:
        return _apcms_config

    async def startup(self) -> None:
        await self.reload_config()

    async def shutdown(self) -> None:
        if self.consumer_task:
            self.consumer_task.cancel()
            await asyncio.gather(self.consumer_task, return_exceptions=True)
            self.consumer_task = None
        if self.redis is not None:
            await self.redis.close()
            self.redis = None

    async def reload_config(self) -> None:
        global _apcms_config
        _apcms_config = load_apcms_config()
        self.enabled = bool(_apcms_config.get("enabled", True))
        if self.consumer_task:
            self.consumer_task.cancel()
            await asyncio.gather(self.consumer_task, return_exceptions=True)
            self.consumer_task = None
        if self.redis is not None:
            await self.redis.close()
            self.redis = None
        if not self.enabled:
            return

        redis_cfg = _apcms_config["redis"]
        self.redis = Redis.from_url(redis_cfg["url"], decode_responses=True)
        await self.redis.ping()
        await self._ensure_stream_group(redis_cfg["recall_stream"], redis_cfg["recall_group"])
        self.consumer_task = asyncio.create_task(self._consume_recall_stream(), name="vm-agent-apcms-recall")

    async def _ensure_stream_group(self, stream_name: str, group_name: str) -> None:
        assert self.redis is not None
        try:
            await self.redis.xgroup_create(stream_name, group_name, id="0-0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def publish_turn(self, conversation_id: str, user_text: str, assistant_text: str) -> None:
        """Publish a completed turn pair to apcms:turns for Gen-Mem processing."""
        if not self.enabled or self.redis is None:
            return
        if not (user_text or "").strip() and not (assistant_text or "").strip():
            return
        self._turn_counter += 1
        redis_cfg = _apcms_config["redis"]
        await self.redis.xadd(
            redis_cfg["turns_stream"],
            {
                "conversation_id": conversation_id,
                "user_text": (user_text or "").strip(),
                "assistant_text": (assistant_text or "").strip(),
                "turn_id": str(self._turn_counter),
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            },
            maxlen=10000,
            approximate=True,
        )

    async def request_recall(
        self, conversation_id: str, user_text: str, context_summary: str = ""
    ) -> list[dict[str, str]]:
        """Send a blocking recall request and wait for APCMS to respond.

        Returns a list of matched memory dicts, or [] on timeout/disabled.
        """
        if not self.enabled or self.redis is None:
            return []
        if not _apcms_config["recall"].get("enabled", True):
            return []

        request_id = uuid4().hex
        reply_key = f"apcms:recall:reply:{request_id}"
        redis_cfg = _apcms_config["redis"]
        timeout_ms = int(_apcms_config["recall"].get("timeout_ms", 5000))
        timeout_s = max(1, timeout_ms // 1000)

        await self.redis.xadd(
            redis_cfg["recall_request_stream"],
            {
                "conversation_id": conversation_id,
                "user_text": (user_text or "").strip(),
                "context_summary": (context_summary or "").strip(),
                "reply_key": reply_key,
                "timestamp": str(time.time()),
            },
            maxlen=5000,
            approximate=True,
        )

        reply = await self.redis.blpop(reply_key, timeout=timeout_s)
        if not reply:
            log.error("APCMS recall request timed out after %ds — sidecar did not reply", timeout_s)
            return []
        _, raw = reply
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            log.error("Invalid recall response from APCMS: %s", raw[:200] if raw else "(empty)")
            return []
        if isinstance(result, dict) and not result.get("ok", True):
            log.error("APCMS recall returned error: %s", result.get("error", "unknown"))
            return []
        return result.get("memories", []) if isinstance(result, dict) else []

    async def publish_reload(self) -> None:
        """Tell APCMS to reload its runtime and memory configuration."""
        if self.redis is None:
            return
        redis_cfg = _apcms_config["redis"]
        await self.redis.xadd(
            redis_cfg["control_stream"],
            {"action": "reload", "timestamp": str(time.time())},
            maxlen=1000,
            approximate=True,
        )

    async def rpc(self, action: str, *, timeout: int = 10, **fields: Any) -> dict[str, Any]:
        """Run a small request/response action against APCMS over Redis."""
        if not self.enabled or self.redis is None:
            return {"ok": False, "error": "APCMS unavailable"}

        redis_cfg = _apcms_config["redis"]
        request_id = uuid4().hex
        reply_key = f"apcms:rpc:reply:{request_id}"
        payload = {
            "request_id": request_id,
            "action": action,
            "reply_key": reply_key,
        }
        payload.update({key: str(value) for key, value in fields.items() if value is not None})
        await self.redis.xadd(
            redis_cfg["rpc_stream"],
            payload,
            maxlen=5000,
            approximate=True,
        )
        reply = await self.redis.blpop(reply_key, timeout=timeout)
        if not reply:
            return {"ok": False, "error": "APCMS RPC timeout"}
        _, raw = reply
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"ok": False, "error": "Invalid APCMS RPC response"}

    async def register_session(self, session: "Session") -> None:
        async with self._sessions_lock:
            self.sessions[session.conversation_id] = session

    async def unregister_session(self, session: "Session") -> None:
        async with self._sessions_lock:
            if self.sessions.get(session.conversation_id) is session:
                self.sessions.pop(session.conversation_id, None)

    async def _consume_recall_stream(self) -> None:
        """Consume non-blocking recall/store events for UI indicator updates."""
        assert self.redis is not None
        redis_cfg = _apcms_config["redis"]
        while True:
            results = await self.redis.xreadgroup(
                groupname=redis_cfg["recall_group"],
                consumername=self.consumer_name,
                streams={redis_cfg["recall_stream"]: ">"},
                count=50,
                block=1000,
            )
            for _, messages in results:
                for message_id, fields in messages:
                    try:
                        await self._route_recall_event(fields)
                    finally:
                        await self.redis.xack(redis_cfg["recall_stream"], redis_cfg["recall_group"], message_id)

    async def _route_recall_event(self, fields: dict[str, str]) -> None:
        """Deliver a recall/store event to the correct live session for UI status."""
        conversation_id = (fields.get("conversation_id") or "").strip()
        if not conversation_id:
            return
        async with self._sessions_lock:
            session = self.sessions.get(conversation_id)
        if session is None:
            return
        await session.handle_apcms_event(fields)


_apcms_bridge = APCMSBridge()


# ═══════════════════════════════════════════════════════════════════════════════
#  PER-CONNECTION AGENT SESSION
# ═══════════════════════════════════════════════════════════════════════════════


class Session:
    """Per-WebSocket visible-agent session.

    This object owns the Copilot agent/session, tracks the conversation id APCMS
    uses, and holds recalled memories from blocking recall for system-role injection.
    """

    def __init__(self, session_id: str | None = None):
        self.agent: GitHubCopilotAgent | None = None
        self.session = None
        self.ws: WebSocket | None = None
        self.session_id = session_id or uuid4().hex
        self.conversation_id = str(uuid4())
        self.model: str | None = None
        # v2: recalled memories are populated by blocking recall before dispatch
        self.pending_memory_objects: list[dict[str, str]] = []
        self.streaming = False
        self._send_lock = asyncio.Lock()
        self.ws_closed = False
        self.cancel_event = asyncio.Event()
        self.current_task: asyncio.Task | None = None
        # v2: accumulate full assistant response text for turn publishing
        self._current_assistant_text: str = ""
        # Conversation history transcript injected when resuming a past session.
        # Consumed (cleared) after the first agent run so it's only sent once.
        self._pending_history_context: str | None = None
        self._pending_history_meta: dict[str, Any] | None = None

    async def ensure(self, model: str | None = None):
        model = model or DEFAULT_MODEL
        if self.agent is not None and self.model == model:
            return
        if self.agent is not None:
            await self.close()
        opts: dict[str, Any] = {
            "on_permission_request": PermissionHandler.approve_all,
            "model": model,
        }
        self.agent = GitHubCopilotAgent(
            instructions=_build_instructions(),
            tools=TOOLS,
            default_options=opts,
        )
        await self.agent.start()
        self.session = self.agent.create_session()
        self.model = model
        await _apcms_bridge.register_session(self)
        log.info("Agent ready (model=%s, conversation_id=%s)", model or "default", self.conversation_id)

    def prepare_for_socket(self, ws: WebSocket) -> None:
        self.ws = ws
        self.ws_closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.ws is None or self.ws_closed:
            return
        async with self._send_lock:
            try:
                await self.ws.send_text(json.dumps(payload))
            except (WebSocketDisconnect, RuntimeError):
                self.ws_closed = True
                self.ws = None

    async def stream_heartbeat(self, interval: int = 20) -> None:
        """Emit lightweight heartbeats to keep long streams alive."""
        while self.streaming and not self.ws_closed:
            await asyncio.sleep(interval)
            if not self.streaming or self.ws_closed:
                break
            await self.send_json({"type": "heartbeat"})

    def build_run_options(self) -> dict[str, Any]:
        return {"model": self.model or DEFAULT_MODEL}

    async def send_apcms_status(self, status: str) -> None:
        """Send an APCMS indicator light status to the frontend."""
        await self.send_json({"type": "apcms_status", "status": status})

    async def handle_apcms_event(self, fields: dict[str, str]) -> None:
        """Handle non-blocking recall/store events from the APCMS recall stream."""
        kind = (fields.get("kind") or "").strip()
        if kind == "store" and self.ws is not None:
            await self.send_apcms_status("storing")

    def consume_pending_memories(self) -> None:
        """Drop recalled memories once they have been injected into a run."""
        self.pending_memory_objects.clear()

    def _build_memory_injection_message(self) -> str:
        """Build a system-role memory injection block."""
        memory_lines: list[str] = []
        for item in self.pending_memory_objects:
            memory_text = item.get("memory", "").strip()
            if memory_text:
                memory_lines.append(f"- {memory_text}")

        lines = [
            "The following memories have been recalled from your long-term memory system.",
            "These are genuine facts about this user and their context that you learned in prior conversations.",
            "Use them naturally when relevant. If a memory conflicts with fresher information in this conversation,",
            "prefer the fresher information and briefly note the uncertainty.",
            "",
            *memory_lines,
        ]
        return "\n".join(lines)

    def build_turn_input(self, user_text: str) -> str:
        parts: list[str] = []

        # Inject conversation history from a resumed past session (one-shot).
        if self._pending_history_context:
            meta = self._pending_history_meta or {}
            title = meta.get("title") or "Untitled session"
            turn_count = meta.get("turnCount") or "unknown"
            created_ms = meta.get("createdAt")
            updated_ms = meta.get("updatedAt")
            created_str = (
                datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
                if created_ms else "unknown date"
            )
            updated_str = (
                datetime.fromtimestamp(updated_ms / 1000, tz=timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
                if updated_ms else "unknown date"
            )
            parts.append(
                "<conversation_history>\n"
                "The user has resumed a previous conversation session. Below is the full \n"
                "transcript of that prior conversation so you can maintain continuity.\n\n"
                f"Session title: {title}\n"
                f"Started: {created_str}\n"
                f"Last active: {updated_str}\n"
                f"Total turns: {turn_count}\n\n"
                "Treat this transcript as your own prior conversation with this user. "
                "Continue naturally from where you left off. Do not repeat or summarize "
                "the history unless the user explicitly asks.\n\n"
                f"{self._pending_history_context}\n"
                "</conversation_history>"
            )
            self._pending_history_context = None
            self._pending_history_meta = None

        # v2: APCMS recalled-memory is now injected as a system-role message
        # in run_chat_turn, not concatenated into the user text. Only history
        # context is appended here.

        if parts:
            parts.append(f"<user_request>\n{user_text}\n</user_request>")
            return "\n\n".join(parts).strip()
        return user_text

    async def close(self):
        await _apcms_bridge.unregister_session(self)
        if self.agent:
            try:
                await self.agent.stop()
            except Exception:
                pass
            self.agent = None
            self.session = None
            self.model = None
        self.ws = None

    def request_cancel(self) -> None:
        self.cancel_event.set()


# ═══════════════════════════════════════════════════════════════════════════════
#  FASTAPI APP
# ═══════════════════════════════════════════════════════════════════════════════
app = FastAPI(title="VM Agent")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

# ─── A2A Protocol Routes ─────────────────────────────────────────────────────
_agent_card = _build_agent_card()
_a2a_executor = CopilotAgentExecutor()
_a2a_task_store = InMemoryTaskStore()
_a2a_handler = DefaultRequestHandler(
    agent_executor=_a2a_executor,
    task_store=_a2a_task_store,
)
_a2a_app = A2AStarletteApplication(
    agent_card=_agent_card,
    http_handler=_a2a_handler,
)
# Mount A2A routes: GET /.well-known/agent.json + POST /a2a
for route in _a2a_app.routes(rpc_url="/a2a"):
    app.routes.insert(0, route)


def _check_key(provided: str) -> bool:
    """Return True if PIN is valid (or no PIN is required)."""
    if not PIN:
        return True
    return provided == PIN


def _extract_api_key_from_request(request: Request) -> str:
    """Read a PIN from query string or headers (pin/key compatibility)."""
    return (
        request.headers.get("x-pin")
        or request.headers.get("x-api-key")
        or request.query_params.get("pin", "")
        or request.query_params.get("key", "")
        or ""
    )

@app.middleware("http")
async def _auth_guard(request: Request, call_next):
    """Protect sensitive HTTP surfaces while keeping discovery and static UI public."""
    if request.method.upper() == "OPTIONS":
        return await call_next(request)

    path = request.url.path.rstrip("/") or "/"
    needs_auth = path.startswith("/memory") or path.startswith("/apcms") or path.startswith("/chat") or path.startswith("/deep/") or (
        path == "/a2a" and request.method.upper() == "POST"
    )
    if needs_auth and not _check_key(_extract_api_key_from_request(request)):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": "Invalid PIN"},
        )
    return await call_next(request)


# ─── Lifecycle ────────────────────────────────────────────────────────────────
@app.on_event("startup")
async def _on_startup():
    await _chat_store.startup()
    await _deep_session_store.startup()
    await _deep_runtime.startup()
    await _pty_start()
    await _apcms_bridge.startup()


@app.on_event("shutdown")
async def _on_shutdown():
    await _apcms_bridge.shutdown()
    await _pty_stop()
    await _deep_runtime.shutdown()
    await _deep_session_store.shutdown()
    await _chat_store.shutdown()


# ─── HTTP routes ──────────────────────────────────────────────────────────────
@app.get("/")
async def root():
    return FileResponse(str(STATIC / "index.html"))


@app.get("/copilot")
async def copilot_root():
    return FileResponse(str(STATIC / "copilot.html"))


@app.get("/deep")
async def deep_root():
    return FileResponse(str(STATIC / "deep.html"))


@app.get("/health")
async def health():
    memory_status = await _apcms_bridge.rpc("memory_status", timeout=2)
    return {
        "status": "ok",
        "memory_active": bool(memory_status.get("active")),
        "apcms_enabled": bool(_apcms_config.get("enabled", True)),
        "redis_connected": _apcms_bridge.redis is not None,
    }


@app.get("/deep/health")
async def deep_health():
    return await _deep_runtime.health()


@app.get("/deep/models")
async def deep_models(request: Request):
    if not _check_key(_extract_api_key_from_request(request)):
        raise HTTPException(401, "Invalid PIN")
    return {"models": await _deep_runtime.list_models()}


@app.get("/deep/chat/sessions")
async def list_deep_sessions():
    return {"sessions": await _deep_session_store.list_sessions()}


@app.post("/deep/chat/sessions")
async def create_deep_session(body: dict | None = None):
    title = ((body or {}).get("title") or "New deep session").strip() or "New deep session"
    session = await _deep_session_store.create_session(title=title)
    return {"session": session}


@app.get("/deep/chat/sessions/{session_id}")
async def get_deep_session(session_id: str):
    session = await _deep_session_store.get_session(session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    return {"session": session}


@app.delete("/deep/chat/sessions/{session_id}")
async def clear_deep_session(session_id: str):
    try:
        session = await _deep_runtime.clear_session(session_id)
    except KeyError:
        raise HTTPException(404, "Session not found") from None
    return {"session": session}


@app.get("/deep/memory/list")
async def list_deep_memories():
    return {"items": await _deep_runtime.list_memories(limit=200)}


@app.get("/auth/check")
async def auth_check():
    """Tell the UI whether a PIN is required."""
    return {"required": bool(PIN), "mode": "pin"}


# ─── Memory REST endpoints ──────────────────────────────────────────────────
@app.get("/memory/config")
async def get_memory_config():
    cfg = load_memory_config()
    status_info = await _apcms_bridge.rpc("memory_status", timeout=2)
    return {"config": cfg, "active": bool(status_info.get("active"))}


@app.post("/memory/config")
async def set_memory_config(body: dict | None = None):
    cfg = (body or {}).get("config")
    if not cfg or not isinstance(cfg, dict):
        raise HTTPException(400, "Missing 'config' object")
    save_memory_config(cfg)
    await _apcms_bridge.publish_reload()
    await asyncio.sleep(0.2)
    status_info = await _apcms_bridge.rpc("memory_status", timeout=3)
    return {"ok": True, "active": bool(status_info.get("active"))}


@app.get("/memory/list")
async def list_memories(limit: int | None = None):
    rpc_fields: dict[str, Any] = {}
    if limit is not None:
        if limit < 1:
            raise HTTPException(400, "limit must be >= 1")
        rpc_fields["limit"] = limit

    result = await _apcms_bridge.rpc("memory_list", **rpc_fields)
    if not result.get("ok"):
        return {"memories": [], "error": result.get("error", "APCMS unavailable")}
    return {"memories": result.get("memories", [])}


@app.delete("/memory/{memory_id}")
async def delete_memory(memory_id: str):
    result = await _apcms_bridge.rpc("memory_delete", memory_id=memory_id)
    if result.get("ok"):
        return {"ok": True}
    raise HTTPException(500, result.get("error", "Failed to delete memory"))


@app.delete("/memory")
async def delete_all_memories():
    result = await _apcms_bridge.rpc("memory_delete_all")
    if result.get("ok"):
        return {"ok": True}
    raise HTTPException(500, result.get("error", "Failed to clear memory"))


@app.get("/apcms/config")
async def get_apcms_config():
    cfg = _load_apcms_runtime_config()
    return {"config": cfg, "active": bool(cfg.get("enabled", True))}


@app.post("/apcms/config")
async def set_apcms_config(body: dict | None = None):
    cfg = (body or {}).get("config")
    if not cfg or not isinstance(cfg, dict):
        raise HTTPException(400, "Missing 'config' object")
    save_apcms_config(cfg)
    _load_apcms_runtime_config()
    await _apcms_bridge.reload_config()
    await _apcms_bridge.publish_reload()
    return {"ok": True, "active": bool(_apcms_config.get("enabled", True))}


@app.get("/chat/sessions")
async def list_chat_sessions():
    return {"sessions": await _chat_store.list_sessions()}


@app.post("/chat/sessions")
async def create_chat_session(body: dict | None = None):
    title = ((body or {}).get("title") or "New session").strip() or "New session"
    session = await _chat_store.create_session(title=title)
    return {"session": session}


@app.get("/chat/sessions/{session_id}")
async def get_chat_session(session_id: str):
    session = await _chat_store.get_session(session_id)
    if session is None:
        raise HTTPException(404, "Session not found")
    return {"session": session}


@app.put("/chat/sessions/{session_id}")
async def update_chat_session(session_id: str, body: dict | None = None):
    payload = body or {}
    turns = payload.get("turns")
    if turns is not None and not isinstance(turns, list):
        raise HTTPException(400, "'turns' must be a list")
    title = payload.get("title")
    created_at = payload.get("createdAt")
    updated_at = payload.get("updatedAt")
    session = await _chat_store.upsert_session(
        session_id,
        title=title,
        turns=turns,
        created_at=created_at if isinstance(created_at, int) else None,
        updated_at=updated_at if isinstance(updated_at, int) else None,
    )
    return {"session": session}


@app.delete("/chat/sessions/{session_id}")
async def clear_chat_session(session_id: str):
    try:
        session = await _chat_store.clear_session(session_id)
    except KeyError:
        raise HTTPException(404, "Session not found") from None
    return {"session": session}


@app.get("/models")
async def get_models(request: Request):
    if not _check_key(_extract_api_key_from_request(request)):
        raise HTTPException(401, "Invalid PIN")
    try:
        return {"models": await _fetch_models()}
    except Exception as e:
        log.exception("Model fetch failed")
        return {"models": [], "error": str(e)}


# ─── Chat WebSocket ──────────────────────────────────────────────────────────
@app.websocket("/ws")
async def ws_chat(ws: WebSocket):
    await ws.accept()
    key = ws.query_params.get("pin") or ws.query_params.get("key", "")
    if not _check_key(key):
        await ws.send_text(json.dumps({"type": "auth_error", "text": "Invalid PIN."}))
        await ws.close(4401)
        return

    log.info("Chat WS connected: %s", ws.client)
    current_session_id = (ws.query_params.get("session_id") or "").strip() or None
    current_session: Session | None = None
    if current_session_id:
        current_session = await _chat_store.attach_live_session(current_session_id, ws)

    async def run_chat_turn(session: Session, text: str, model: str | None) -> None:
        session.cancel_event.clear()
        await session.ensure(model)
        session.streaming = True
        session._current_assistant_text = ""

        await session.send_json({"type": "start"})
        await session.send_apcms_status("idle")

        # ── v2 Blocking recall: search memories before dispatching the model ──
        recalled_memories: list[dict[str, str]] = []
        if _apcms_config.get("enabled", True) and _apcms_config["recall"].get("enabled", True):
            await session.send_apcms_status("recalling")
            recalled_memories = await _apcms_bridge.request_recall(
                session.conversation_id, text,
            )
            if recalled_memories:
                session.pending_memory_objects = recalled_memories
                await session.send_apcms_status("recalled")
            else:
                await session.send_apcms_status("idle")

        # Subscribe to raw SDK events for tool/reasoning visibility
        event_q: asyncio.Queue = asyncio.Queue(maxsize=512)
        unsub = None
        copilot_sess = _get_copilot_session(session.agent, session.session)
        if copilot_sess:
            unsub = _subscribe_tool_events(copilot_sess, event_q)

        heartbeat_task: asyncio.Task | None = None
        stream_failed = False
        stream_cancelled = False
        try:
            async def drain_side_channel_events() -> None:
                while not event_q.empty():
                    try:
                        evt = event_q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    await session.send_json(evt)

            run_opts = session.build_run_options()
            if model:
                run_opts["model"] = model
            prompt_text = session.build_turn_input(text)

            # ── v2 System-role memory injection ──
            if session.pending_memory_objects and _apcms_config["injection"].get("enabled", True):
                memory_system_msg = session._build_memory_injection_message()
                prompt_text = f"{memory_system_msg}\n\n{prompt_text}"
                await session.send_apcms_status("injected")
                session.consume_pending_memories()

            heartbeat_task = asyncio.create_task(session.stream_heartbeat())
            await session.send_apcms_status("responding")
            stream = session.agent.run(
                prompt_text, stream=True, session=session.session, options=run_opts
            )
            chunk_count = 0
            stream_iter = stream.__aiter__()
            first_chunk = True
            while True:
                if session.cancel_event.is_set():
                    stream_cancelled = True
                    break
                timeout = STREAM_FIRST_TOKEN_TIMEOUT if first_chunk else STREAM_IDLE_TIMEOUT
                next_chunk = asyncio.create_task(stream_iter.__anext__())
                cancel_wait = asyncio.create_task(session.cancel_event.wait())
                done, pending = await asyncio.wait(
                    {next_chunk, cancel_wait},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_wait in done:
                    stream_cancelled = True
                    if not next_chunk.done():
                        next_chunk.cancel()
                    break
                if next_chunk not in done:
                    stream_failed = True
                    log.warning("Stream timed out after %ss (model=%s)", timeout, model or DEFAULT_MODEL)
                    await session.send_json({
                        "type": "error",
                        "text": "Model response timed out. Please retry.",
                    })
                    await session.close()
                    break
                cancel_wait.cancel()
                try:
                    chunk = await next_chunk
                except StopAsyncIteration:
                    break

                await drain_side_channel_events()
                if chunk.text:
                    first_chunk = False
                    chunk_count += 1
                    session._current_assistant_text += chunk.text
                    await session.send_json({"type": "chunk", "text": chunk.text})

            await drain_side_channel_events()

            try:
                await stream_iter.aclose()
            except Exception:
                pass

            # ── v2 Publish completed turn for Gen-Mem processing ──
            if not stream_failed and not stream_cancelled and session._current_assistant_text.strip():
                await _apcms_bridge.publish_turn(
                    session.conversation_id, text, session._current_assistant_text,
                )
                await session.send_apcms_status("complete")

            # Deferred CopilotSession subscription for first run
            if unsub is None:
                copilot_sess = _get_copilot_session(session.agent, session.session)
                if copilot_sess:
                    log.info("Subscribed to CopilotSession events (deferred)")

            log.info("Stream done: %d chunks sent", chunk_count)
        except Exception as e:
            stream_failed = True
            log.exception("Stream error")
            await session.send_json({"type": "error", "text": str(e)})
            await session.send_apcms_status("error")
        finally:
            session.streaming = False
            if unsub:
                unsub()
            if heartbeat_task:
                heartbeat_task.cancel()
            if not stream_failed:
                await session.send_json({"type": "done", "cancelled": stream_cancelled})
            session.current_task = None

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)

            if msg.get("type") == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
                continue

            if msg.get("type") == "reset":
                session_id = (msg.get("session_id") or current_session_id or "").strip()
                if not session_id:
                    await ws.send_text(json.dumps({"type": "error", "text": "No session selected."}))
                    continue
                if current_session and current_session.streaming and current_session.current_task:
                    current_session.request_cancel()
                    current_session.current_task.cancel()
                session = await _chat_store.replace_live_session(session_id, ws)
                await _chat_store.clear_session(session_id)
                current_session = session
                current_session_id = session_id
                await session.send_json({"type": "reset_ok"})
                continue

            if msg.get("type") == "cancel":
                if current_session and current_session.streaming:
                    current_session.request_cancel()
                continue

            if msg.get("type") != "chat":
                continue

            session_id = (msg.get("session_id") or current_session_id or "").strip()
            if not session_id:
                await ws.send_text(json.dumps({"type": "error", "text": "No session selected."}))
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue

            if current_session_id and current_session and current_session_id != session_id:
                await _chat_store.detach_socket(current_session_id, current_session)
                current_session = None

            session = await _chat_store.attach_live_session(session_id, ws)
            current_session = session
            current_session_id = session_id

            if session.streaming and session.current_task:
                await session.send_json({"type": "error", "text": "Agent is still responding."})
                continue

            model = msg.get("model") or None
            session.current_task = asyncio.create_task(run_chat_turn(session, text, model))

    except WebSocketDisconnect:
        log.info("Chat WS disconnected")
    except Exception:
        log.exception("Chat WS error")
    finally:
        if current_session and current_session.current_task:
            current_session.request_cancel()
            current_session.current_task.cancel()
        if current_session_id and current_session:
            await _chat_store.detach_socket(current_session_id, current_session)


@app.websocket("/deep/ws")
async def ws_deep(ws: WebSocket):
    await ws.accept()
    key = ws.query_params.get("pin") or ws.query_params.get("key", "")
    if not _check_key(key):
        await ws.send_text(json.dumps({"type": "auth_error", "text": "Invalid PIN."}))
        await ws.close(4401)
        return

    current_session_id = (ws.query_params.get("session_id") or "").strip() or None
    log.info("Deep chat WS connected: %s", ws.client)

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)

            if msg.get("type") == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
                continue

            session_id = (msg.get("session_id") or current_session_id or "").strip()
            if msg.get("type") == "reset":
                if not session_id:
                    await ws.send_text(json.dumps({"type": "error", "text": "No session selected."}))
                    continue
                await _deep_runtime.clear_session(session_id)
                await ws.send_text(json.dumps({"type": "reset_ok"}))
                continue

            if msg.get("type") != "chat":
                continue

            if not session_id:
                await ws.send_text(json.dumps({"type": "error", "text": "No session selected."}))
                continue

            current_session_id = session_id
            text = (msg.get("text") or "").strip()
            if not text:
                continue

            await ws.send_text(json.dumps({"type": "start"}))
            try:
                assistant_text, recalled = await _deep_runtime.run_turn(
                    session_id,
                    text,
                    model=msg.get("model") or None,
                )
                if recalled:
                    await ws.send_text(json.dumps({"type": "deep_memory", "items": recalled}))
                for chunk in _chunk_text(assistant_text):
                    if chunk:
                        await ws.send_text(json.dumps({"type": "chunk", "text": chunk}))
                        await asyncio.sleep(0)
                await ws.send_text(json.dumps({"type": "done", "cancelled": False}))
            except Exception as exc:
                log.exception("Deep agent run failed")
                await ws.send_text(json.dumps({"type": "error", "text": str(exc)}))
    except WebSocketDisconnect:
        log.info("Deep chat WS disconnected")
    except Exception:
        log.exception("Deep chat WS error")


# ─── Terminal WebSocket ───────────────────────────────────────────────────────
@app.websocket("/terminal")
async def ws_terminal(ws: WebSocket):
    await ws.accept()
    key = ws.query_params.get("pin") or ws.query_params.get("key", "")
    if not _check_key(key):
        await ws.send_text(json.dumps({"type": "auth_error", "text": "Invalid PIN."}))
        await ws.close(4401)
        return

    log.info("Terminal WS connected: %s", ws.client)
    q: asyncio.Queue = asyncio.Queue(maxsize=256)
    _pty_subscribers.append(q)

    async def reader():
        try:
            while True:
                data = await q.get()
                if isinstance(data, bytes):
                    await ws.send_text(data.decode("utf-8", errors="replace"))
                else:
                    await ws.send_text(data)
        except Exception:
            pass

    task = asyncio.create_task(reader())
    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            if msg.get("type") == "input":
                _pty_write((msg.get("data") or "").encode())
            elif msg.get("type") == "resize":
                _pty_resize(int(msg.get("rows", 24)), int(msg.get("cols", 80)))
    except WebSocketDisconnect:
        log.info("Terminal WS disconnected")
    except Exception:
        log.exception("Terminal WS error")
    finally:
        task.cancel()
        if q in _pty_subscribers:
            _pty_subscribers.remove(q)


# ─── Entrypoint ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
