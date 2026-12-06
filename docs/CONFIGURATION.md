# Configuration

Two files in `~/.azella` (or `$AZELLA_HOME`):

- **`.env`** — secrets and per-machine values (tokens, API keys, passwords). Mode 0600. Never commit it.
- **`config/azella.toml`** — structure: modules, routes, limits, policies, workspaces. No secrets; refer to environment variables by name (`api_key_env = "GEMINI_API_KEY"`).

`azella config validate` checks both; `azella config show` prints the effective TOML. A commented example is in [configs/azella.example.toml](../configs/azella.example.toml). The 1.x bot variables are documented in [.env.example](../.env.example).

## azella.toml

```toml
[instance]
id = "home"                      # shown in the console; AZELLA_INSTANCE_ID overrides
timezone = "Europe/Riga"         # scheduler default; AZELLA_TIMEZONE overrides

[modules]
enabled = ["cli", "core", "automation", "ai_gateway", "memory", "scheduler", "security", "notifications", "knowledge", "integrations"]

[storage]
# database_url = "postgresql://azella@127.0.0.1/azella"   # default: SQLite in data/automation.sqlite3
# data_dir = "/srv/azella-data"

[automation]
max_parallel_tasks = 2           # 1 on small machines

[ai.providers.gemini]            # optional; without [ai.providers] keys are discovered from the environment
kind = "gemini"
api_key_env = "GEMINI_API_KEY"
models = ["gemini-2.5-flash"]
max_data_class = "personal"      # public < personal < sensitive < secret
concurrency = 2
timeout = 60

[ai.providers.home]
kind = "ollama"
base_url = "http://127.0.0.1:11434"
models = ["qwen3:4b"]
local = true                     # runs on hardware you control
max_data_class = "secret"

[ai.routes]
default = ["gemini:gemini-2.5-flash", "home:qwen3:4b"]   # tried in order (fallback)
embed = ["home:nomic-embed-text"]

[ai.limits]
daily_cost = 1.0                 # USD; requests stop when reached
monthly_cost = 10.0
daily_tokens = 2000000
max_concurrency = 2              # all providers together
retries = 2
failure_cooldown = 30            # seconds a failing provider is skipped

[ai.pricing."gemini:gemini-2.5-flash"]
input_per_mtok = 0.30            # your contract price per million tokens; used for cost limits
output_per_mtok = 2.50

[memory]
save_conversations = true
embeddings = "local"             # "local": only local models on the embed route; "any": cloud allowed; "off": full-text only

[knowledge]
ocr = false
roots = ["~/Documents/azella"]   # folders the knowledge base may read

[policy]
filesystem_roots = ["~/Documents/azella"]   # files_* tools; nothing outside these folders
filesystem_read_only = []
auto_approve = []                # tools you trust to run without approval (never when the task read untrusted content)
always_approve = []              # force approval even for read tools
disabled_tools = []
public_tools = ["time_now", "knowledge_search", "knowledge_ask", "memory_search", "memory_save", "reminder_create", "tasks_list"]
shell_allowlist = []             # empty = no shell tool at all
approval_ttl = 900               # seconds an approval stays valid
max_steps = 8                    # tool calls per task

[integrations]
mail = "auto"                    # gmail | outlook | imap | auto
calendar = "auto"                # google | outlook | caldav | auto
web_allow_private = false        # web_check may not reach private/LAN addresses

[mcp.servers.files]              # external MCP servers become tools (approval required)
command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/home/me/shared"]
env_from = { }                   # NAME = "ENV_VAR_WITH_VALUE"

[workflows.morning]              # custom workflow: tools in sequence, summarised by the AI
steps = [{ tool = "calendar_list" }, { tool = "mail_search", args = { query = "is:unread" } }]
instruction = "Summarise my day in five bullet points."   # also: summarize = true, notify = true, title = "Morning"

[nodes.worker]                   # other machines shown in the console (distributed setup)
url = "http://100.64.0.12:8765"
role = "worker"

[backup]
keep = 7
# dir = "/mnt/backup/azella"
```

Data classes decide where data may go. A request carries the class of the most sensitive data in it (knowledge workspaces `legal` and `finance` are `sensitive`); a provider with a lower `max_data_class` is skipped. Workspaces with `cloud_ai = false` use only `local = true` providers.

## Environment variables

### AI providers (discovered when `[ai.providers]` is absent)

| Provider | Key | Model | Base URL |
| --- | --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | `OPENAI_MODEL` | `OPENAI_BASE_URL` (any OpenAI-compatible server) |
| Anthropic | `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL` | — |
| Gemini | `GEMINI_API_KEY` | `GEMINI_MODEL` | — |
| OpenRouter | `OPENROUTER_API_KEY` | `OPENROUTER_MODEL` | — |
| DeepSeek | `DEEPSEEK_API_KEY` | `DEEPSEEK_MODEL` | — |
| Groq | `GROQ_API_KEY` | `GROQ_MODEL` | — |
| Mistral | `MISTRAL_API_KEY` | `MISTRAL_MODEL` | — |
| Azure OpenAI | `AZURE_OPENAI_API_KEY` | `AZURE_OPENAI_DEPLOYMENT` | `AZURE_OPENAI_ENDPOINT` |
| Ollama | — | `OLLAMA_MODEL` | `OLLAMA_BASE_URL` |
| LM Studio | — | `LMSTUDIO_MODEL` | `LMSTUDIO_BASE_URL` |
| llama.cpp server | — | `LLAMACPP_MODEL` | `LLAMACPP_BASE_URL` |

