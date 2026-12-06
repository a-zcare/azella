# Installation

Azella installs per **profile** (a set of modules). Nothing heavy — local models, OCR, n8n, PostgreSQL — is installed unless you ask for it.

## Requirements

- Linux (Ubuntu 22.04+/Debian 12+/Linux Mint 21+), macOS 13+, or Windows 10/11 (native Python or WSL2).
- Python 3.12 or newer for native installs (`python3 --version`). Linux Mint 21 / Ubuntu 22.04 ship 3.10: install [uv](https://docs.astral.sh/uv/) and run `uv python install 3.12`, or use Docker.
- Docker Engine with Compose v2 for Docker installs.
- RAM/disk: see the profile table in the [README](../README.md#profiles). The installer checks memory, free disk space, CPU architecture, Python, Docker, ports and network access before changing anything.

## Native install (Linux, macOS, WSL2)

```bash
git clone https://github.com/a-zcare/azella.git
cd azella
./install.sh                                   # interactive: pick a profile
./install.sh --profile home-server --yes       # non-interactive
./install.sh --profile custom --modules telegram,automation,knowledge --yes
./install.sh --profile automation --check-only # preflight only
./install.sh --profile full --dry-run          # show every step, change nothing
```

What it does:

1. Preflight checks (`✔`, `!` warning, `✘` error). Errors stop the install unless you pass `--force`.
2. Creates `~/.azella` (or `$AZELLA_HOME`) with mode 0700: `config/azella.toml`, `.env` (0600), `data/`, `logs/`, `backups/`, `run/`.
3. Creates a virtual environment `~/.azella/venv` and installs only the packages the chosen modules need, then runs `pip check`.
4. Installs systemd **user** units when available (`--no-systemd` uses PID files and rotated log files instead) and links the `azella` command into `~/.local/bin`.
5. For the automation module, issues an owner API token into `~/.azella/config/owner-token.txt` (0600). Store it in a password manager and delete the file.

To keep services running after logout and at boot: `sudo loginctl enable-linger "$USER"`.

Existing 1.x installation with a `.env` in the checkout: add `--import-env` to copy it into `~/.azella/.env`.

## Windows

```powershell
git clone https://github.com/a-zcare/azella.git; cd azella
.\install.ps1 -Profile Automation
.\install.ps1 -Profile Full -Mode docker      # Docker Desktop
.\install.ps1 -Profile Custom -Modules telegram,automation
```

Services run as background processes managed by `azella start|stop` (no Windows service is registered). For an always-on machine, WSL2 with systemd is the better choice: `wsl --install -d Ubuntu`, enable systemd in `/etc/wsl.conf`, then use `./install.sh`.

## Docker

```bash
cp .env.example .env && chmod 600 .env
docker compose up -d --build telegram                 # one service
docker compose --profile bots up -d --build           # Telegram + Discord
docker compose --profile automation up -d --build     # assistant API/console on 127.0.0.1:8765
docker compose --profile home-server up -d --build    # Telegram + assistant
docker compose --profile full up -d --build           # + Discord, Studio, PostgreSQL
docker compose --profile ollama up -d ollama          # optional local models
```

Or let the installer manage Compose: `./install.sh --profile full --mode docker` (then `azella start/stop/status/logs` call Compose with your `~/.azella/.env`).

- Create the owner token: `docker compose exec automation azella-automation token issue --owner`.
- Bots reach the assistant inside Compose at `AZELLA_AUTOMATION_URL=http://automation:8765`.
- Documents for the knowledge base: mount a folder with `AZELLA_DOCUMENTS_DIR=/path/to/docs` (read-only inside the container at `/documents`).
- OCR in the image: `AZELLA_OCR=1 docker compose --profile automation build`.
- All published ports bind to `127.0.0.1`. Use a VPN such as Tailscale for remote access; do not expose them publicly.
- Data lives in named volumes (`telegram-data`, `automation-data`, `postgres-data`, ...). `docker compose down` keeps them; `down --volumes` deletes them.

Images are built locally. A tag-triggered workflow can publish them to `ghcr.io/a-zcare/azella-*`; no image has been published for 2.0.0-alpha.1 yet.

## After installing

```bash
azella config validate      # .env and azella.toml
azella start                # or: azella start automation
azella status
azella logs automation -f
azella doctor               # preflight + configuration + services + API health + backups
```

Add an AI provider: set for example `GEMINI_API_KEY` and `GEMINI_MODEL`, or `OLLAMA_MODEL` with a running Ollama, in `~/.azella/.env`, then `azella restart automation`. See [CONFIGURATION.md](CONFIGURATION.md).

## Modules

```bash
azella modules list
azella modules enable voice           # installs packages and updates the config
azella restart                        # apply
azella modules disable discord
```

Dependencies are resolved automatically (`ocr` pulls in `knowledge` and `automation`). Disabling never deletes data.

## Updating and rolling back

```bash
azella update --check          # what would change
azella update                  # origin/main; or a tag: --ref v2.0.0-alpha.2
azella update --rollback       # back to the previous commit
```

`update` refuses to run over local changes in the checkout, makes a backup, stops the services, checks out the new version, reinstalls packages (native mode; Docker mode rebuilds on start) and starts the services again. If the checkout or installation fails it returns to the previous commit and restarts the old version; the pre-update backup path is printed for a data restore.

## Running from source (developers)

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ./core -e './telegram[dev,studio,documents,gemini]' -e './discord[dev]' \
  -e ./installer -e './modules[dev,security,documents]' -e ./integrations -e './automation[dev,integrations,documents]'
python -m azella.main            # Telegram (reads .env from the current folder)
azella-discord                   # Discord
azella-automation serve          # assistant on 127.0.0.1:8765 (AZELLA_HOME defaults to ~/.azella)
```

Sample catalog for Telegram: `python -m azella.seed_catalog data/azella.sqlite3` (creates a new file). Offline demo: `python -m azella.demo --language en`.

## Ollama with the 1.x bots

Set `OLLAMA_BASE_URL=http://ollama:11434` (Compose) or `http://127.0.0.1:11434`, `AI_PROVIDER=ollama` for Telegram and `AZELLA_AI_PROVIDER=ollama` for Discord, and `OLLAMA_MODEL` / `AZELLA_AI_MODEL`. Then `docker compose --profile ollama up -d ollama` and `docker compose exec ollama ollama pull MODEL`. Check each model's license.

## Uninstall

`azella stop`, remove the systemd units (`systemctl --user disable --now 'azella-*'`, delete `~/.config/systemd/user/azella-*`), then delete `~/.azella` **after** copying any backups you want to keep.
