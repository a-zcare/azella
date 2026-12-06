# azella-modules

Libraries used by Azella Automation:

- `ai_gateway` — routing, fallback, limits, cost accounting for OpenAI, Anthropic, Gemini, OpenRouter, DeepSeek, Groq, Mistral, Azure OpenAI, Ollama, LM Studio, llama.cpp and any OpenAI-compatible server.
- `memory` — long-term memory on SQLite (FTS5) or PostgreSQL, with export, opt-out and secret rejection.
- `knowledge` and `documents` — document extraction, workspaces, hybrid search and cited answers.
- `security` — tokens, scopes, encryption, audit log, path and rate limits, prompt-injection markers.
- `voice`, `notifications`, `common`.

See [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).
