# Troubleshooting

Start with `azella doctor`: it re-runs the preflight checks, validates `.env` and `azella.toml`, shows each service, probes the Automation API and checks the last backup.

| Symptom | Cause and fix |
| --- | --- |
| `install.sh`: "Python 3.12 or newer is required" | Mint 21/Ubuntu 22.04: install uv, `uv python install 3.12`, rerun. macOS: `brew install python@3.12`. |
| "Python venv support is missing" | `sudo apt install python3-venv` |
| Preflight `✘ Disk space` | free space or install to another disk: `AZELLA_HOME=/mnt/data/azella ./install.sh` |
| `azella: command not found` | add `~/.local/bin` to `PATH` or run `~/.azella/venv/bin/azella` |
| Services stop after logout | `sudo loginctl enable-linger "$USER"` |
| Telegram: "another instance is running" / `TelegramConflictError` | two pollers use the same token (old service, another machine, Docker and native). Stop all but one. |
| Telegram bot silent, no errors | wrong `BOT_TOKEN`/`OWNER_ID`; `azella config validate`; `azella logs telegram` |
| Automation commands answer "not reachable" | `AZELLA_AUTOMATION_URL` wrong or service down: `curl http://127.0.0.1:8765/healthz`; in Compose use `http://automation:8765` |
| "You do not have access to this Automation feature" | the user is not allowlisted (`azella-automation allow user:telegram:<id>`), or the bot token lacks the scope |
| Owner gets no owner rights through the bot | your ID is missing from `AZELLA_OWNER_PRINCIPALS`, or the bot token's workspace is `public` (by design) |
| Tasks stay `queued` with "Retrying" | no AI provider reachable or a budget reached: `azella-automation` logs, console → Models (`budget_block`, `last_error`) |
| HTTP 503 from `/knowledge/ask` in legal/finance | local-only workspace without a local model; configure one or change the workspace policy deliberately |
| "PDF has no text layer" | scanned PDF: enable OCR (Tesseract or `AZELLA_OCR_ENDPOINT`) |
| Approval refused: "The action changed after it was shown" | the arguments differ from what was approved; review the new request |
| OAuth connect fails on a headless server | run `ssh -L <port>:127.0.0.1:<port>` for the port printed by `connect`, or connect on a desktop and restore the database |
| `docker compose up -d` starts nothing | 2.0 uses profiles: `docker compose --profile bots up -d` |
| Container unhealthy | `docker compose ps`, `docker compose logs automation`; Telegram health needs a heartbeat within 3 minutes of start |
| Restore: "Wrong passphrase or damaged backup" | check `AZELLA_BACKUP_PASSPHRASE`; verify the `.sha256` file |
| Update stopped: "has local changes" | commit or stash changes in the checkout, then `azella update` |

Logs: `azella logs <service> -f` (systemd: `journalctl --user -u azella-<service>`; process mode: `~/.azella/logs/`). Secrets are redacted in Automation logs; still review logs before sharing them.
