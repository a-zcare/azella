# Upgrading from 1.x to 2.0

2.0 adds new packages; the bots' data formats are unchanged and no database migration is needed for them.

## What changed

| Area | 1.x | 2.0 |
| --- | --- | --- |
| Package versions | 1.0.0 | 2.0.0a1 (pre-release); `azella-core==2.0.0a1` is required by both bots |
| Docker Compose | `docker compose up -d` started Telegram and Discord | every service has profiles; use `docker compose --profile bots up -d` or name the service (`docker compose up -d telegram`) |
| Compose env file | `.env` | `${AZELLA_ENV_FILE:-.env}` (unchanged unless you set it) |
| Telegram volume | `telegram-data` | unchanged |
| New services | — | `automation`, `studio`, `postgres`, `n8n` (all opt-in) |
| Bot commands | — | extra Automation commands only when `AZELLA_AUTOMATION_URL`/`_TOKEN` are set; existing commands unchanged |
| `/profile` (Telegram) | failed with an internal error | fixed |

## Docker installs

```bash
cp .env .env.backup-$(date +%F)            # keep a copy
docker compose stop
git fetch --tags && git switch --detach v2.0.0-alpha.1   # or the commit you tested
docker compose --profile bots up -d --build
docker compose logs --tail=50 telegram
```

Rollback: `git switch --detach v1.0.0 && docker compose up -d --build telegram discord` (1.x had no profiles). The volume is the same in both versions.

## Native installs

Either keep running as before (`pip install ./core './telegram[...]' ./discord` from the checkout — versions are now 2.0.0a1), or move to the managed layout:

```bash
./install.sh --profile bots --import-env    # copies ./.env to ~/.azella/.env
```

The managed Telegram service uses `~/.azella` as its working directory, so `DATABASE_PATH` defaults to `~/.azella/data/azella.sqlite3`. Either copy the existing database there (stop the old service first, then `sqlite3 old.sqlite3 ".backup ~/.azella/data/azella.sqlite3"`) or set `DATABASE_PATH` to the existing absolute path in `~/.azella/.env`. Never run two pollers with the same token.

## Production bot on Google Cloud

Nothing in 2.0 changes the running Tg-Azella service, its VM, IAM, SSH or deployment. Moving that bot to this repository is a separate, owner-approved migration described in [MIGRATION-SERVER.md](MIGRATION-SERVER.md); keep the old checkout, data and rollback path until it has been verified.
