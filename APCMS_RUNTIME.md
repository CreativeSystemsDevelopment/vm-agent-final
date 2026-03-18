# APCMS Runtime — v2.0

This directory is the active home of both the VM Agent and the Atlas-Platform Cognitive Memory Service (APCMS).

APCMS is the autonomous memory layer for the VM Agent. It runs as its own local sidecar process, receives completed turn pairs from the chat stream, decides what durable memory should be kept, and performs blocking recall with an evolving semantic query before each new turn.

## Current Architecture (v2)

```text
User / Browser
    |
    |  WebSocket chat + indicator light UI
    v
FastAPI VM Agent Server (server.py)
    |
    |  Redis Streams
    |  - apcms:turns              (completed user+assistant turn pairs → Gen-Mem)
    |  - apcms:recall_request     (blocking recall requests with reply_key)
    |  - apcms:recall             (non-blocking UI/status events)
    |  - apcms:control            (config reload, lifecycle)
    |  - apcms:rpc                (memory browser, admin)
    v
APCMS Sidecar (apcms_sidecar.py)
    |
    |  Gen-Mem model: qwen3:8b (Ollama /api/chat)
    |  Recall query model: qwen3:8b (Ollama /api/chat)
    |  Embedder: nomic-embed-text
    v
Mem0 + local Qdrant
```

## Why APCMS Is Separate

- APCMS is intentionally outside the visible agent loop.
- The visible VM Agent never calls a memory tool to store or recall memory.
- APCMS processes completed turns asynchronously and handles recall requests synchronously.
- Mem0 and local Qdrant are owned by APCMS, not by the FastAPI server.

That last point matters: earlier versions had both the server and APCMS touching local Qdrant directly, which caused write contention and readonly-database failures. The current design keeps the server out of direct Mem0/Qdrant ownership and uses Redis IPC instead.

## End-To-End Flow

### 1. Turn capture

After each completed chat turn, the FastAPI server publishes the full user+assistant turn pair to `apcms:turns`:

```json
{"conversation_id": "...", "user_text": "...", "assistant_text": "...", "turn_number": 5}
```

This happens in `server.py` through `APCMSBridge.publish_turn(...)` after the model finishes streaming.

### 2. Per-turn Gen-Mem (memory creation)

The APCMS sidecar consumes completed turns from `apcms:turns` one at a time (FIFO).

For each turn, the Gen-Mem model (`qwen3:8b` via Ollama `/api/chat`) receives:
- A system prompt asking it to evaluate what in this exchange is worth keeping as durable memory
- The user message and assistant response as context

The model returns strict JSON:

```json
{"memories": ["durable note 1", "durable note 2"]}
```

Each note is then written through Mem0 with:
- `agent_id = atlas-platform-cognitive-memory`
- `infer = false`

Bounded input (one turn pair) produces consistently high-quality, focused memory notes.

### 3. Blocking recall with evolving query

Before dispatching each new user message to the model, the server **blocks** to request recall from APCMS:

1. Server publishes to `apcms:recall_request` with a unique `reply_key`
2. APCMS sidecar receives the request and builds a semantic query:
   - First message of a conversation: uses the raw user text directly
   - Subsequent messages: refines the query using `qwen3:8b` via `/api/chat`, considering conversation trajectory and prior recall results
3. APCMS searches Mem0/Qdrant with the refined query
4. APCMS replies via `LPUSH` to the `reply_key` with recall results
5. Server does `BLPOP` on the reply key with a configurable timeout (default 5 seconds)

The reply key has a 15-second TTL to prevent orphaned keys.

### 4. System-role injection into the visible agent

Recalled memories are injected as a **system-role message** prepended to the user's prompt:

```text
You have the following relevant memories from previous interactions:
• Memory note 1
• Memory note 2
• Memory note 3
Use these naturally in your response when relevant. Do not mention that you are recalling memories.
```

This replaces the v1 approach of XML-tagged `<apcms_recalled_memory>` blocks.

### 5. Agent behavior

The visible agent's instructions tell it to treat recalled memories as genuine context and reference them naturally with "I remember..." phrasing. The agent never says "APCMS" or "my memory system" — it simply knows things.

## Key Design Decisions (v1 → v2)

| Aspect | v1 | v2 |
|--------|----|----|
| Gen-Mem input | Rolling window of streaming context | Single completed turn pair |
| Gen-Mem trigger | Debounced timer on semantic change | After each turn completes |
| Recall trigger | Debounced on streaming context | Blocking before each turn |
| Recall query | Raw rolling-window text | LLM-refined evolving query |
| Injection format | XML `<apcms_recalled_memory>` block | System-role message (bullet points) |
| Injection timing | Next safe turn boundary (deferred) | Prepended before current turn |
| UI feedback | APCMS lane cards in chat | 2px indicator light per turn card |
| Model API | Ollama `/api/generate` | Ollama `/api/chat` (system+user messages) |

## Current Runtime Rules

- APCMS memory is shared at the product level.
- APCMS memory is not scoped per browser session or per user id.
- APCMS injections are ephemeral runtime context, not new source material for Gen-Mem.
- Gen-Mem creates concise durable notes focused on why something matters, not transcript dumps.
- The visible agent treats recalled memories as naturally known context.
- The APCMS sidecar always replies to blocking recall requests, even on error or when disabled, to prevent the server from hanging.

## Important Files

- `server.py`
  - FastAPI app
  - WebSocket chat loop
  - APCMSBridge (publish_turn, request_recall)
  - System-role memory injection
  - apcms_status WebSocket events
- `apcms_sidecar.py`
  - Two independent pipelines: Gen-Mem consumer and recall-request consumer
  - RecallQueryState for evolving semantic queries
  - Mem0/Qdrant ownership
- `apcms_runtime.py`
  - APCMS v2 config defaults
  - Memory backend defaults
  - Mem0 factory
- `static/app.js`
  - APCMS indicator light per turn card
  - Settings modal wiring (v2 config structure)
  - apcms_status WebSocket handler
- `APCMS_PLAN.md`
  - Implementation history (v1 plan + v2 evolution)

## systemd Services

- `vm-agent.service`
- `apcms.service`

Useful commands:

```bash
sudo systemctl status vm-agent.service apcms.service
sudo systemctl restart apcms.service vm-agent.service
sudo journalctl -u apcms.service -u vm-agent.service -f
```

## Current Constraints

- The visible answering model is hosted by GitHub Copilot, so native thought-channel injection is not available.
- Recalled memory is injected as a system-role message, not as a hidden reasoning mutation.
- Blocking recall adds latency before each turn (bounded by timeout_ms, default 5s).
- Memory tiering into short-term vs long-term is planned but not implemented yet.
- The evolving recall query refines over time but resets when a new conversation starts.

## Indicator Light States

The UI shows a small indicator dot on each turn card that transitions through the APCMS lifecycle:

| State | Color | Behavior |
|-------|-------|----------|
| idle | grey dim | Static |
| recalling | blue | Pulsing |
| recalled | amber | Brief pulse |
| injected | green | Steady |
| responding | grey subtle | Static |
| storing | yellow | Steady |
| complete | green | Fades out |
| error | red | Steady |
