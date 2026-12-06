# Azella

Modular, self-hosted AI assistant and automation platform with Telegram, Discord, multi-provider AI, personal memory, knowledge management, integrations and scheduled workflows.

Version **2.0.0-alpha.1** (pre-release). The 1.x catalog bots keep working unchanged; the assistant platform added in 2.0 is new and still alpha. See [what is implemented, experimental and planned](#status).

## What it does

- **Telegram and Discord bots** — personal catalogs of films, series, anime, books, recipes, places and articles; search, random picks, favorites, Studio on PostgreSQL, Discord standalone `/ask` and Core mode. Unchanged from 1.x.
- **Automation** — a personal assistant service you run yourself:
  - an AI agent that uses tools (memory, documents, calendar, mail drafts, reminders, files, web checks, GitHub, n8n) and **asks for approval** before anything that sends, deletes or changes data;
  - background tasks with status, history, cancellation and recovery after a restart or power loss;
  - a scheduler (one-time, interval, cron with time zones) and workflows such as a daily briefing and weekly report;
  - an HTTP API, a web console and an MCP server.
- **AI Gateway** — one interface to OpenAI, Anthropic, Gemini, OpenRouter, DeepSeek, Groq, Mistral, Azure OpenAI, Ollama, LM Studio, llama.cpp and any OpenAI-compatible server, with routing, fallback, concurrency limits, retries, cost accounting, daily/monthly budgets and per-provider data policy (which data may leave your machine).
- **Memory** — long-term personal memory (SQLite FTS5 or PostgreSQL) that you can view, edit, export, delete or switch off; secrets are refused.
- **Knowledge** — indexes your PDF, DOCX, TXT, Markdown, CSV, XLSX, HTML, e-mail and image files into workspaces (personal, legal, business, finance, projects, public) and answers with citations and page numbers. Sensitive workspaces stay on local models.
- **Installer** — `./install.sh` / `install.ps1` with profiles, preflight checks, systemd or Docker services, backups and safe updates.

## Quick start

### Telegram bot only (Docker)

```bash
git clone https://github.com/a-zcare/azella.git && cd azella
cp .env.example .env && chmod 600 .env      # set BOT_TOKEN and OWNER_ID
docker compose up -d --build telegram
docker compose logs --tail=30 telegram
```

Discord: set `DISCORD_BOT_TOKEN` and `AZELLA_STANDALONE_OWNER_ID` (see [discord/README.md](discord/README.md)), then `docker compose up -d --build discord`. Both: `docker compose --profile bots up -d --build`.

### Personal assistant (native install)

```bash
git clone https://github.com/a-zcare/azella.git && cd azella
./install.sh --profile automation          # or: ./install.sh  (interactive)
nano ~/.azella/.env                        # add at least one AI provider key or OLLAMA_MODEL
azella config validate && azella start
azella status
```

Open the console at <http://127.0.0.1:8765> and sign in with the owner token the installer saved in `~/.azella/config/owner-token.txt` (read it once, then delete the file).

Windows: `.\install.ps1 -Profile Automation` (native Python) or use WSL2 with `./install.sh` for an always-on server.

### Profiles

| Profile | Modules | Minimum RAM* |
| --- | --- | --- |
| `minimal` | shared core and the `azella` command | 512 MB |
| `telegram` / `discord` / `bots` | one or both bots | 1–1.5 GB |
| `automation` | assistant: AI gateway, memory, knowledge, scheduler, connectors, security | 1.5 GB |
| `studio` | automation + Telegram + catalog Studio + PostgreSQL | 3 GB |
| `home-server` | Telegram + automation on SQLite with cloud models, one task at a time | 2 GB |
| `distributed` | one node: `--role public` (bots), `private` (assistant) or `worker` (local models) | 1.5 GB |
| `full` | bots, automation, voice, Studio, PostgreSQL (Ollama, OCR, n8n stay opt-in) | 4 GB |
| `custom` | choose modules: `./install.sh --profile custom --modules telegram,automation,knowledge` | — |

\*Planning figures used by the preflight check, not benchmark results. Measured on one development machine: the Automation container idles at about 36 MiB of RAM. Nothing has been measured on the 2012–2013 MacBook targeted by the home-server guide yet.

Docker profiles mirror these names: `docker compose --profile automation up -d`, `--profile home-server`, `--profile full`; add `--profile ollama` or `--profile n8n` for the heavy optional services.

## Bot commands

Existing commands are unchanged. When `AZELLA_AUTOMATION_URL` and `AZELLA_AUTOMATION_TOKEN` are set, the bots also offer (private chats / DMs only):

| Telegram | Discord | Purpose |
| --- | --- | --- |
| `/assistant <request>` (reply to a voice note to dictate) | `/assistant` | Ask the assistant; shows approvals when needed |
| `/tasks [id \| cancel id]` | `/tasks` | Background tasks |
| `/approve id` · `/reject id` | `/approve` · `/reject` | Decide pending actions |
| `/memory [add\|forget\|search\|on\|off]` | `/memories` | Your memory |
| `/kb <question>` | `/documents` | Ask your documents |
| `/jobs [add when \| text]` | `/reminders` | Reminders and scheduled jobs |
| `/mail` · `/calendar [days]` | `/mail` · `/calendar` | Owner only |
| `/models` · `/status` | `/models` · `/status` | Models, limits and service status |

Telegram already had `/ask`, `/documents`, `/reminders`, `/settings` and `/cancel`, and Discord `/ask`, `/memory` and `/settings`; they keep their original behaviour, which is why some Automation commands use other names. A public bot token only reaches the `public` workspace: it never sees the owner's private memory, documents or mail.

## Status

**Implemented and tested** (unit, integration and API tests in CI; mocks for external services):
catalog bots (1.x), AI gateway and all listed provider adapters, memory, knowledge with citations, approvals bound to the exact action, tasks with recovery, scheduler with leases, workflows, MCP server and client, HTTP API and console, tokens/allowlist/audit log, encrypted backups and restore, installer profiles, Docker Compose profiles, bot bridges.

**Experimental** — works in tests, not yet proven in daily use: Gmail, Google Calendar, Microsoft 365, IMAP/SMTP and CalDAV connectors (tested against recorded API shapes, **not** against real accounts), voice (whisper.cpp / Piper / cloud), OCR via Tesseract or a private OCR endpoint, n8n, Mute Sync, the distributed setup.

**Planned**: see [docs/ROADMAP.md](docs/ROADMAP.md).

## Documentation

- [Installation](docs/INSTALL.md) · [Configuration](docs/CONFIGURATION.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Automation and approvals](docs/AUTOMATION.md) · [HTTP API](docs/API.md) · [Integrations](docs/INTEGRATIONS.md) · [Knowledge and OCR](docs/KNOWLEDGE.md)
- [Architecture](docs/ARCHITECTURE.md) · [Security model](docs/SECURITY-MODEL.md) · [Testing](docs/TESTING.md)
- [Home server (old MacBook, Linux Mint)](docs/HOME-SERVER.md) · [Distributed setup](docs/DISTRIBUTED.md) · [Backup and restore](docs/BACKUP.md)
- [Upgrading from 1.x](docs/MIGRATION-2.0.md) · [Server migration](docs/MIGRATION-SERVER.md) · [AZ ecosystem](docs/ECOSYSTEM.md) · [Roadmap](docs/ROADMAP.md)
- [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) · [Support](SUPPORT.md)

## Repository layout

| Folder | Package | Purpose |
| --- | --- | --- |
| `core/` | `azella-core` | shared catalog, providers, Core API, Automation client |
| `telegram/` | `azella-telegram` | Telegram bot and Studio |
| `discord/` | `azella-discord` | Discord bot |
| `modules/` | `azella-modules` | AI gateway, memory, knowledge, documents, voice, notifications, security |
| `integrations/` | `azella-integrations` | mail, calendar, GitHub, files, web, n8n connectors (and the separate Mute Sync service) |
| `automation/` | `azella-automation` | assistant service, API, console, scheduler, MCP |
| `installer/` | `azella-cli` | the `azella` command |
| `deployments/`, `configs/` | — | systemd units, logrotate, example configuration |

The sample catalog records are fictional, see [CATALOG-RIGHTS.md](CATALOG-RIGHTS.md). MIT license; third-party terms in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
