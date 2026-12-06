# Home server: an old MacBook with Linux Mint

Target: a 2012–2013 MacBook (Intel, 8 GB RAM) running Linux Mint as an always-on Azella server with the `home-server` profile: Telegram bot + Automation on SQLite, AI from cloud providers, optional OCR and n8n.

> **Not yet measured on that hardware.** The numbers below are planning estimates and measurements from a modern development machine (WSL2, x86-64). Measure on your MacBook with `azella doctor` and `azella status` before relying on it, and keep heavier modules off until you have.

## What to expect

| Component | Planning figure (RAM) | Measured elsewhere |
| --- | --- | --- |
| Telegram bot | ~180 MB | — |
| Automation (idle) | ~220 MB budget | ~36 MiB idle in Docker on the dev machine |
| Tesseract OCR (per page, while running) | ~150 MB | — |
| Ollama with a 3–4 B model | 3–5 GB, slow on a 2012 CPU without AVX2 | not recommended here |

Cloud models do the heavy lifting; the MacBook stores data, runs the schedule and talks to Telegram. Local LLMs on this CPU are possible only with very small models and are slow — put them on a stronger worker instead ([distributed setup](DISTRIBUTED.md)).

## 1. Prepare the machine

1. Install **Linux Mint 22** (Python 3.12 included). Mint 21 also works: install [uv](https://docs.astral.sh/uv/) and `uv python install 3.12`.
2. Wi-Fi on these models usually needs the Broadcom driver: *Driver Manager → bcmwl-kernel-source* (or use Ethernet, which is better for a server anyway).
3. Fan control: `sudo apt install mbpfan && sudo systemctl enable --now mbpfan`.
4. Prefer an SSD. Enable full-disk encryption at install time if the machine could be stolen.
5. Updates: `sudo apt install unattended-upgrades` and enable security updates in *Update Manager → Preferences*.

## 2. Keep it awake

```bash
# Ignore the lid and never suspend
sudo sed -i 's/^#\?HandleLidSwitch=.*/HandleLidSwitch=ignore/; s/^#\?HandleLidSwitchExternalPower=.*/HandleLidSwitchExternalPower=ignore/; s/^#\?HandleLidSwitchDocked=.*/HandleLidSwitchDocked=ignore/' /etc/systemd/logind.conf
sudo systemctl restart systemd-logind
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

Also set *Power Management → On AC power → Never* for suspend and screen-off in Cinnamon if you keep a desktop session. Check with `systemctl status sleep.target` (should be "masked").

**Power loss**: the battery acts as a small UPS. To start again after the battery is exhausted, some Intel Macs can be set to power on when AC returns (a chipset register, e.g. `setpci -s 0:1f.0 0xa4.b=0` on some models). This is model-specific, not verified here, and must be re-applied at every boot — research your exact model before using it.

## 3. Install Azella

```bash
sudo apt install git python3-venv
git clone https://github.com/a-zcare/azella.git ~/azella && cd ~/azella
./install.sh --profile home-server
nano ~/.azella/.env        # BOT_TOKEN, OWNER_ID, one AI provider (e.g. GEMINI_API_KEY + GEMINI_MODEL),
                           # AZELLA_OWNER_PRINCIPALS=user:telegram:<your id>
azella config validate
sudo loginctl enable-linger "$USER"      # services start at boot without logging in
azella start && azella status
```

The profile sets `max_parallel_tasks = 1` and `knowledge.ocr = false`. Connect the Telegram bot to the assistant: issue a token for it (see [CONFIGURATION.md](CONFIGURATION.md#bot-bridge-telegramdiscord--automation)) and set `AZELLA_AUTOMATION_URL=http://127.0.0.1:8765` and `AZELLA_AUTOMATION_TOKEN` in `.env`, then `azella restart telegram`.

Optional: `azella modules enable ocr` (installs nothing system-wide; install `tesseract-ocr` with apt), n8n via Docker (`--profile n8n`, ~400 MB RAM).

## 4. Recovery after crashes and power cuts

- systemd restarts crashed services (`Restart=on-failure`) and starts them at boot (linger).
- SQLite runs in WAL mode; interrupted tasks resume from the queue, interrupted scheduler runs are marked and the schedule continues, missed one-time reminders fire on the next start.
- Telegram's single-poller lock (`data/.azella-runtime.lock`) is released by the OS when the process dies.

## 5. Logs, disk and backups

```bash
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/azella.conf
sudo systemctl restart systemd-journald
cp ~/azella/deployments/systemd/azella-backup.* ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now azella-backup.timer   # daily, keeps 14
```

`azella doctor` warns about low disk space, stopped services, an unreachable API and old backups. Copy backups off the machine (USB disk, another computer over Tailscale); set `AZELLA_BACKUP_PASSPHRASE` and use `azella backup --encrypt` for copies that include `.env`. See [BACKUP.md](BACKUP.md).

## 6. Remote access

Do not forward ports on your router. Install [Tailscale](https://tailscale.com/) (`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`) and open the console at `http://<macbook-tailscale-ip>:8765` after setting `AZELLA_AUTOMATION_HOST` to the Tailscale address — or keep it on loopback and use `ssh -L 8765:127.0.0.1:8765 macbook`.

## Measuring

```bash
azella status; azella doctor
systemctl --user status 'azella-*' | grep -E 'Memory|CPU'
free -m; df -h ~; uptime
```

Please record what you measure (model, RAM, idle and busy memory per service) — those are the figures this page should eventually show.
