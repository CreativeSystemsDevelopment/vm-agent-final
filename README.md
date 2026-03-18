# VM Agent

A persistent AI assistant that lives inside a Linux VM, powered by [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) + [GitHub Copilot SDK](https://github.com/nicolo-ribaudo/github-copilot-sdk).

Deployed on GCP VM `atlas-platform` (`136.112.148.169:8765`).

## APCMS Documentation

For the current memory runtime design (v2), see [APCMS_RUNTIME.md](./APCMS_RUNTIME.md).
For the implementation-history / future-direction document, see [APCMS_PLAN.md](./APCMS_PLAN.md).

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│  FastAPI Server (uvicorn, port 8765)                        │
│                                                             │
│  ┌──────────────────────────┐  ┌─────────────────────────┐  │
│  │  WebSocket /ws           │  │  A2A Protocol           │  │
│  │  ├─ chat (streaming)     │  │  ├─ /.well-known/       │  │
│  │  └─ model selection      │  │  │   agent.json (card)  │  │
│  │                          │  │  └─ POST /a2a (JSON-RPC)│  │
│  ├──────────────────────────┤  └────────────┬────────────┘  │
│  │  WebSocket /terminal     │               │               │
│  │  └─ PTY bash session     │               │               │
│  └──────────────────────────┘               │               │
│                                             │               │
│  ┌──────────────────────────────────────────┴────────────┐  │
│  │  GitHubCopilotAgent (Microsoft Agent Framework)       │  │
│  │  ├─ Default model: claude-sonnet-4.6                  │  │
│  │  ├─ 17 models via CopilotClient.list_models()        │  │
│  │  ├─ Streaming via agent.run(stream=True)              │  │
│  │  ├─ Multi-turn via agent.create_session()             │  │
│  │  └─ Auto-approved permissions                         │  │
│  └───────────────────────────────────────────────────────┘  │
│                                                             │
│  Tools: run_command, read_file, write_file,                 │
│         list_directory, get_system_info, get_docker_status  │
└─────────────────────────────────────────────────────────────┘
```

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Web UI (split-panel chat + terminal) |
| `GET` | `/health` | Health check → `{"status": "ok"}` |
| `GET` | `/models?key=KEY` | Dynamic model list from Copilot subscription |
| `WS` | `/ws?key=KEY` | Chat with agent (streaming, multi-turn) |
| `WS` | `/terminal?key=KEY` | Live PTY terminal (xterm.js) |
| `GET` | `/.well-known/agent.json` | A2A agent card (discovery) |
| `POST` | `/a2a` | A2A JSON-RPC endpoint |

## Project Structure

```
vm-agent_final/
├── server.py              # Main server — FastAPI + Agent + A2A + PTY
├── apcms_sidecar.py       # APCMS v2 sidecar — Gen-Mem + blocking recall
├── apcms_runtime.py       # APCMS config defaults + Mem0 factory
├── README.md
├── APCMS_RUNTIME.md       # APCMS v2 architecture documentation
├── APCMS_PLAN.md          # Implementation history and future direction
├── data/
│   └── apcms_config.json  # Persisted APCMS runtime config (v2)
├── static/
│   ├── index.html         # Split-panel UI layout + settings modal
│   ├── styles.css          # Dark theme, responsive, indicator light CSS
│   ├── app.js              # Chat WS + terminal WS + APCMS indicator + settings
│   ├── xterm.min.js        # Terminal emulator
│   ├── xterm.css
│   ├── xterm-addon-fit.min.js
│   └── marked.min.js       # Markdown rendering
└── .venv/                  # Python venv (symlink to ../vm-agent/.venv)
```

## Key Dependencies

| Package | Version | Purpose |
|---------|---------|---------|
| `agent-framework-github-copilot` | 1.0.0b260219 | `GitHubCopilotAgent` — wraps Copilot SDK |
| `agent-framework-core` | 1.0.0rc1 | Base `BaseAgent` abstractions |
| `github-copilot-sdk` | 0.1.26rc0 | `CopilotClient` + bundled native CLI binary |
| `agent-framework-a2a` | 1.0.0b260219 | `A2AAgent` client wrapper |
| `a2a-sdk` | 0.3.24 | Full A2A protocol (server + client) |
| `fastapi` | 0.133.0 | HTTP + WebSocket server |
| `uvicorn` | 0.41.0 | ASGI server |
| `pydantic` | 2.12.5 | Data validation |

## Agent Tools

| Tool | Description |
|------|-------------|
| `run_command(command)` | Execute any shell command (120s timeout, 16KB output cap) |
| `read_file(path)` | Read file contents (32KB cap) |
| `write_file(path, content)` | Write file, auto-creates parent dirs |
| `list_directory(path)` | List files/dirs (200 item cap) |
| `get_system_info()` | Hostname, uptime, memory, disk, CPU, OS, IP |
| `get_docker_status()` | Running Docker containers |

## A2A Protocol

The agent exposes a standard [A2A (Agent-to-Agent)](https://a2a-protocol.org/latest/) interface, allowing any A2A-compliant agent or client to discover and communicate with it.

**Agent Card** (`/.well-known/agent.json`):
- Name: `VM Agent`
- Protocol: JSON-RPC
- Skills: Shell Command Execution, File Operations, System Information

**Usage from Python:**
```python
import asyncio
import httpx
from a2a.client import A2ACardResolver
from agent_framework.a2a import A2AAgent

async def main():
    host = "http://localhost:8765"

    # Discover
    async with httpx.AsyncClient(timeout=60.0) as http:
        card = await A2ACardResolver(httpx_client=http, base_url=host).get_agent_card()

    # Communicate
    async with A2AAgent(name=card.name, description=card.description,
                        agent_card=card, url=host) as agent:
        response = await agent.run("What is the system uptime?")
        for msg in response.messages:
            print(msg.text)

asyncio.run(main())
```

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_PIN` | *(none)* | PIN for WebSocket/HTTP auth (open if unset) |
| `AGENT_API_KEY` | *(none)* | Legacy alias for `AGENT_PIN` |
| `AGENT_DEFAULT_MODEL` | `claude-sonnet-4.6` | Default model for chat and A2A |
| `AGENT_HOST` | `http://localhost:8765` | Base URL used in A2A agent card |
| `PORT` | `8765` | Server listen port |
| `AGENT_FIRST_TOKEN_TIMEOUT` | `120` | Seconds to wait for first model token |
| `AGENT_STREAM_IDLE_TIMEOUT` | `45` | Seconds to wait between streamed tokens |

### Auth Notes

If `AGENT_PIN` is set, the UI prompts for a PIN and uses it for WebSocket + HTTP calls. You can also open the UI with `#pin=...` or `?pin=...` in the URL to auto-fill the PIN on a new device (`#key=`/`?key=` still work for compatibility). If you want the agent to be publicly open, unset `AGENT_PIN` and restart the service.

## Deployment

Runs as a systemd service:

```ini
# /etc/systemd/system/vm-agent.service
[Unit]
Description=VM Agent — GitHub Copilot AI assistant
After=network-online.target

[Service]
Type=simple
User=eshan
WorkingDirectory=/home/eshan/vm-agent_final
EnvironmentFile=/etc/vm-agent.env
ExecStart=/home/eshan/vm-agent_final/.venv/bin/uvicorn server:app \
    --host 0.0.0.0 --port 8765 --log-level info
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
# Manage
sudo systemctl restart vm-agent
sudo systemctl status vm-agent
sudo journalctl -u vm-agent -f

# Env file
sudo cat /etc/vm-agent.env
```

## API Notes

The Microsoft Agent Framework blog post used pre-release APIs. The installed release versions use:

| Blog (pre-release) | Release API (installed) |
|---------------------|------------------------|
| `agent.run_stream("msg")` | `agent.run("msg", stream=True)` |
| `agent.get_new_thread()` | `agent.create_session()` |
| `thread=thread` | `session=session` |

The Copilot SDK ships a **bundled native CLI binary** at `.venv/lib/python3.10/site-packages/copilot/bin/copilot` (138MB ELF). This works in systemd/headless without VS Code. The VS Code shim (`~/.vscode-server/.../copilotCli/copilot`) does **not** work outside VS Code.

## Features

- [x] GitHubCopilotAgent with 6 VM tools
- [x] Streaming chat via WebSocket
- [x] Dynamic model listing from Copilot subscription (17 models)
- [x] Model selector in UI
- [x] PTY terminal with xterm.js
- [x] Agent command banners in terminal
- [x] A2A protocol server (discovery + JSON-RPC)
- [x] PIN authentication
- [x] Default model: claude-sonnet-4.6
- [x] systemd deployment
