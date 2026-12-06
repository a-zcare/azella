# Backup and restore

## What a backup contains

`azella backup` writes `~/.azella/backups/azella-backup-YYYYMMDD-HHMMSSmmm.tar.gz` plus a `.sha256` file:

- everything under `~/.azella` except the virtual environment, logs, runtime files and previous backups;
- SQLite databases copied with SQLite's online backup API (consistent while services run);
- a manifest with a SHA-256 checksum for every file;
- in Docker mode, copies of the `telegram` and `automation` data volumes.

Plain backups **exclude** `.env` and `config/master.key`. Encrypted backups include them:

```bash
export AZELLA_BACKUP_PASSPHRASE='a long passphrase kept in your password manager'
azella backup --encrypt --keep 14        # .tar.gz.aze, scrypt + AES-256-GCM
```

Without the master key, OAuth tokens in a restored database cannot be decrypted (reconnect the accounts). PostgreSQL databases (Studio, optional Automation storage) need their own `pg_dump`.

## Schedule

- systemd timer: [deployments/systemd/azella-backup.timer](../deployments/systemd/azella-backup.timer) (daily 03:30, `--keep 14`).
- or the built-in `backup` workflow as a scheduler job (owner): `POST /api/v1/scheduler/jobs` with `{"name":"backup","kind":"cron","spec":"30 3 * * *","action":{"type":"workflow","name":"backup"}}`.

Copy backups to another device regularly.

## Restore

```bash
azella restore --verify-only ~/.azella/backups/azella-backup-20270101-033000123.tar.gz   # check only
azella restore ~/.azella/backups/azella-backup-20270101-033000123.tar.gz
```

Restore verifies every checksum first (and the passphrase for `.aze` files), stops the services, writes a **safety backup** of the current state to `backups/pre-restore/`, replaces the files atomically, removes stale SQLite WAL files and starts the services again. Files that are not in the backup are left in place. Docker volume copies are staged in `restore-volumes/` with instructions.

Archives with absolute paths, `..`, links or device files are rejected.

## 1.x bots

The Telegram bot's own SQLite backup commands keep working. For a manual copy of a 1.x installation see [MIGRATION-SERVER.md](MIGRATION-SERVER.md).
