"""Model Context Protocol (stdio, JSON-RPC 2.0, newline-delimited).

* ``serve_stdio`` exposes Azella tools to an MCP client (for example a desktop
  AI app). Calls pass through the same policy: tools that need approval return
  an error with the approval id instead of running.
* ``McpClient`` connects to external MCP servers configured in azella.toml and
  registers their tools as ``mcp_<server>_<tool>``. External tools are treated
  as ``external`` risk, so each call needs approval unless the owner lists it
  in ``policy.auto_approve``.

    [mcp.servers.notes]
    command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/home/me/notes"]
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys

from azella_modules.security.auth import Principal

from azella_automation.tools.registry import Tool, ToolContext, ToolInputError

log = logging.getLogger('azella.mcp')
PROTOCOL = '2025-06-18'


async def handle_request(runtime, principal: Principal, msg: dict) -> dict | None:
    method, mid = msg.get('method'), msg.get('id')
    if mid is None:
        return None  # notification

    def ok(result):
        return {'jsonrpc': '2.0', 'id': mid, 'result': result}

    def err(code, message):
        return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}

    if method == 'initialize':
        return ok({'protocolVersion': PROTOCOL, 'capabilities': {'tools': {}},
                   'serverInfo': {'name': 'azella', 'version': '2.0.0a1'}})
    if method == 'ping':
        return ok({})
    if method == 'tools/list':
        tools = [{'name': t.name, 'description': t.description, 'inputSchema': t.parameters}
                 for t in runtime.tools.all() if runtime.policy.available(t, principal) and not t.name.startswith('mcp_')]
        return ok({'tools': tools})
    if method == 'tools/call':
        params = msg.get('params') or {}
        tool = runtime.tools.get(params.get('name', ''))
        if tool is None:
            return err(-32602, 'Unknown tool')
        args = params.get('arguments') or {}
        decision = runtime.policy.decide(tool, principal)
        if decision.action == 'deny':
            return ok({'isError': True, 'content': [{'type': 'text', 'text': f'Denied: {decision.reason}'}]})
        if decision.action == 'approve':
            approval = runtime.approvals.create(None, principal.id, tool.name, args, tool.risk, runtime.policy.approval_ttl)
            runtime.audit.record(principal.id, 'approval.requested', tool.name, 'pending', {'via': 'mcp', 'approval': approval['id']})
            return ok({'isError': True, 'content': [{'type': 'text', 'text':
                       f'Approval required ({approval["id"]}). Approve it in Azella, then call azella_approved with that id.'}]})
        return ok(await _run(runtime, principal, tool, args))
    return err(-32601, f'Method not found: {method}')


async def _run(runtime, principal, tool: Tool, args: dict) -> dict:
    try:
        result = await runtime.tools.call(tool.name, ToolContext(principal, runtime), args)
    except (ToolInputError, PermissionError, KeyError, ValueError) as exc:
        return {'isError': True, 'content': [{'type': 'text', 'text': str(exc)}]}
    runtime.audit.record(principal.id, 'tool.call', tool.name, 'ok', {'via': 'mcp'})
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    return {'content': [{'type': 'text', 'text': text[:50000]}]}


def register_approved_tool(runtime) -> None:
    """Lets MCP clients execute an action after the owner approved it."""
    if 'azella_approved' in runtime.tools:
        return

    async def approved(ctx, a):
        approval = runtime.approvals.get(a['approval_id'])
        if not approval or approval['principal'] != ctx.principal.id:
            raise PermissionError('Unknown approval')
        tool = runtime.tools.get(approval['tool'])
        runtime.approvals.consume(a['approval_id'], approval['tool'], approval['arguments'])
        return await runtime.tools.call(tool.name, ctx, approval['arguments'])

    from azella_automation.tools.registry import obj, s
    runtime.tools.register(Tool('azella_approved', 'Run an action the owner has approved.', obj(['approval_id'], approval_id=s('Approval id')),
                                approved, risk='read'))


async def serve_stdio(runtime, principal: Principal) -> None:
    register_approved_tool(runtime)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out = sys.stdout
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            out.write(json.dumps({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}) + '\n')
            out.flush()
            continue
        response = await handle_request(runtime, principal, msg)
        if response is not None:
            out.write(json.dumps(response, ensure_ascii=False) + '\n')
            out.flush()


class McpClient:
    def __init__(self, name: str, command: list[str], env: dict | None = None):
        self.name, self.command, self.env = name, command, env or {}
        self.proc: asyncio.subprocess.Process | None = None
        self._id = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(*self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                         stderr=asyncio.subprocess.DEVNULL, env={**os.environ, **self.env})
        await self.request('initialize', {'protocolVersion': PROTOCOL, 'capabilities': {},
                                          'clientInfo': {'name': 'azella', 'version': '2.0.0a1'}})
        self.proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}).encode() + b'\n')
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict, timeout: float = 60) -> dict:
        async with self._lock:
            self._id += 1
            mid = self._id
            self.proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'method': method, 'params': params}).encode() + b'\n')
            await self.proc.stdin.drain()
            while True:
                line = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
                if not line:
                    raise ConnectionError(f'MCP server {self.name} closed')
                msg = json.loads(line)
                if msg.get('id') == mid:
                    if 'error' in msg:
                        raise RuntimeError(msg['error'].get('message', 'MCP error'))
                    return msg.get('result', {})

    async def tools(self) -> list[dict]:
        return (await self.request('tools/list', {})).get('tools', [])

    async def call(self, tool: str, arguments: dict) -> str:
        result = await self.request('tools/call', {'name': tool, 'arguments': arguments})
        parts = [c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text']
        if result.get('isError'):
            raise RuntimeError('\n'.join(parts) or 'MCP tool failed')
        return '\n'.join(parts)

    async def close(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()


async def register_mcp_servers(runtime) -> list[McpClient]:
    clients = []
    for name, spec in (runtime.settings.mcp.get('servers') or {}).items():
        client = McpClient(name, list(spec['command']), {k: os.getenv(v, '') for k, v in spec.get('env_from', {}).items()})
        try:
            await client.start()
            tools = await client.tools()
        except Exception as exc:
            log.warning('MCP server %s unavailable: %s', name, exc)
            await client.close()
            continue
        safe = ''.join(c if c.isalnum() else '_' for c in name)
        for t in tools:
            tool_name = f'mcp_{safe}_' + ''.join(c if c.isalnum() else '_' for c in t['name'])
            if tool_name in runtime.tools:
                continue

            async def handler(ctx, args, _client=client, _tool=t['name']):
                return await _client.call(_tool, args)
            schema = t.get('inputSchema') or {'type': 'object', 'properties': {}}
            schema = {**schema, 'additionalProperties': schema.get('additionalProperties', True)}
            runtime.tools.register(Tool(tool_name, f'[{name}] {t.get("description", "")}'[:1000], schema, handler,
                                        risk='external', scope='integrations', untrusted_output=True, module=f'mcp:{name}'))
        clients.append(client)
    return clients
