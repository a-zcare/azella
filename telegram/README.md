# Azella Telegram

Standalone Telegram catalog assistant with SQLite, optional Studio, and opt-in AI. The local demo and seed require no account or network.

## Install and seed

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install ../core .
python -m azella.seed_catalog data/azella.sqlite3
python -m azella.demo --language en
```

The seed creates a new database with seven fictional records. The bot's existing SQLite search stores anime with films and articles with books, retaining the original catalog kind. See [catalog rights](../CATALOG-RIGHTS.md).

## Telegram and AI

Copy `.env.example` to `.env` and set `BOT_TOKEN` to your BotFather token and `OWNER_ID` to your numeric Telegram account ID. Run `python -m azella.main` to start polling your bot. This connects to Telegram. Keep data and credentials local.

The catalog works with `AI_PROVIDER=none`. For local AI, run your own Ollama, set `AI_PROVIDER=ollama` and `OLLAMA_MODEL` to an installed model, then enable AI in the owner's settings. With a personal Gemini key, install `.[gemini]` and set `AI_PROVIDER=gemini`, `GEMINI_API_KEY` and `GEMINI_MODEL`. The existing OpenAI adapter uses `AI_PROVIDER=legacy` and `OPENAI_API_KEY`. All modes run without the private Core.

## Optional Studio

Install `.[studio,documents]` and configure `STUDIO_DATABASE_URL` for a new PostgreSQL database you control. Run `python -m azella.studio --help` for local configuration, migration, administrator creation and startup commands. SQLite and Studio use separate stores. Keep sync, external workers, group-photo writes and publishing off unless configuring them deliberately for your own installation.

The catalog publisher accepts one `AZELLA_CATALOG_CHAT_ID` for a Telegram supergroup you manage. Set it before migration or rerun the Studio migration on a database whose destination has never been set. The migration pins the destination for that database. Configure explicit category topic IDs, review the enabled policies and keep publishing paused until you are ready. `AZELLA_AVATAR_CHAT_ID` optionally permits managing photos for a group you administer. Set `TARGET_CHAT_ID` to the same group for the bot’s scheduler. Photo writes also require `AZELLA_GROUP_AVATAR_WRITES=true`. Omit both destinations for private-chat use.

Use a fresh database for new installations. For an existing deployment, use the [migration guide](../docs/MIGRATION-SERVER.md).

## Local checks

Install `.[dev,studio,gemini,documents]` and run `python -m pytest -q` for the bundled offline tests. Build with `python -m build` and verify the wheel with `python scripts/check_release_package.py dist/*.whl`.

### Studio recipe taxonomy preview

With Studio configured, run `python -m azella.classify_recipes` against a
restored staging database. It reports suggested categories and review counts
without changing recipe tags, revisions or publishing state. Add `--details`
only for a private report when you need internal recipe IDs. The preview does
not print titles, ingredients or source content.
