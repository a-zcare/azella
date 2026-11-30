# Azella Discord

Python 3.12+ Discord bot for owner-operated AI chat. Standalone mode connects to the AI provider configured by the operator. Core mode also supports shared catalogs, account links and managed delivery.

## Standalone

Install with `python3.12 -m pip install ../core .` in a virtual environment. Set these variables in the process environment using your own Discord application and bot token:

| Variable | Value |
| --- | --- |
| `AZELLA_MODE` | `standalone` |
| `DISCORD_BOT_TOKEN` | Your application's bot token |
| `AZELLA_STANDALONE_OWNER_ID` | Your Discord **user** ID |
| `AZELLA_AI_PROVIDER` | `ollama` (default) or `openai` |
| `AZELLA_AI_MODEL` | An installed Ollama chat model or an OpenAI Chat Completions model available to your account |
| `OPENAI_API_KEY` | Your API key when using OpenAI |
| `DISCORD_SYNC_COMMANDS` | `true` for the initial command sync, then `false` |

Use local Ollama on `127.0.0.1:11434` or set `OLLAMA_BASE_URL=http://ollama:11434` for the Compose profile. OpenAI receives the question using your API account and may charge that account. The provider receives the selected model and question, without Discord identifiers. Standalone stores no conversation history. The owner can use `/ask` in a direct message to the bot. `/help` and `/menu` explain usage. Core settings and installation are unnecessary. Keep delivery, conversational messages and member verification off.

Run `python -m azella_discord.check` for offline configuration validation, then `python -m azella_discord.runtime` to start the bot. To stop standalone, terminate this process. If rolling a dedicated app back to a previous configuration, restore that configuration and sync its commands once. Use a dedicated Discord application for standalone so syncing its commands leaves Core applications unaffected.

## Core mode

Start Studio with its PostgreSQL migrations applied. Set `AZELLA_MODE=core`, `AZELLA_CORE_URL`, `AZELLA_CORE_KEY_ID` and `AZELLA_CORE_SECRET` in the Discord environment. Take the values from the scoped Discord credential configured in the Studio process's `AZELLA_CORE_CREDENTIALS`. Use TLS when Studio and Discord communicate across hosts or containers. Check the implemented scopes in [Core routes](../core/azella_core/api/routes.py). Enable delivery, conversation or member-verification flags only for a server where the application has the corresponding permissions.
