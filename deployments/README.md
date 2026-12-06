# Deployment files

- `systemd/` — user units as written by `azella setup` (shown for an account named `azella`; the installer generates them for your own paths) plus a daily backup timer:
  ```bash
  cp systemd/azella-backup.* ~/.config/systemd/user/
  systemctl --user daemon-reload && systemctl --user enable --now azella-backup.timer
  sudo loginctl enable-linger "$USER"   # start services at boot without logging in
  ```
- `logrotate/azella` — rotation for the process-mode log files (`~/.azella/logs`). systemd units log to the journal instead.
- The Compose file in the repository root covers Docker installs.

Guides: [home server](../docs/HOME-SERVER.md), [distributed setup](../docs/DISTRIBUTED.md), [installation](../docs/INSTALL.md).
