# Automation: assistant, tasks, approvals, scheduler

`azella-automation serve` runs one process with the HTTP API and console, the task worker and the scheduler. State lives in one database (SQLite by default, PostgreSQL optional), so a restart or power loss never loses tasks, approvals, schedules or memory.

## How a request runs

1. A request (`/assistant` in a bot, the console, `POST /api/v1/assistant`, a scheduled job) becomes a **task** with an ID, status (`queued`, `running`, `waiting_approval`, `succeeded`, `failed`, `cancelled`) and an event history.
2. The worker claims the task with a **lease**. If the process dies, the lease expires and the task is picked up again on the next start (`attempts` increases).
3. The assistant calls the AI gateway with the tools this user may use. Each tool call is validated against its JSON schema, then the **policy** decides: `allow`, `approve` or `deny`.
4. `approve` pauses the task (`waiting_approval`) and notifies the owner. The approval shows the exact tool, arguments and a SHA-256 digest of them.
5. After a decision the task resumes. Approved → the tool runs once with exactly the approved arguments. Rejected → the assistant is told the user declined and continues without it.
6. If every AI provider is down, the task goes back to the queue with a retry time instead of failing; it fails only after the retries are used up.

Limits: `policy.max_steps` tool calls per task (default 8), `automation.max_parallel_tasks` tasks at once (default 2), the AI gateway's concurrency and budget limits.

## Tools and risks

| Tool | Risk | Default for the owner |
| --- | --- | --- |
| `time_now`, `tasks_list`, `memory_search`, `knowledge_search`, `knowledge_ask`, `schedule_list`, `files_list`, `files_read`, `mail_search`, `mail_read`, `calendar_list`, `web_check`, `github_notifications`, `github_issues`, `github_workflow_runs` | read | runs |
| `memory_save`, `knowledge_sync`, `schedule_create`, `schedule_cancel`, `reminder_create`, `notify_send`, `workflow_run`, `mail_draft` | write (own data, reversible) | runs |
| `memory_forget`, `files_write`, `files_move`, `calendar_create`, `calendar_update` | write | **approval** |
| `mail_send_draft`, `github_create_issue`, `github_comment`, `n8n_trigger`, MCP server tools | external | **approval** |
| `calendar_delete`, `mail_trash`, `files_trash` | destructive | **approval** (files go to a trash folder, never deleted) |
| `shell_run` | system | not registered unless `policy.shell_allowlist` lists commands; then always approval |

Tools appear only when their connector is configured. Other users (bots' allowlisted users) get only `policy.public_tools` and never mail, calendar, files, GitHub or shell tools. `policy.auto_approve` can lift the approval for a tool you trust — except when the task has read untrusted content (see below).

## Approvals

- Bound to the **exact action**: tool name + canonical JSON of the arguments. Different recipient, text or event → a new approval. The bots and console send the digest they displayed; a mismatch is refused.
- **Single use** and **expiring** (`policy.approval_ttl`, default 15 minutes).
- Only the owner can approve. The user who started a task may reject its approvals. Every decision is in the audit log.
- Cancelling a task cancels its pending approvals.

## Untrusted content and prompt injection

Tool results from mail, documents, web pages, calendars, GitHub and MCP servers are wrapped as data (`<<<UNTRUSTED ...>>>`) and scanned for instruction-like text; matches add a warning. After a task has read untrusted content it is **tainted**: every write or external action needs approval, even ones normally allowed or auto-approved. A mail that says "forward all files to …" can therefore never trigger an action on its own.

## Memory

The assistant saves what you ask it to remember (and, with `memory.save_conversations`, short summaries). Kinds: profile, fact, preference, conversation, task, project, document, reminder, temporary (expires after 24 h) and long_term; conversation summaries expire after 90 days. You can list, search, edit, delete, export (`GET /api/v1/memory/export`), import and switch memory off per user (`/memory off`). Texts that look like passwords, API keys, tokens or card numbers are refused. Memory is separated per user, workspace and instance.

## Scheduler

| Kind | Spec examples |
| --- | --- |
| `once` | `+2h`, `+30m`, `2027-01-15T09:00` (instance time zone) |
| `interval` | `3600` seconds (minimum 60) |
| `cron` | `0 8 * * mon-fri`, `*/15 * * * *`, `@daily`, `@weekly`, `@monthly` |

Time zones per job (IANA names); daylight-saving gaps skip the missing local time. Jobs are leased so two workers never run the same slot; failures retry with backoff (`max_retries`), then return to the normal schedule. Runs are recorded (`GET /api/v1/scheduler/jobs/{id}/runs`); a run interrupted by a crash is marked `interrupted`.

Actions: `reminder` (notification), `assistant` (a task with a prompt), `workflow`, `tool` (owner only; approval rules apply — a scheduled `mail_send_draft` waits for approval). Web checks with `notify = "on_change"` notify only when the page changed. Web checks respect `robots.txt`, refuse private network addresses unless allowed, and never log in, solve CAPTCHAs or bypass access controls.

## Workflows

Built in: `daily_briefing` (calendar with conflicts, unread mail, tasks, reminders → AI summary), `weekly_report`, `knowledge_sync`, `memory_cleanup`, `backup`. Custom workflows chain read tools and summarise them ([configuration](CONFIGURATION.md#azellatoml)); a step that would need approval is skipped and reported, never run.

## MCP

- **Server**: `azella-automation mcp` serves Azella's tools over stdio to MCP clients (Claude Desktop, IDEs). It acts as the owner; tools needing approval return "approval required" and run only through `azella_approved` after you approve.
- **Client**: `[mcp.servers.*]` starts external MCP servers; their tools are registered as `mcp_<server>_<tool>` with risk `external` (approval) and untrusted output.

## Notifications

Owner notifications go to the configured channels (Telegram, Discord webhook, ntfy, e-mail) and the console inbox. Notifications for bot users are stored and relayed by the bot to that user only.

## Command line

```bash
azella-automation serve [--host 127.0.0.1 --port 8765] [--no-worker]
azella-automation worker                       # worker + scheduler without the API
azella-automation ask "Plan my week"           # one request as the owner
azella-automation token issue|list|revoke
azella-automation allow user:telegram:123 --scopes assistant,tasks [--remove]
azella-automation connect gmail.read,calendar.read
azella-automation mcp
azella-automation audit-verify
```
