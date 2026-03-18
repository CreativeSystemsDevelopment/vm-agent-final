# APCMS v1 With Redis Backbone

## Summary
Build the Atlas-Platform Cognitive Memory Service as a separate local service on the VM, with Redis as the event backbone between the FastAPI server and APCMS. APCMS remains fully autonomous and outside agent code: it watches new semantic context from the live chat stream, decides what should become durable memory, and separately performs low-latency semantic recall that injects memory objects back toward the visible agent.

V1 uses:
- one dedicated local `qwen3:8b` `Gen-Mem Agent` for autonomous memory creation
- scripted semantic recall over Mem0/Qdrant for low-latency retrieval
- Mem0 as the durable memory substrate using exact curated writes with `infer=False`
- Redis Streams as the default durable IPC/event model
- one shared global memory corpus, internally scoped only by a single Mem0 `agent_id`

Immediately after APCMS is stable, the first follow-on feature is memory tiering:
- APCMS will classify memory as short-term vs long-term
- this is only being slated in the plan, not expanded into implementation detail yet
- the purpose is to let APCMS treat durable identity/context differently from task-local working context
- this later enables structured memory metadata and memory efficacy/usefulness signals for future purge logic

## Public / Interface Changes
- Remove `user_id` from chat and memory UX.
- Keep memory globally shared in product behavior.
- Add one APCMS settings modal for active development with:
  - `Gen-Mem window %`
  - `Recall window %`
  - `Internal injection enabled`
  - `APCMS UI lane enabled`
  - semantic debounce / cooldown development knobs
- Add an APCMS lane in the UI for recalled-memory objects, with separate toggles for:
  - internal injection to the agent
  - visible APCMS lane in the UI
- Keep A2A out of the first wiring pass; APCMS stays transport-agnostic so A2A can adopt it later.

## Key Changes
- First execution deliverable:
  - create a root plan document such as `/home/eshan/vm-agent_final/APCMS_PLAN.md` containing this plan for implementation tracking
- Provision Redis on the VM and run it as a local service.
  - enable persistence with AOF as the default durability mode
  - APCMS and the main server both connect to local Redis
- Use Redis Streams as the IPC backbone.
  - `apcms:context` stream: semantic context events from the main server to APCMS
  - `apcms:recall` stream: recalled-memory objects from APCMS back to the main server
  - `apcms:control` stream: config reload and development control events
  - use consumer groups so APCMS workers and the server can reconnect without losing events
- Main server responsibilities:
  - emit semantic-segment events into `apcms:context` from:
    - user prompts
    - VM agent reasoning/thought text
    - VM agent replies
  - stop using the current `Mem0ContextProvider` + `_store_memory_turn()` pipeline
  - consume `apcms:recall` and materialize recalled-memory objects for:
    - the visible agent as ephemeral system-memory input
    - the UI APCMS lane when enabled
- APCMS sidecar responsibilities:
  - maintain rolling windows from the live semantic event stream
  - never ingest its own recalled-memory objects
  - run two independent loops:
    - `Gen-Mem Agent` loop using local `qwen3:8b`
    - recall fast-path loop using scripted vector search
- `Gen-Mem Agent` behavior:
  - continuously re-evaluate current rolling context
  - ask the equivalent of: what in this current context is important and should be retained for future revisits
  - write curated memory notes to Mem0 with `infer=False`
  - append-only in v1
  - no purge, merge, delete, or efficacy scoring yet
  - allow only technical duplicate-write suppression for identical notes from the same short context window
- Recall fast-path behavior:
  - no second LLM in v1
  - use rolling live context as natural-language semantic query input into Mem0/Qdrant
  - trigger on semantic-meaning changes, not raw token deltas
  - use the configurable recall-window percentage from the APCMS settings modal
  - maintain per-conversation recall cooldowns so the same memory is not repeatedly injected
