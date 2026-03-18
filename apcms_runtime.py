from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

from mem0 import AsyncMemory

log = logging.getLogger("apcms.runtime")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
MEMORY_CONFIG_PATH = DATA_DIR / "memory_config.json"
APCMS_CONFIG_PATH = DATA_DIR / "apcms_config.json"
MEMORY_DATA_DIR = DATA_DIR / "qdrant"

# Mem0 still expects an agent_id-style namespace. APCMS uses one shared global
# id internally so the product behavior stays global/shared rather than
# per-session or per-user scoped.
GLOBAL_MEMORY_AGENT_ID = "atlas-platform-cognitive-memory"

DEFAULT_MEMORY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "llm": {
        "provider": "openai",
        "config": {
            "model": "nvidia/llama-3.3-nemotron-super-49b-v1.5",
            "openai_base_url": "https://openrouter.ai/api/v1",
            "api_key": "env:OPENROUTER_API_KEY",
            "temperature": 0.1,
            "max_tokens": 2000,
        },
    },
    "embedder": {
        "provider": "openai",
        "config": {
            "model": "text-embedding-3-small",
            "openai_base_url": "https://openrouter.ai/api/v1",
            "api_key": "env:OPENROUTER_API_KEY",
            "embedding_dims": 1536,
        },
    },
    "vector_store": {
        "provider": "qdrant",
        "config": {
            "collection_name": "vm_agent_memory",
            "embedding_model_dims": 1536,
            "on_disk": True,
        },
    },
    "version": "v1.2",
}

# APCMS defaults are intentionally split into:
# - redis transport
# - durable-memory creation (gen_mem)
# - semantic recall
# - visible-agent injection / UI behavior
DEFAULT_APCMS_CONFIG: dict[str, Any] = {
    "enabled": True,
    "llm": {
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "redis": {
        "url": os.environ.get("APCMS_REDIS_URL", "redis://127.0.0.1:6380/0"),
        "turns_stream": "apcms:turns",
        "recall_request_stream": "apcms:recall_request",
        "recall_stream": "apcms:recall",
        "control_stream": "apcms:control",
        "rpc_stream": "apcms:rpc",
        "turns_group": "apcms-genmem",
        "recall_request_group": "apcms-recall",
        "recall_group": "vm-agent-server",
        "rpc_group": "apcms-rpc",
    },
    "gen_mem": {
        "enabled": True,
        "model": "nvidia/llama-3.3-nemotron-super-49b-v1.5",
        "duplicate_window_ms": 300000,
    },
    "recall": {
        "enabled": True,
        "model": "nvidia/llama-3.3-nemotron-super-49b-v1.5",
        "cooldown_ms": 15000,
        "threshold": 0.68,
        "limit": 4,
        "timeout_ms": 10000,
    },
    "injection": {
        "enabled": True,
        "mode": "system_role",
        "memory_acknowledgment_mode": "always",
    },
    "version": "v2.0",
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            # If the override changes a `provider` key inside this sub-dict,
            # replace the entire block rather than merging stale provider-specific
            # keys (e.g. ollama_base_url) into a different provider's config.
            if value.get("provider") and value.get("provider") != merged[key].get("provider"):
                merged[key] = copy.deepcopy(value)
            else:
                merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_json_config(path: Path, defaults: dict[str, Any]) -> dict[str, Any]:
    if path.exists():
        try:
            with open(path, encoding="utf-8") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                return _deep_merge(defaults, raw)
        except Exception:
            log.warning("Bad config file at %s, using defaults", path)
    return copy.deepcopy(defaults)


def _save_json_config(path: Path, cfg: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(cfg, handle, indent=2)


def load_memory_config() -> dict[str, Any]:
    return _load_json_config(MEMORY_CONFIG_PATH, DEFAULT_MEMORY_CONFIG)


def save_memory_config(cfg: dict[str, Any]) -> None:
    _save_json_config(MEMORY_CONFIG_PATH, cfg)


def load_apcms_config() -> dict[str, Any]:
    return _load_json_config(APCMS_CONFIG_PATH, DEFAULT_APCMS_CONFIG)


def save_apcms_config(cfg: dict[str, Any]) -> None:
    _save_json_config(APCMS_CONFIG_PATH, cfg)


def _resolve_env_vars(cfg: Any) -> Any:
    """Recursively resolve ``env:<VAR>`` strings to their environment values."""
    if isinstance(cfg, dict):
        return {k: _resolve_env_vars(v) for k, v in cfg.items()}
    if isinstance(cfg, list):
        return [_resolve_env_vars(v) for v in cfg]
    if isinstance(cfg, str) and cfg.startswith("env:"):
        var = cfg[4:]
        value = os.environ.get(var)
        if not value:
            log.warning("env var %s referenced in config is not set", var)
        return value
    return cfg


async def create_mem0_client(cfg: dict[str, Any] | None = None) -> AsyncMemory | None:
    """Create the shared Mem0 client APCMS uses for durable memory storage/search."""
    effective_cfg = cfg or load_memory_config()
    if not effective_cfg.get("enabled", True):
        return None

    m0cfg = {key: value for key, value in effective_cfg.items() if key != "enabled"}
    m0cfg = _resolve_env_vars(m0cfg)
    MEMORY_DATA_DIR.mkdir(parents=True, exist_ok=True)
    m0cfg.setdefault("vector_store", {})
    m0cfg["vector_store"].setdefault("config", {})
    m0cfg["vector_store"]["config"]["path"] = str(MEMORY_DATA_DIR)

    try:
        return await AsyncMemory.from_config(m0cfg)
    except Exception:
        log.exception("Failed to initialize Mem0")
        return None


async def recreate_mem0_client(
    lock: asyncio.Lock,
    current_client: AsyncMemory | None,
    cfg: dict[str, Any] | None = None,
) -> tuple[AsyncMemory | None, dict[str, Any]]:
    async with lock:
        effective_cfg = cfg or load_memory_config()
        client = await create_mem0_client(effective_cfg)
        if current_client is not None and current_client is not client:
            try:
                await current_client.close()
            except Exception:
                pass
        return client, effective_cfg
