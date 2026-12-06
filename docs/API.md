# HTTP API (v1)

Base URL `http://127.0.0.1:8765` (loopback by default). JSON in and out. Errors: `{"error": "..."}` with 400 (invalid input), 401 (missing/unknown/expired token), 403 (missing permission, owner-only, approval mismatch), 404, 429 (rate limit), 503 (no AI provider available).

## Authentication

```
Authorization: Bearer azt_...
X-Azella-On-Behalf-Of: user:telegram:123      # bot service accounts with the "delegate" scope only
```

Tokens are shown once and stored only as SHA-256 digests. Scopes: `assistant`, `tasks`, `approvals`, `memory`, `knowledge`, `scheduler`, `models`, `integrations`, `notifications`, `audit`, `delegate`, `admin`. Owner tokens (`--owner`) can do everything; admin tokens cannot be created over HTTP. "Owner" below means an owner token or a delegated owner identity on a non-public bot token.

Each principal is limited to `AZELLA_API_RATE_PER_MINUTE` requests per minute (default 120). Responses carry `Cache-Control: no-store`, a strict Content-Security-Policy and `X-Content-Type-Options: nosniff`.

## Endpoints

| Method and path | Scope | Notes |
| --- | --- | --- |
| `GET /healthz` | none | liveness, no data |
| `GET /api/v1/status` | any | your principal; owners also get modules, task counts, AI status, memory/knowledge stats, CPU/RAM/disk |
| `POST /api/v1/assistant` | assistant | `{"message", "conversation_id"?, "channel"?, "wait"?: seconds ≤ 120}` → task view (202 without wait) |
| `GET /api/v1/tasks` | tasks | your tasks; owner `?all=1`; `?status=`, `?limit=` |
| `GET /api/v1/tasks/{id}` | tasks | task view with `events` and pending `approvals` (id, summary, digest, expires_at) |
| `POST /api/v1/tasks/{id}/cancel` | tasks | cancels and withdraws pending approvals |
| `GET /api/v1/approvals` | approvals | `?status=pending\|approved\|rejected\|used\|expired` |
| `POST /api/v1/approvals/{id}` | approvals | `{"decision": "approve"\|"reject", "digest": "<shown digest>"}`; approve = owner only |
| `GET /api/v1/memory` | memory | `{"enabled", "items"}`; `?q=` searches; `?kind=` |
| `POST /api/v1/memory` | memory | `{"content", "kind"?, "tags"?}`; secrets → 400 |
| `PATCH /api/v1/memory/{id}` · `DELETE /api/v1/memory/{id}` | memory | edit / delete |
| `GET /api/v1/memory/export` | memory | JSON export |
| `PUT /api/v1/memory/settings` | memory | `{"enabled": bool, "forget_all"?: bool}` |
| `GET /api/v1/knowledge/workspaces` | knowledge | owners see all; others their workspace |
| `PUT /api/v1/knowledge/workspaces/{name}` | owner | `title`, `data_class`, `cloud_ai`, `providers` |
| `GET/POST /api/v1/knowledge/sources`, `DELETE .../{id}` | owner | `{"workspace", "path", "include"?, "recursive"?}`; paths must be inside allowed roots |
| `POST /api/v1/knowledge/sync` | owner | `{"workspace"?, "reindex"?}` |
| `GET /api/v1/knowledge/documents`, `DELETE .../{id}` | knowledge / owner | |
| `POST /api/v1/knowledge/upload?workspace=` | owner | multipart field `file`, ≤ 50 MB |
| `GET /api/v1/knowledge/search?q=&workspace=` | knowledge | hybrid full-text + vector search |
| `POST /api/v1/knowledge/ask` | knowledge | `{"question", "workspace"?}` → `{"answer", "citations": [{n, title, ref, page, label}], "model"}` |
| `GET/POST /api/v1/scheduler/jobs` | scheduler | `{"name", "kind": once\|interval\|cron, "spec", "action", "timezone"?, "max_retries"?}`; tool/workflow actions owner only |
| `DELETE /api/v1/scheduler/jobs/{id}` | scheduler | |
| `POST /api/v1/scheduler/jobs/{id}/run\|enable\|disable` | scheduler | |
| `GET /api/v1/scheduler/jobs/{id}/runs` | scheduler | run history |
| `GET /api/v1/models` | models | providers, routes, usage today/month, limits, budget state; `?health=1` probes providers |
| `GET /api/v1/tools` | any | tools with the decision (allow/approve/deny) for you |
| `GET /api/v1/integrations` | owner | connector status |
| `GET /api/v1/mail?q=` · `GET /api/v1/calendar?days=` | owner | read-only views |
| `GET /api/v1/workflows` · `POST /api/v1/workflows/{name}/run` | owner | |
| `GET /api/v1/notifications` · `POST .../{id}/read` | any | your inbox |
| `GET /api/v1/relay/{telegram\|discord}` · `POST .../{id}` | delegate | stored notifications for that platform's users; mark relayed |
| `POST /api/v1/voice/transcribe` | assistant | raw audio body, `Content-Type` = audio type → `{"text", ...}` |
| `POST /api/v1/voice/speak` | assistant | `{"text", "voice"?}` → audio |
| `GET /api/v1/audit` · `GET /api/v1/audit/verify` | owner | hash-chained audit log and its verification |
| `GET/POST /api/v1/security/tokens`, `DELETE .../{id}` | owner | issue (non-admin) / list / revoke |
| `GET/POST /api/v1/security/allowlist`, `DELETE .../{principal}` | owner | bot users |
| `GET/POST /api/v1/backups` | owner | list / create |
| `GET /api/v1/devices` | owner | `[nodes.*]` from the config with online state |
| `GET /api/v1/modules` | owner | module and package versions |
| `GET /api/v1/scopes` | any | scope names |
| `GET /` | none | web console (static; it calls the API with your token) |

## Example

```bash
TOKEN=azt_...   # from ~/.azella/config/owner-token.txt
curl -s -H "Authorization: Bearer $TOKEN" -d '{"message":"What is on my calendar tomorrow?","wait":60}' \
  http://127.0.0.1:8765/api/v1/assistant
```

A Python client used by the bots is in [core/azella_core/automation_client.py](../core/azella_core/automation_client.py).
