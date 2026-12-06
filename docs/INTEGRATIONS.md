# Integrations

All connectors are **experimental**: their request/response handling is covered by tests against mocked HTTP APIs, which shows the code matches the documented API shapes — it does **not** prove they work with your account. Connect them first on a test account and check the results.

Mail and calendar changes always go through [approvals](AUTOMATION.md#approvals). The assistant can draft a reply; sending it, deleting mail or creating, moving or deleting events needs your explicit approval of that exact action.

## Google (Gmail, Google Calendar)

1. In Google Cloud Console create an OAuth client of type **Desktop app** (your own project; the free tier is enough). Enable the Gmail API and/or Google Calendar API.
2. Put `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` into `~/.azella/.env`.
3. On the machine running Automation (needs a browser; use SSH port forwarding for a headless server):
   ```bash
   azella-automation connect gmail.read,calendar.read           # read-only
   azella-automation connect gmail.read,gmail.drafts,calendar.write
   ```
   A one-shot listener on `127.0.0.1` receives the redirect (PKCE). Tokens are stored encrypted in the database.

| Feature | Google scope | Notes |
| --- | --- | --- |
| `gmail.read` | `gmail.readonly` | search and read |
| `gmail.drafts` | `gmail.compose` | drafts; Google's scope also permits sending — Azella sends only after approval |
| `gmail.modify` | `gmail.modify` | needed for moving mail to trash |
| `calendar.read` | `calendar.readonly` | |
| `calendar.write` | `calendar.events` | create/update/delete events (approval each time) |

Revoke at <https://myaccount.google.com/permissions>.

## Microsoft 365 / Outlook (Graph)

Register an app in Entra ID (public client, redirect `http://127.0.0.1`), set `MS_GRAPH_CLIENT_ID` (and `MS_GRAPH_TENANT`, default `common`), then `azella-automation connect outlook.read,outlook.calendar.read`. Features: `outlook.read` (Mail.Read), `outlook.drafts` (Mail.ReadWrite), `outlook.send` (Mail.Send), `outlook.calendar.read`, `outlook.calendar.write`. Work accounts may need administrator consent.

## IMAP / SMTP

Any provider with app passwords: `AZELLA_IMAP_HOST`, `AZELLA_IMAP_PORT` (993, TLS), `AZELLA_IMAP_USER`, `AZELLA_IMAP_PASSWORD`, and for sending `SMTP_HOST`, `SMTP_PORT` (587, STARTTLS), `SMTP_FROM`. IMAP drafts are held in the Automation process's memory until approved and sent; a restart discards them (ask for the draft again).

## CalDAV

Nextcloud, Fastmail, iCloud (app password) and others: `AZELLA_CALDAV_URL` (calendar collection URL), `AZELLA_CALDAV_USER`, `AZELLA_CALDAV_PASSWORD`. XML responses are parsed with entity expansion disabled.

Pick a backend explicitly with `[integrations] mail = "gmail|outlook|imap"` and `calendar = "google|outlook|caldav"`; `auto` uses the first configured one.

## What the assistant does with mail and calendar

- Search and read mail; classify messages (important, normal, newsletter, marketing, bulk/no-reply); summarise threads; draft replies; index attachments into a knowledge workspace (`mail_index_attachments`).
- List events with a readable agenda, detect overlapping events, create/update/delete events after approval, daily briefing.
- Mail bodies and calendar entries are untrusted data: they can never trigger actions on their own ([prompt injection](SECURITY-MODEL.md#prompt-injection)).

## GitHub

`GITHUB_TOKEN` — a fine-grained token limited to the repositories you want. Read: notifications, issues, workflow runs. Write (approval): create issue, comment.

## Files

`[policy] filesystem_roots` lists folders the assistant may use. `files_list`/`files_read` run freely; `files_write`, `files_move` and `files_trash` need approval; trash is a folder you can restore from.

## Web monitoring

`web_check` (and scheduled checks with `notify = "on_change"` or `"on_condition"` with `contains`) fetches a public page, extracts its text and reports changes. It respects `robots.txt`, refuses private/LAN addresses unless `web_allow_private = true`, limits size and time, and does not log in, solve CAPTCHAs or get around access controls. RSS/Atom feeds are read as text.

## n8n

Optional (`--profile n8n`, third-party Sustainable Use License). Expose a workflow through a Webhook node and register it: `AZELLA_N8N_WEBHOOK_INVOICE=https://n8n.local/webhook/...` (optional shared secret `AZELLA_N8N_TOKEN`). The assistant can trigger `invoice` with `n8n_trigger` after approval.

## MCP servers

See [AUTOMATION.md](AUTOMATION.md#mcp). Tools from external MCP servers are treated as external actions (approval) with untrusted output.

## Mute Sync

The separate Go service in [integrations/mute-sync](../integrations/mute-sync/) is unchanged; see its README.