Only official APIs are used. Azella does not automate web chat interfaces and does not try to get around provider rate limits: HTTP 429 responses are honoured (`Retry-After`) and the provider is paused.

### Automation service

| Variable | Default | Meaning |
| --- | --- | --- |
| `AZELLA_HOME` | `~/.azella` | installation folder |
| `AZELLA_CONFIG` | `$AZELLA_HOME/config/azella.toml` | config file |
| `AZELLA_DATA_DIR` / `AZELLA_DATABASE_URL` | `data/`, SQLite | storage |
| `AZELLA_AUTOMATION_HOST` / `_PORT` | `127.0.0.1` / `8765` | API and console |
| `AZELLA_OWNER_PRINCIPALS` | — | your bot identities, e.g. `user:telegram:123,user:discord:456` |
| `AZELLA_MASTER_KEY` | `config/master.key` (created 0600) | base64 32-byte key for OAuth tokens and secrets at rest |
| `AZELLA_TIMEZONE`, `AZELLA_INSTANCE_ID`, `AZELLA_MAX_PARALLEL_TASKS` | — | override the TOML |
| `AZELLA_KNOWLEDGE_ROOTS` | — | extra knowledge folders (`:`-separated) |
| `AZELLA_API_RATE_PER_MINUTE` | `120` | API requests per principal |
| `AZELLA_LOG_LEVEL` | `INFO` | logs are redacted for known secret patterns |
| `AZELLA_BACKUP_PASSPHRASE` | — | enables encrypted backups that include `.env` and the key |

### Bot bridge (Telegram/Discord → Automation)

| Variable | Meaning |
| --- | --- |
| `AZELLA_AUTOMATION_URL` | e.g. `http://127.0.0.1:8765`, `http://automation:8765` in Compose, or a VPN address |
| `AZELLA_AUTOMATION_TOKEN` | a service token with the `delegate` scope (see below) |
| `AZELLA_AUTOMATION_TIMEOUT` | seconds, default 30 |

Create the token on the Automation machine:

```bash
# private bot that only you use: owner rights through the bot
azella-automation token issue --principal service:telegram-private --workspace personal \
  --scopes assistant,tasks,approvals,memory,knowledge,scheduler,models,integrations,delegate --label telegram
# public bot: each user is isolated in the public workspace and must be allowlisted
azella-automation token issue --principal service:telegram-public --workspace public \
  --scopes assistant,tasks,memory,knowledge,scheduler,delegate --label public-bot
azella-automation allow user:telegram:123456 --scopes assistant,tasks,memory
```

Delegated rights are the intersection of the token's scopes and the user's allowlist entry. Your own Telegram/Discord IDs in `AZELLA_OWNER_PRINCIPALS` get owner rights only through a token whose workspace is not `public`.

### Connectors

| Connector | Variables |
| --- | --- |
| Google (Gmail, Calendar) | `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, then `azella-automation connect gmail.read,gmail.drafts,calendar.read` |
| Microsoft 365 | `MS_GRAPH_CLIENT_ID`, optional `MS_GRAPH_CLIENT_SECRET`, `MS_GRAPH_TENANT` (default `common`), then `azella-automation connect outlook.read,outlook.calendar.read` |
| IMAP/SMTP | `AZELLA_IMAP_HOST`, `AZELLA_IMAP_PORT`, `AZELLA_IMAP_USER`, `AZELLA_IMAP_PASSWORD`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM` |
| CalDAV | `AZELLA_CALDAV_URL`, `AZELLA_CALDAV_USER`, `AZELLA_CALDAV_PASSWORD` |
| GitHub | `GITHUB_TOKEN` (fine-grained, read-only unless you want issue creation) |
| n8n | `AZELLA_N8N_WEBHOOK_<NAME>=https://...`, optional `AZELLA_N8N_TOKEN` |
| OCR endpoint | `AZELLA_OCR_ENDPOINT`, `AZELLA_OCR_TOKEN` ([contract](KNOWLEDGE.md#ocr-endpoint)) |

Details and scopes: [INTEGRATIONS.md](INTEGRATIONS.md).

### Notifications (owner)

`AZELLA_NOTIFY_TELEGRAM_TOKEN` + `AZELLA_NOTIFY_TELEGRAM_CHAT_ID` (falls back to `BOT_TOKEN` + `OWNER_NOTIFICATION_CHAT_ID`/`OWNER_ID`), `AZELLA_NOTIFY_DISCORD_WEBHOOK`, `AZELLA_NOTIFY_NTFY_URL` (+ `_TOKEN`), `AZELLA_NOTIFY_EMAIL_TO` with the SMTP variables. Notifications for other users are never sent to these channels; the bots relay them to the user.

### Voice (experimental)

`AZELLA_STT` = `auto` (whisper.cpp when a model is set) | `whisper_cpp` | `<provider>:<model>` such as `openai:whisper-1` | `none`; `AZELLA_TTS` = `none` | `piper` (voice = model path) | `espeak` | `<provider>:<model>`; `AZELLA_WHISPER_BINARY`, `AZELLA_WHISPER_MODEL`, `AZELLA_WHISPER_THREADS`, `AZELLA_VOICE_LANGUAGE`, `AZELLA_TTS_VOICE`, `AZELLA_VOICE_MAX_BYTES` (10 MB), `AZELLA_VOICE_MAX_SECONDS` (300), `AZELLA_VOICE_CONCURRENCY` (1). Audio conversion needs `ffmpeg`.
