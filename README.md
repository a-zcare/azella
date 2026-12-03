# Azella

Azella is a Telegram and Discord assistant for personal catalogs and optional AI. Telegram supports saving and finding films, series, anime, books, recipes, places and articles. Discord offers `/help`, `/menu` and owner-only `/ask` in standalone mode. With Studio and the Core API configured, Discord can also use linked accounts, catalog cards, conversations and queued delivery.

- [Core](core/) contains shared providers, catalog storage and command metadata, plus the optional versioned API.
- [Telegram](telegram/) uses SQLite and optionally Studio on PostgreSQL.
- [Discord](discord/) can use Ollama or OpenAI independently. Core mode connects to your Studio instance over authenticated HTTP.

The seven [sample records](CATALOG-RIGHTS.md) are fictional. Telegram and Discord ship as separate Python packages alongside the core package.

## Quick start with Docker Compose

1. Install Docker with the Compose plugin and clone the repository.

   ```sh
   git clone https://github.com/a-zcare/azella.git
   cd azella
   cp .env.example .env
   chmod 600 .env
   ```

2. Uncomment and fill `BOT_TOKEN` from Telegram's BotFather and `OWNER_ID` for your Telegram account. For Discord, use the Developer Portal to create an application and bot, authorize it in your server with the `bot` and `applications.commands` scopes, and set `DISCORD_BOT_TOKEN` and `AZELLA_STANDALONE_OWNER_ID`. Configure the Discord provider and model and set `DISCORD_SYNC_COMMANDS=true` for initial slash command registration.
3. Start whichever bots you configured.

   ```sh
   docker compose up --build -d telegram
   docker compose logs --tail=30 telegram
   ```

   For both bots, use `docker compose up --build -d telegram discord`. Talk to the Telegram bot with `/start` and use `/help` in Discord. Configure the standalone Discord AI provider before starting Discord.

For Ollama in Compose, set `OLLAMA_BASE_URL=http://ollama:11434`, `AI_PROVIDER=ollama` for Telegram and `AZELLA_AI_PROVIDER=ollama` for Discord. Set `OLLAMA_MODEL` and/or `AZELLA_AI_MODEL` to your chosen model tag.

```sh
docker compose --profile ollama up -d ollama
docker compose exec ollama ollama pull YOUR_MODEL_TAG
docker compose up -d telegram discord
```

Ollama downloads model files on first setup. Verify the license for the model you select. For standalone OpenAI, set `AZELLA_AI_PROVIDER=openai` in Discord or `AI_PROVIDER=legacy` in Telegram and supply your own `OPENAI_API_KEY`. Telegram also supports Gemini with `AI_PROVIDER=gemini`, `GEMINI_API_KEY` and `GEMINI_MODEL`. External providers receive the data sent for the selected feature and may bill your account. Enable Telegram AI in the owner's settings after configuring it.

## Run locally

Use Python 3.12 or newer on Linux or macOS. Run these commands from the checkout with `.env` configured.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install ./core './telegram[studio,documents,gemini]' ./discord
python -m azella.main
# In a separate shell with the environment activated:
azella-discord
```

For a sample library, before starting Telegram run `python -m azella.seed_catalog data/azella.sqlite3`. This creates a new file. Browse an offline demo with `python -m azella.demo --language en`.

For Studio, see [Telegram setup](telegram/README.md). For a Core-backed Discord installation, see [Discord setup](discord/README.md). Keep Studio and Core on a private network or behind a trusted TLS endpoint.

## Optional Mute Sync

Use the [Mute Sync Compose overlay](integrations/mute-sync/) to run the Go
service and dashboard alongside Azella. It uses separate OAuth credentials and
storage. See the integration guide for the optional Vencord plugin's
compatibility limits.

## Update

Back up your private configuration and database or volume, fetch tags, then check out the desired release tag. Rebuild the Compose services or reinstall the three local packages in your virtual environment. Follow the release notes for any data migrations. Keep the previous code and database snapshot as a rollback pair.

See [server migration](docs/MIGRATION-SERVER.md), [contributing](CONTRIBUTING.md) and [security](SECURITY.md).
