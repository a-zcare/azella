# Azella in the AZ ecosystem

Azella stays a separate product. Other AZ projects connect through documented interfaces (HTTP, MCP, environment variables); no code is copied between repositories and there are no circular dependencies.

| Project | Relationship | Integration point | Status |
| --- | --- | --- | --- |
| [az-agent-kit](https://github.com/a-zcare/az-agent-kit) | engineering skills for coding agents | Coding agents with the kit can use Azella's tools through `azella-automation mcp` (MCP stdio). Nothing in Azella depends on the kit. | available (MCP server implemented) |
| az-local-ai (AZ AI Center) | Windows launcher for coding agents and local Ollama | The Ollama it starts can be an Azella `worker`: add it as an `ollama` provider with `local = true` over Tailscale ([DISTRIBUTED.md](DISTRIBUTED.md)). | available via the standard Ollama API |
| az-platform — Document AI | self-hosted OCR/extraction with review | Azella's OCR endpoint contract ([KNOWLEDGE.md](KNOWLEDGE.md#ocr-endpoint)); a wrapper is needed today because Document AI works through authenticated, company-scoped uploads. | direct adapter planned |
| Personal-Hub | personal command center (career, tasks, documents, finance) | Overlapping goals; possible exchange through its API in the future. No shared code or database. | planned |
| az-workspace | decisions and project registry for the account reorganisation | records Azella's status, decisions and this report | documentation |
| Tg-Azella (private) | previous home of the Telegram bot and Core | kept with its data, bundles and rollback until a separate verified migration of the running bot | unchanged |

Dependencies point one way: other projects may call Azella's API or MCP server; Azella calls only standard protocols (OpenAI-compatible/Ollama APIs, the OCR contract) and never imports their code.
