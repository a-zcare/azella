# azella-automation

The personal assistant service: HTTP API and web console, task worker, approvals, scheduler, workflows, MCP server/client and the bridge endpoints used by the Telegram and Discord bots.

```bash
azella-automation serve            # API + console on 127.0.0.1:8765, worker and scheduler
azella-automation token issue --owner
azella-automation ask "What is on my calendar tomorrow?"
azella-automation mcp              # MCP stdio server
```

See [docs/AUTOMATION.md](../docs/AUTOMATION.md) and [docs/API.md](../docs/API.md).