- Memory object behavior:
  - APCMS emits recalled-memory objects as system-level, ephemeral memory items intended for the agent
  - the visible agent learns in its base environment/system prompt that APCMS system-memory objects are real recalled memories from its environment
  - APCMS objects are not normal user/assistant text and are never fed back into Gen-Mem
- Active-stream delivery:
  - APCMS may emit recalled-memory objects while the agent is already streaming
  - the UI APCMS lane can show them immediately when enabled
  - if the Copilot runtime cannot truly splice a new system message into the active turn, the server buffers the APCMS object in a per-conversation pending memory inbox and injects it at the next safe runtime boundary
  - the architecture keeps the object model the same so future live-splice support can be added without redesign
- Shared corpus implementation:
  - use one internal Mem0 namespace via a global `agent_id` such as `atlas-platform-cognitive-memory`
  - this is only a technical Mem0 filter, not product-level scoping
- First follow-on feature after APCMS stabilization:
  - add memory tiering so APCMS can classify current context into short-term and long-term memory
  - example intent: personal identity and durable background become long-term memory, while current project/task context becomes short-term memory
  - use that tiering later to introduce structured memory metadata plus usefulness/efficacy signals for purge decisions
  - do not expand implementation effort for this in the APCMS stabilization pass beyond leaving room for it in data flow and documentation

## Test Plan
- Redis / service validation:
  - confirm `redis-server` is installed, persistent, and managed on the VM
  - confirm the main server and APCMS reconnect cleanly after Redis or service restarts
  - confirm Redis Streams consumer groups resume without losing unacked events
- Autonomous creation:
  - provide durable context in normal conversation
  - confirm `Gen-Mem Agent` stores curated memories without any visible agent memory action
  - confirm stored memory text matches the curated note exactly, proving `infer=False`
- Autonomous recall:
  - revisit a prior subject later
  - confirm recall comes from scripted semantic retrieval over the rolling live context
  - confirm recalled-memory objects are generated without user or agent commands
- Flow integrity:
  - confirm APCMS does not stall or lag visible token streaming
  - confirm recalled-memory objects can appear during a live response in the APCMS lane
  - confirm buffered APCMS objects are injected into the agent at the next safe runtime boundary when live splice is unavailable
- Loop prevention:
  - confirm APCMS never ingests its own recalled-memory objects
  - confirm repeated recall of the same memory is cooled down
  - confirm duplicate memory-note creation is suppressed within the short technical window
- UI / settings:
  - confirm the single APCMS settings modal controls both window percentages and visibility toggles
  - confirm internal injection and APCMS lane visibility can be toggled independently
  - confirm chat works normally with no `user_id`
- Regression:
  - multiple prompts can be sent consecutively
  - shared memory browser works without per-user scoping
  - existing chat behavior remains intact when APCMS is enabled

## Assumptions And Defaults
- Redis will be installed on the VM as part of the implementation.
- Redis Streams are the default event backbone because they provide durable ordered IPC and scale better than local-only queues or pub/sub-only messaging.
- APCMS is a separate service/process on the same VM, not embedded into the main agent runtime.
- V1 uses one `qwen3:8b` `Gen-Mem Agent`; recall stays scripted for lower latency and lower overhead.
- Mem0 remains the durable memory substrate because it is already present and supports exact curated writes through `infer=False`.
- APCMS memory objects are system-level and ephemeral for the visible agent, and are never re-ingested as source material by APCMS.
- V1 intentionally allows the vector store to grow; purge/effectiveness metrics are deferred until after APCMS stabilization and short-term/long-term memory tiering.

## Qwen3 Think-Aware Memory Experiment Plan

Status note:
- Retired from the live APCMS runtime because the visible VM agent uses GitHub Copilot-hosted models rather than local Qwen3 as the answering model.
- The active runtime path is now a model-agnostic **recalled memory system block** delivered to the visible agent at the next safe turn boundary.
- Qwen3 remains part of APCMS for autonomous memory creation, not for visible-agent thought injection experiments.

