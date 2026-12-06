# Security model

Azella acts on personal mail, calendars and documents, so the defaults are conservative. This page describes what is enforced in code; the test that covers each rule is listed in [TESTING.md](TESTING.md).

## Identities and permissions

- **Principals**: `owner`, `user:telegram:<id>`, `user:discord:<id>`, `service:<name>`. The owner's bot identities are listed in `AZELLA_OWNER_PRINCIPALS`.
- **Tokens**: random 32-byte values, shown once, stored as SHA-256 digests, revocable, optional expiry. Scopes limit each token. Admin tokens can only be created on the server's command line.
- **Bots act on behalf of users** only with the `delegate` scope. Delegated rights = token scopes ∩ the user's allowlist entry. Users not on the allowlist get 401.
- **Public bot isolation**: a token whose workspace is `public` never yields owner rights, even for the owner's own Telegram ID. Public users see only their own memory, tasks and jobs and the `public` knowledge workspace, and only `policy.public_tools`.
- **Owner-only**: mail, calendar, files, GitHub, workflows, tool/workflow scheduling, approvals, audit, tokens, backups, integrations.

## Actions

- Every tool has a risk class (read, write, external, destructive, system). Write/external/destructive/system actions on other people's data require approval by default: sending mail, calendar changes, file writes/moves/trash, GitHub writes, n8n triggers, external MCP tools, shell.
- **Approvals** are bound to the tool and the exact arguments (SHA-256 over canonical JSON), shown with that digest, single use, expiring (15 minutes by default), owner-only to approve. Any change to recipient, content or event needs a new approval.
- **Not available by default**: arbitrary shell (only allowlisted commands, always with approval), permanent file deletion (files go to a trash folder), system changes, sending data to unconfigured destinations.
- **File system**: only folders in `policy.filesystem_roots`; paths are resolved (symlinks, `..`) before the check; read-only roots are supported.
- **Web checks**: no private/LAN addresses unless enabled, `robots.txt` respected, no logins, CAPTCHA solving or paywall bypass.

## Prompt injection

Content from mail, documents, web pages, calendars, GitHub and MCP is wrapped as untrusted data and scanned for instruction-like patterns. Once a task has read such content, all write and external actions need approval, including those normally allowed or auto-approved. This limits what injected text can achieve; it does not make the model immune to being misled in its answers.

## Data handling

- **Secrets never stored in memory**: texts with passwords, API keys, tokens, private keys or card numbers are refused; logs pass through a redaction filter.
- **Data classes** (public < personal < sensitive < secret) decide which AI providers may receive a request. `legal` and `finance` knowledge workspaces are sensitive and local-only by default. Turning on a cloud provider for them is an explicit owner setting.
- **Encryption at rest** for OAuth tokens (AES-256-GCM). Encrypted backups (scrypt + AES-256-GCM) are the only backups that include `.env` and the master key.
- **OAuth** uses PKCE, a loopback redirect and the smallest scope per feature you connect (`gmail.read` → `gmail.readonly`; Microsoft `Mail.Send` only with `outlook.send`). Google has no drafts-only scope: `gmail.drafts` requests `gmail.compose`, which Google also allows for sending. Azella still sends only after an approval, but the token itself could send — connect it only if you need drafts.
- **Spend limits**: daily/monthly cost and token budgets in the AI gateway; requests are refused when a budget is reached.
- **Rate limiting**: per principal on the API; per provider concurrency and 429 back-off in the gateway.
- **Audit log**: hash-chained entries for tokens, approvals, tool calls, memory/knowledge changes and integrations; `azella-automation audit-verify` detects tampering.
- **Network exposure**: services bind to 127.0.0.1; Compose publishes ports on loopback only. Use a VPN (for example Tailscale) between machines, never a public port forward.

## Repository hygiene

`scripts/check_repo_hygiene.py` runs in CI and fails on committed `.env` files, databases, keys, Telegram sessions, owner token files, backups and high-signal credential patterns. Tests use synthetic data only.

## Known limitations

- Single-owner design: one owner per instance; multi-tenant hosting is not a goal.
- The SQLite database is protected by file permissions, not encrypted as a whole. Use full-disk encryption on laptops.
- Connectors are tested against mocked API responses; review the scopes you grant when connecting real accounts.

Report vulnerabilities privately as described in [SECURITY.md](../SECURITY.md).
