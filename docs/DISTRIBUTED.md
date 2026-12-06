# Distributed setup (experimental)

Run parts of Azella on different machines. Each machine is one installation with a **role**:

| Role | Installs | Typical machine |
| --- | --- | --- |
| `public` | Telegram and/or Discord bots, no personal data | a small cloud VM |
| `private` | Automation, memory, knowledge, connectors | the home server |
| `worker` | Ollama (and optionally an OCR endpoint) | a Windows PC with WSL2 or a GPU box |

```bash
./install.sh --profile distributed --role public     # on the VM
./install.sh --profile distributed --role private    # at home
./install.sh --profile distributed --role worker --mode docker
```

## Connecting the nodes

Use a private network such as Tailscale (or WireGuard). Nothing at home is exposed to the internet.

- **public → private**: on the private node issue a *public-workspace* bot token (see [CONFIGURATION.md](CONFIGURATION.md#bot-bridge-telegramdiscord--automation)) and on the VM set `AZELLA_AUTOMATION_URL=http://<home-tailscale-ip>:8765` and `AZELLA_AUTOMATION_TOKEN`. Set `AZELLA_AUTOMATION_HOST=<home-tailscale-ip>` on the home node so the API listens only on the VPN interface. A public bot reaches only the `public` workspace; owner data stays unreachable even if the VM is compromised, and the token can be revoked from the console.
- **private → worker**: add the worker as a local provider in `azella.toml`:
  ```toml
  [ai.providers.pc]
  kind = "ollama"
  base_url = "http://<pc-tailscale-ip>:11434"
  models = ["qwen3:8b"]
  local = true
  max_data_class = "secret"
  ```
  and, for OCR, `AZELLA_OCR_ENDPOINT=http://<pc-tailscale-ip>:<port>/ocr` ([contract](KNOWLEDGE.md#ocr-endpoint)). When the PC is off, routes fall back to the next provider; local-only workspaces wait instead of using the cloud.
- **Devices view**: list nodes under `[nodes.*]` to see them online/offline in the console.

## Rules

- Keep **one** polling process per bot token. Moving a bot between machines = stop it on the old machine first.
- Each node has its own `.env`; never copy the private node's `.env` to the VM.
- Existing Google Cloud services are not moved or changed by this setup. Moving a running production bot is a separate, owner-approved migration ([MIGRATION-SERVER.md](MIGRATION-SERVER.md)).