### Why This Experiment Exists
- Official Qwen3-8B documentation states that thinking mode is enabled by default and emits reasoning inside `<think>...</think>` before the final answer.
- Official Qwen3-8B documentation also states that `/think` and `/no_think` can be used as soft switches when thinking mode is enabled.
- This creates a realistic path for APCMS to influence the model at the post-thought, pre-response boundary without inventing a totally foreign control pattern.

### Goal
- Evaluate whether APCMS can improve recall quality by placing memory into the model's working reasoning path rather than only injecting it as a standalone memory object before the next visible turn.
- Try two compatible approaches in order:
  - Approach A: append recalled memory to the end of the actual thought text while still inside the `<think>...</think>` block
  - Approach B: add a dedicated `<memory>...</memory>` section to the model workflow if Approach A does not produce stable or desirable behavior

### Official Qwen3 Constraints To Respect
- Thinking mode is on by default when `enable_thinking=True`.
- In thinking mode, the model emits `<think>...</think>` followed by the answer.
- With `enable_thinking=True`, `/think` and `/no_think` are soft per-turn switches.
- Even with `/no_think`, an empty `<think>...</think>` block may still appear when thinking mode is enabled.
- When `enable_thinking=False`, no thinking block is emitted and `/think` or `/no_think` are not valid controls.
- Qwen documentation recommends separating thinking content from final content programmatically.

### Approach A: Thought-Tail Memory Injection
- Objective:
  - inject APCMS recall at the end of the reasoning stream but before the final answer
- Proposed format:
  - `<think>...existing reasoning... Memory: Shane has stated that he prefers accuracy over speed on several occasions but especially when coding.</think>`
- Design intent:
  - let the model incorporate recalled memory into its final answer naturally
  - avoid interrupting the current reasoning path with a separate visible prompt section
- Implementation direction:
  - APCMS recall remains autonomous
  - when a memory is recalled before answer generation, the runtime appends one or more recalled notes to the reasoning buffer as a structured memory sentence near the end of the think block
  - the final answer is generated only after this merged think block is complete
- Guardrails:
  - memory text must be concise and declarative
  - injected memory should be clearly prefixed with `Memory:` or equivalent stable marker
  - APCMS-injected thought content must never be re-ingested as new durable source material
  - memory count per turn should be capped to avoid reasoning bloat

### Approach B: Dedicated Memory Tags
- Objective:
  - use a workflow structure parallel to Qwen's existing thought structure if Approach A is too fragile
- Proposed format:
  - `<think>...model reasoning...</think><memory>Shane has stated that he prefers accuracy over speed on several occasions but especially when coding.</memory>`
  - or an equivalent pre-answer workflow where memory is a first-class parsed section
- Design intent:
  - keep memory distinct from the model's native reasoning while still placing it in the same pre-answer control path
  - reuse the idea of tag-delimited working-state sections because Qwen already uses this pattern for thought separation
- Implementation direction:
  - update the runtime parser and output handler to recognize a memory section in addition to think content
  - teach the model through controlled prompting that `<memory>` contains recalled environmental memory that should be considered before the final answer
- Guardrails:
  - do not assume Qwen natively understands `<memory>` tags; this is a workflow-layer convention we would be imposing
  - memory tags must be stripped or transformed before user-visible output unless explicitly exposed for debugging
  - APCMS memory sections must remain ephemeral and non-self-ingesting

### Evaluation Order
- Phase 1:
  - prototype Approach A first because it aligns better with Qwen's documented native thinking format
- Phase 2:
  - if Approach A is unstable, ignored, or causes degraded reasoning quality, prototype Approach B
- Phase 3:
  - compare both approaches against the current APCMS next-safe-turn injection baseline

### Success Criteria
- Recalled memory measurably improves response relevance on tasks that depend on prior durable context.
- The model uses injected memory naturally without parroting the memory line verbatim unless appropriate.

---

# APCMS v2 — Per-Turn Gen-Mem + Evolving Blocking Recall

## Summary

v2 replaces the v1 rolling-window / debounce architecture with a cleaner per-turn model that produces consistently higher-quality memories and lower-latency recall.

