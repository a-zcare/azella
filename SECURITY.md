# Security policy

## Supported versions

| Version | Security fixes |
| --- | --- |
| 2.0.x pre-releases | latest pre-release only |
| 1.0.x | yes, until 2.0.0 stable |

## Reporting a vulnerability

Report privately through the repository's **Security** tab → **Report a vulnerability**. Do not open a public issue. Include the version, affected component (bot, Automation, installer, connector), steps to reproduce and impact. Redact bot tokens, API keys, OAuth tokens, IDs, database URLs and personal data from logs and configuration before sharing.

## Operating safely

- Keep secrets in `~/.azella/.env` (mode 0600) or a service environment, never in Git, `azella.toml`, issues or logs.
- Keep the Automation API and Studio on `127.0.0.1` or a VPN (Tailscale/WireGuard). Do not forward these ports to the internet.
- Give the public bot a `public`-workspace token; give the owner bot a separate token. Revoke tokens you no longer use (`azella-automation token revoke`).
- Leave approvals on for sending, deleting and calendar changes. Add tools to `auto_approve` only if you accept that they run without asking.
- Use encrypted backups (`azella backup --encrypt`) for copies that leave the machine, and full-disk encryption on laptops.
- Use a test bot, test accounts and a disposable database for development.

How the protections work: [docs/SECURITY-MODEL.md](docs/SECURITY-MODEL.md).
