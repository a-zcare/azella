# Changelog

All notable changes. Versions follow [Semantic Versioning](https://semver.org/); Python packages use the PEP 440 spelling (`2.0.0a1` = `2.0.0-alpha.1`).

## [Unreleased] — 2.0.0-alpha.1

Pre-release. The 1.x bots are unchanged apart from the fixes below; everything else is new and alpha quality.

### Added
- **Automation service** (`automation/`, `azella-automation`): HTTP API and web console, task worker with leases and crash recovery, approvals bound to the exact action (digest, single use, expiry), policy engine with risk classes, prompt-injection taint tracking, scheduler (once/interval/cron, time zones, DST handling, retries, run history), workflows (daily briefing, weekly report, knowledge sync, memory cleanup, backup, custom), notifications (Telegram, Discord webhook, ntfy, e-mail, inbox, relay to bot users), MCP server and client, OAuth `connect` command.
- **Modules** (`modules/`, `azella-modules`): AI gateway for OpenAI, Anthropic, Gemini, OpenRouter, DeepSeek, Groq, Mistral, Azure OpenAI, Ollama, LM Studio, llama.cpp and OpenAI-compatible servers with routing, fallback, concurrency limits, retries, 429 handling, streaming, tool calling, structured output, embeddings, transcription/speech, usage and cost ledger, daily/monthly budgets and per-provider data classes; memory (SQLite FTS5 / PostgreSQL, semantic search, export/import, opt-out, secret rejection); knowledge base (PDF, DOCX, XLSX, CSV, TXT, Markdown, HTML, EML, OCR) with workspaces and cited answers; voice (whisper.cpp, Piper, espeak-ng, provider APIs); security (tokens, scopes, allowlist, AES-256-GCM, hash-chained audit log, path policy, rate limiter, redaction).
- **Integrations** (`integrations/`, `azella-integrations`): Gmail, Google Calendar, Microsoft Graph mail/calendar, IMAP/SMTP, CalDAV, GitHub, allowlisted files with trash, web monitoring (robots.txt, no private addresses), n8n webhooks. Experimental; tested against mocked APIs only.
- **Installer** (`installer/`, `azella-cli`, `install.sh`, `install.ps1`): profiles minimal/telegram/discord/bots/automation/studio/home-server/distributed/full/custom, preflight checks, systemd user units or PID-file services, Docker mode, `azella setup/start/stop/restart/status/logs/doctor/update/backup/restore/modules/config`, encrypted backups, update with backup and rollback.
- **Bot bridges**: Telegram `/assistant /tasks /approve /reject /memory /kb /jobs /mail /calendar /models /status` (voice dictation by replying to a voice note); Discord `/assistant /tasks /approve /reject /memories /documents /reminders /mail /calendar /models /status`; relay of reminders to bot users. Enabled only when configured.
- Docker: `automation` image, Compose profiles for every service, health checks, memory limits, restart policy, graceful stop, log rotation, loopback-only ports; tag-triggered GHCR publishing workflow.
- CI: tests for all seven packages, lint, type check, secret/hygiene scan, `pip-audit`, license policy, installer runs on Linux/macOS/Windows, Compose build and health checks.
- Documentation: installation, configuration, automation, API, integrations, knowledge/OCR, architecture, security model, testing, home server (MacBook), distributed setup, backup, migration to 2.0, troubleshooting, roadmap, ecosystem.

### Changed
- Package versions 1.0.0 → 2.0.0a1; bots require `azella-core==2.0.0a1`.
- Docker Compose services now belong to profiles: `docker compose up -d` alone no longer starts the bots; use `docker compose --profile bots up -d` or name the service ([migration](docs/MIGRATION-2.0.md)). The env file can be set with `AZELLA_ENV_FILE`.

### Fixed
- Telegram `/profile` raised `NameError` (`configured_markup` undefined) and never answered.

### Security
- Office XML, CalDAV and RSS parsing use `defusedxml`.
- Automation creates files with umask 077; notifications for other users never reach the owner's channels.

## [1.0.0] — 2026-11-30

First public release: Telegram catalog bot with Studio, Discord bot with standalone and Core modes, shared core package, optional Mute Sync service.
