# Optional Mute Sync service

Mute Sync manages private group mute lists for Discord. This Compose overlay
runs its Go server and browser dashboard alongside Azella. It builds from a
pinned commit in the [standalone Mute Sync repository](https://github.com/a-zcare/discord-mute-sync).
The service has its own network, OAuth application and SQLite volume. Azella
Core and the Telegram and Discord bots can run independently.

## Start

Use Docker Compose with Git build context support. Configure a separate Discord
OAuth application for Mute Sync and register the callback documented in the
[upstream installation instructions](https://github.com/a-zcare/discord-mute-sync/blob/ea159de108b6cdb8ab327d629558a4856d43797e/INSTALLATION.md).
Keep these settings in your untracked `.env` file:

- `MUTE_SYNC_ORIGIN` is the HTTPS origin used by visitors.
- `MUTE_SYNC_DISCORD_CLIENT_ID` and `MUTE_SYNC_DISCORD_CLIENT_SECRET` belong to
  the Mute Sync OAuth application.
- `MUTE_SYNC_PORT` defaults to 8080. The backend binds to loopback. Configure
  your HTTPS reverse proxy to use that port.

Run these commands from the Azella repository root:

```sh
docker compose -f docker-compose.yml -f integrations/mute-sync/compose.yaml up -d --build --wait mute-sync
curl -fsS http://127.0.0.1:8080/healthz
```

Open the configured HTTPS origin to use the dashboard. The Go server and its
dashboard are available under the upstream MIT license.

## Client compatibility

The web dashboard supports manual workflows without a Discord client
modification. The optional GPL-licensed Vencord plugin is distributed by Mute
Sync. Discord client updates may break it, and unauthorized client
modifications can lead to account restrictions. Automatic voice mute is
experimental and opt-in. See the [upstream compatibility notes](https://github.com/a-zcare/discord-mute-sync#discord-client-modification-risk)
before installing the plugin.

## Update and rollback

Use the [upstream backup instructions](https://github.com/a-zcare/discord-mute-sync/blob/ea159de108b6cdb8ab327d629558a4856d43797e/INSTALLATION.md)
to take an independent SQLite backup before updating the service pin. Check
`/healthz` after rebuilding. To disable the integration, stop only
`mute-sync` with the same Compose files. To roll back a changed pin, restore
the previous overlay and rebuild. If an update changed the SQLite schema,
restore its matching backup with the service stopped and retain the current
database separately.