### What Changed

| Concern | v1 | v2 |
|---------|----|----|
| Gen-Mem input | Rolling window of streaming context segments | Single completed user+assistant turn pair |
| Gen-Mem trigger | Debounced timer on semantic context change | After each completed turn |
| Gen-Mem quality | Inconsistent — window noise produced vague summaries | Bounded input → focused, high-quality notes |
| Recall trigger | Debounced on streaming semantic context | Blocking before each new turn |
| Recall query | Raw rolling-window text (often noisy) | LLM-refined evolving query that improves over time |
| Injection format | XML `<apcms_recalled_memory>` block concatenated to user text | System-role message with bullet points prepended to prompt |
| Injection timing | Next safe turn boundary (often one turn late) | Before current turn (blocking) |
| UI feedback | APCMS lane cards cluttering chat UI | 2px indicator light dot per turn card |
| Model API | Ollama `/api/generate` (raw text) | Ollama `/api/chat` (system + user messages) |
| Stream topology | `apcms:context` (segments) → debounce → Gen-Mem/recall | `apcms:turns` (completed pairs) → Gen-Mem; `apcms:recall_request` → blocking recall |

### New Streams

- `apcms:turns` — completed turn pairs for Gen-Mem processing
- `apcms:recall_request` — blocking recall requests with `reply_key` for BLPOP response pattern

### Removed Concepts

- Rolling context windows (`window_pct`)
- Semantic debounce (`debounce_ms`)
- `SemanticStreamSegmenter` class
- `apcms:context` stream
- APCMS lane cards / `appendApcmsLaneEntry()`
- XML `<apcms_recalled_memory>` injection blocks

### Evolving Recall Query

The recall query is not simply the raw user text. APCMS maintains a `RecallQueryState` per conversation that tracks:
- The current refined query
- Query version (how many times it has been refined)
- IDs of memories returned in the last recall
- Hashes of recent Gen-Mem notes (to avoid recalling what was just stored)

For the first message in a conversation, the raw user text is used directly. For subsequent messages, `qwen3:8b` refines the query considering the conversation trajectory, producing a focused semantic search query.

### Blocking Recall Pattern

The server uses a Redis BLPOP pattern for blocking recall:
1. Server publishes to `apcms:recall_request` with a unique `reply_key`
2. Sidecar processes the request and does `LPUSH` to the reply key
3. Server does `BLPOP` on the reply key with configurable timeout
4. Reply key has 15s TTL to prevent orphaned keys
5. Sidecar **always** replies, even on error or when disabled, to prevent server hangs

### Files Modified in v2

- `apcms_sidecar.py` — complete rewrite
- `apcms_runtime.py` — v2 config defaults
- `server.py` — APCMSBridge, Session, run_chat_turn, _build_instructions
- `static/app.js` — indicator light, settings form, removed APCMS lane
- `static/styles.css` — indicator light CSS with 7 states
- `static/index.html` — settings modal v2 controls
- `data/apcms_config.json` — v2 config structure
- `APCMS_RUNTIME.md` — v2 architecture documentation
- The approach does not materially degrade answer quality, latency, or reasoning stability.
- APCMS does not create memory loops by storing its own injected recall text as new memory.
- The runtime can still separate thought-like working content from the final user-visible answer.

### Risks To Watch
- Direct thought-tail injection may distort or overwrite the model's natural reasoning path.
- A custom memory-tag workflow may be ignored unless the prompt scaffolding is strong enough.
- Visible reasoning implementations differ across runtimes, so any think-aware workflow must not depend entirely on the UI exposing raw thought text.
- If recall arrives after visible generation has already begun, the runtime still needs a safe deferral policy rather than mutating a live answer mid-stream.

### Research Basis
- Official Hugging Face model card:
  - https://huggingface.co/Qwen/Qwen3-8B
- Relevant sections:
  - thinking mode and `<think>` behavior
  - `/think` and `/no_think` switching
  - agentic use notes showing thought-aware content handling
