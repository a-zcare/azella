# Migrate a Telegram service to Azella

These steps are for the VM operator. Run them in a maintenance window. Keep the old service, checkout, environment and databases available until the new service is accepted.

## Google Cloud VM

Your existing bot runs from a private `Tg-Azella` checkout on a Google Compute Engine VM. Run every command below in your own terminal on that VM. Nobody else needs access to it.

- Connect the way you usually do, for example `gcloud compute ssh VM_NAME --zone ZONE` or the console's SSH button.
- Optional extra rollback point: take a snapshot of the VM boot disk in the console before you start. Snapshots are billed by Google Cloud storage pricing, so check the cost before you create one.
- The new checkout uses the public HTTPS URL. After you accept the switch, the old checkout's deploy key is no longer needed. Remove it in the `Tg-Azella` repository settings and in `~/.ssh` on the VM. Do this only after the rollback window ends.
- Schedule downtime after rehearsing the backup, migration and restoration. Keep exactly one polling process for the production Telegram token.

## Prepare without interrupting polling

1. Identify the old unit and its dependencies with `systemctl status OLD_UNIT` and `systemctl cat OLD_UNIT` in your private terminal. Identify its service account, working directory, Python interpreter, `.env`, SQLite path, media directories and any Studio or worker services. For Compose, identify the project, services and volumes with `docker compose ps` from the old checkout.
2. As the service account, clone the public HTTPS URL into a new service directory. A deploy key is unnecessary.

   ```sh
   umask 077
   read -r -p 'Azella commit approved for rehearsal: ' AZELLA_SHA
   GIT_TERMINAL_PROMPT=0 git -c credential.helper= clone https://github.com/a-zcare/azella.git azella
   cd azella
   git cat-file -e "${AZELLA_SHA}^{commit}"
   git merge-base --is-ancestor "$AZELLA_SHA" origin/main
   git switch --detach "$AZELLA_SHA"
   test "$(git rev-parse HEAD)" = "$AZELLA_SHA"
   python3.12 -m venv .venv
   .venv/bin/python -m pip install ./core './telegram[studio,documents,gemini]'
   .venv/bin/python -m pip check
   ```

3. Copy the old `.env` locally using `install -m 600 OLD_ENV .env`. Retain the same bot token, owner, forum IDs and topic bindings. Check whether the old service also gets environment overrides from systemd or Compose. In the new copy, point `DATABASE_PATH`, media directories, sticker staging, job storage and backup directories at the new private data copies. For Studio, point `STUDIO_DATABASE_URL` at a restored PostgreSQL copy. Keep backup and restore destinations separate. Map group-specific catalog or avatar settings to `AZELLA_CATALOG_CHAT_ID` and `AZELLA_AVATAR_CHAT_ID` if needed. Enable publishing and sync after their bindings have been verified.
4. Prepare a new systemd unit using the old service account and equivalent hardening. Set `WorkingDirectory` to the new checkout and `ExecStart` to its absolute `.venv/bin/python -m azella.main`. The bot reads `.env` from that working directory. Use `systemd-analyze verify NEW_UNIT_FILE`, install the unit and run `sudo systemctl daemon-reload`. Leave the new unit stopped. For Compose, prepare a separate project and mount the private data copies at the configured container paths.

## Rehearse on restored copies

Create consistent rehearsal backups while the old service remains active. Restore
SQLite, PostgreSQL and media into paths and database names dedicated to the
rehearsal. Run `PRAGMA integrity_check` on restored SQLite files. Check row counts,
ownership and group permissions, recipe sources, media and pending jobs. Run the
Studio migration on the PostgreSQL copy with publishing and source sync disabled.
Use `python -m azella.classify_recipes` for a read-only taxonomy report.

Use a mock transport or dedicated test bot. Keep the production token, scheduled
jobs and publishing out of the rehearsal. Exercise restoration of the old
configuration and the original data format before scheduling the cutover. Record
the tested SHA, backup checksums and rollback result in the private operator log.

## Stop the old service and prepare the data copies

1. Stop all old writers, including any Studio, sync or publishing units, then stop the polling unit. Verify they are inactive.

   ```sh
   sudo systemctl stop OLD_UNIT
   systemctl is-active OLD_UNIT
   ```

2. Use the SQLite `.backup` command on the old database to create a consistent backup. Validate the result with `PRAGMA integrity_check` and keep an untouched copy. Copy the backup and referenced media files to the new locations, preserving service-account ownership. Include any scoped SQLite databases and local media directories the old installation uses.
3. When Studio is in use, take a fresh PostgreSQL dump using your server's established credential handling and restore it to a fresh database. Keep the original database and dump for rollback. Verify that the new `.env` names the copy, then run `.venv/bin/python -m azella.studio migrate` from the new checkout. A pinned catalog destination must match `AZELLA_CATALOG_CHAT_ID`. Stop and review mismatches before starting any worker.

## Switch and verify

1. Start the new polling unit with `sudo systemctl start NEW_UNIT` or start the new Compose project's Telegram service. Check `systemctl is-active NEW_UNIT` and `sudo journalctl -u NEW_UNIT -n 50 --no-pager`. The old unit should still report inactive. Investigate invalid credentials, duplicate polling, database errors or a failed background worker before proceeding.
2. From the operator account, try `/start`, search for a known existing record and open its card. Check the expected language, group access and any existing scheduled jobs. If using Studio, verify sign-in, catalog and media before reenabling its workers. Check that the publishing queue is paused while verifying destinations and routes. Confirm no duplicate sends before enabling automation.
3. Once accepted, update boot enablement for the units and keep the old unit stopped throughout the rollback window. Keep configuration and backups private on the server.

## Roll back

Stop the new workers, Studio and polling unit before starting the old services. The old checkout and environment already point to the old data. Preserve the new database and media for reconciliation because writes made after cutover will be present in the new copies. Confirm the old unit is active, logs show a single poller, and repeat the chat and catalog checks. Restore previous boot enablement if it changed. For Compose, stop the new project services and restart the old project with its original volumes.

## After acceptance

1. Keep the old checkout, `.env` and database copies for your rollback window, for example 14 days.
2. Disable the old unit from boot with `sudo systemctl disable OLD_UNIT`.
3. Remove the old deploy key (see Google Cloud VM above). The private `Tg-Azella` repository can then be archived.
4. To update later, run `git fetch --tags`, then `git checkout vX.Y.Z` in the new checkout. Reinstall the packages and run the Studio migration if you use it, then restart `NEW_UNIT`.
