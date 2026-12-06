# Architecture

Azella is one monorepo with independently installable Python packages. A profile installs only what it needs; services run as separate processes or containers, so a bot crash never stops the assistant and the other way round.

```
                ┌──────────────┐    ┌──────────────┐
 Telegram API ◄─┤ azella-      │    │ azella-      ├─► Discord API
                │ telegram     │    │ discord      │
                └──────┬───────┘    └──────┬───────┘
                       │  HTTP + service token + X-Azella-On-Behalf-Of
                       ▼                   ▼
                ┌────────────────────────────────────┐   MCP stdio   ┌───────────────┐
 Web console ──►│ azella-automation                  │◄─────────────►│ MCP clients / │
 HTTP API    ──►│  API · task worker · scheduler     │               │ MCP servers   │
                │  approvals · policy · workflows    │               └───────────────┘
                └──┬─────────┬──────────┬─────────┬──┘
                   │         │          │         │
          azella-modules     │   azella-integrations
   ┌───────────┬──────────┬──┴──────┬──────────┐   ┌──────────────────────────────────┐
   │ AI gateway│ memory   │knowledge│ security │   │ Gmail · Google Calendar · Graph  │
   │ providers │ SQLite / │documents│ voice    │   │ IMAP/SMTP · CalDAV · GitHub      │
   └─────┬─────┘ Postgres └─────────┴──────────┘   │ files · web monitor · n8n        │
         ▼                                         └──────────────────────────────────┘
  OpenAI · Anthropic · Gemini · OpenRouter · DeepSeek · Groq · Mistral · Azure · Ollama · LM Studio · llama.cpp
```

## Packages and dependency direction

| Package | Depends on | Must not depend on |
| --- | --- | --- |
| `azella-cli` (installer) | standard library only | everything else (it installs them) |
| `azella-core` | httpx | modules, automation |
| `azella-telegram`, `azella-discord` | `azella-core` | automation (talk to it over HTTP only) |
| `azella-modules` | httpx, tzdata, defusedxml; optional cryptography, pypdf, psycopg | core, bots, automation |
| `azella-integrations` | `azella-modules` | automation |
| `azella-automation` | `azella-cli`, `azella-modules`; optional `azella-integrations` | bots |

There are no cycles: the bots and the assistant only meet over the HTTP API, so each can be installed, upgraded and restarted alone. `installer/tests` checks that every profile resolves to existing packages without cycles.

## Storage

- 1.x bots: unchanged — Telegram SQLite `data/azella.sqlite3`, Studio PostgreSQL, Discord stateless or Core-backed.
- Automation: one database for tasks, task events, approvals, jobs and runs, memory (FTS5 + optional vectors), knowledge chunks, API tokens, allowlist, audit log, OAuth tokens (encrypted), usage ledger and notifications. SQLite (WAL) by default, PostgreSQL via `storage.database_url`.
- Secrets at rest (OAuth tokens) are encrypted with AES-256-GCM under `config/master.key` (0600) or `AZELLA_MASTER_KEY`.

## Module registry

`installer/azella_cli/registry.py` is the single list of modules (packages, dependencies, service command, port, required environment, RAM estimate, heavy/experimental flags) and profiles. The installer, `azella modules`, `azella doctor` and Docker profile names all follow it. At runtime `GET /api/v1/modules` reports what is actually installed, and the console hides sections whose module is missing instead of showing them as working.

## Processes

| Service | Native command | Container | Port |
| --- | --- | --- | --- |
| telegram | `python -m azella.main` (single polling process enforced by a lock file) | `telegram` | — |
| discord | `azella-discord` | `discord` | — |
| automation | `azella-automation serve` | `automation` | 8765 (loopback) |
| studio | `python -m azella.studio serve` | `studio` | 8080 (loopback) |

systemd user units restart on failure, use `NoNewPrivileges`, `PrivateTmp`, `UMask=0077` and a `MemoryHigh` limit. Containers have memory limits, health checks (Telegram heartbeat, Automation `/healthz`), `restart: unless-stopped`, a 40-second graceful stop and rotated JSON logs.
