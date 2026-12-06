"""Azella Automation HTTP API and the Studio Automation console.

Authentication: ``Authorization: Bearer azt_...``. Bot service accounts with
the ``delegate`` scope add ``X-Azella-On-Behalf-Of: user:telegram:<id>``; the
effective principal is then limited to that user's allowlist entry. Bind to
127.0.0.1 or a private network address (Tailscale/VPN); put TLS in front for
anything else.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

from aiohttp import web

from azella_modules.ai_gateway.types import AllProvidersFailed
from azella_modules.memory import MemoryDisabled, Scope, SecretRejected
from azella_modules.security.auth import ALL_SCOPES, AuthError, Principal
from azella_modules.security.sandbox import RateLimiter

from azella_automation.approvals.store import ApprovalError
from azella_automation.scheduler.engine import CronError

CONSOLE = Path(__file__).parent / 'console'
RUNTIME = web.AppKey('runtime', object)
LIMITER = web.AppKey('limiter', RateLimiter)
STARTED = time.time()


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, ensure_ascii=False, default=str))


def _error(status: int, message: str):
    return _json({'error': message}, status)


@web.middleware
async def security_headers(request, handler):
    response = await handler(request)
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'no-referrer')
    response.headers.setdefault('Content-Security-Policy',
                                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
    response.headers.setdefault('Cache-Control', 'no-store')
    return response


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except AuthError as exc:
        return _error(401, str(exc))
    except (PermissionError, ApprovalError) as exc:
        return _error(403, str(exc))
    except KeyError as exc:
        return _error(404, f'Not found: {exc}')
    except (ValueError, CronError, SecretRejected, json.JSONDecodeError) as exc:
        return _error(400, str(exc))
    except AllProvidersFailed as exc:
        return _error(503, str(exc))


def principal(request, scope: str | None = None) -> Principal:
    rt = request.app[RUNTIME]
    auth = request.headers.get('Authorization', '')
    token = auth[7:] if auth.startswith('Bearer ') else None
    p = rt.principal_for(token, request.headers.get('X-Azella-On-Behalf-Of') or None)
    if not request.app[LIMITER].allow(p.id):
        raise web.HTTPTooManyRequests(text='Rate limit exceeded')
    if scope and not p.can(scope):
        raise PermissionError(f'Missing permission "{scope}"')
    return p


def owner(request) -> Principal:
    p = principal(request)
    if not p.is_owner:
        raise PermissionError('Owner only')
    return p


async def body(request) -> dict:
    if not request.can_read_body:
        return {}
    data = await request.json()
    if not isinstance(data, dict):
        raise ValueError('JSON object expected')
    return data


def scope_of(rt, p: Principal) -> Scope:
    return Scope(p.id, p.workspace, rt.settings.instance_id)


def system_metrics(path: Path) -> dict:
    out: dict = {'uptime_seconds': int(time.time() - STARTED)}
    try:
        out['load'] = os.getloadavg()
        out['cpus'] = os.cpu_count()
    except OSError:
        pass
    try:
        info = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, v = line.split(':', 1)
            info[k] = int(v.split()[0]) * 1024
        out['memory'] = {'total': info['MemTotal'], 'available': info['MemAvailable']}
    except (OSError, KeyError, ValueError):
        pass
    du = shutil.disk_usage(path)
    out['disk'] = {'total': du.total, 'free': du.free}
    try:
        out['process_rss'] = int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, IndexError):
        pass
    return out


routes = web.RouteTableDef()


@routes.get('/healthz')
async def healthz(request):
    return _json({'status': 'ok'})


@routes.get('/api/v1/status')
async def status(request):
    p = principal(request)
    rt = request.app[RUNTIME]
    data = {'principal': {'id': p.id, 'owner': p.is_owner, 'workspace': p.workspace, 'scopes': sorted(p.scopes)},
            'version': '2.0.0a1', 'instance': rt.settings.instance_id}
    if p.is_owner:
        data.update({'modules': rt.modules_status(), 'tasks': rt.tasks.counts(), 'approvals_pending': len(rt.approvals.list('pending')),
                     'jobs': len(rt.jobs.list()), 'system': system_metrics(rt.settings.data_dir),
                     'ai': await rt.gateway.status(), 'memory': rt.memory.stats() if rt.memory else None,
                     'knowledge': rt.knowledge.stats() if rt.knowledge else None})
    return _json(data)


# -- assistant & tasks ------------------------------------------------------------
@routes.post('/api/v1/assistant')
async def assistant(request):
    p = principal(request, 'assistant')
    rt = request.app[RUNTIME]
    data = await body(request)
    task = rt.submit(p, str(data.get('message', '')), data.get('channel', 'api'), data.get('conversation_id'))
    wait = min(float(data.get('wait', 0) or 0), 120)
    deadline = time.monotonic() + wait
    while wait and time.monotonic() < deadline:
        current = rt.tasks.get(task['id'])
        if current['status'] in ('succeeded', 'failed', 'cancelled', 'waiting_approval'):
            break
        await asyncio.sleep(0.25)
    return _json(_task_view(rt, rt.tasks.get(task['id'])), 202 if wait == 0 else 200)


def _task_view(rt, task: dict) -> dict:
    view = {k: task[k] for k in ('id', 'title', 'status', 'result', 'error', 'channel', 'created_at', 'updated_at', 'finished_at')}
    if task['status'] == 'waiting_approval':
        view['approvals'] = [{'id': a['id'], 'tool': a['tool'], 'summary': a['summary'], 'digest': a['digest'],
                              'expires_at': a['expires_at']} for a in rt.approvals.list('pending') if a['task_id'] == task['id']]
    return view


@routes.get('/api/v1/tasks')
async def tasks_list(request):
    p = principal(request, 'tasks')
    rt = request.app[RUNTIME]
    who = None if (p.is_owner and request.query.get('all') == '1') else p.id
    return _json(rt.tasks.list(who, request.query.get('status') or None, int(request.query.get('limit', 50))))


@routes.get('/api/v1/tasks/{id}')
async def task_get(request):
    p = principal(request, 'tasks')
    rt = request.app[RUNTIME]
    task = rt.tasks.get(request.match_info['id'])
    if not task or (task['principal'] != p.id and not p.is_owner):
        raise KeyError(request.match_info['id'])
    return _json({**_task_view(rt, task), 'events': rt.tasks.events(task['id'])})


@routes.post('/api/v1/tasks/{id}/cancel')
async def task_cancel(request):
    p = principal(request, 'tasks')
    rt = request.app[RUNTIME]
    task = rt.tasks.request_cancel(request.match_info['id'], p)
    rt.audit.record(p.id, 'task.cancel', task['id'])
    return _json(_task_view(rt, task))


# -- approvals ----------------------------------------------------------------------
@routes.get('/api/v1/approvals')
async def approvals_list(request):
    p = principal(request, 'approvals')
    rt = request.app[RUNTIME]
    status = request.query.get('status', 'pending') or None
    return _json(rt.approvals.list(status, None if p.is_owner else p.id))


@routes.post('/api/v1/approvals/{id}')
async def approvals_decide(request):
    p = principal(request, 'approvals')
    data = await body(request)
    decision = data.get('decision')
    if decision not in ('approve', 'reject'):
        raise ValueError('decision must be approve or reject')
    return _json(request.app[RUNTIME].decide_approval(request.match_info['id'], p, decision == 'approve', data.get('digest')))


# -- memory ---------------------------------------------------------------------------
def _memory(request):
    rt = request.app[RUNTIME]
    if rt.memory is None:
        raise web.HTTPNotFound(text='Memory module is not installed')
    return rt, rt.memory


@routes.get('/api/v1/memory')
async def memory_list(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    q = request.query.get('q')
    if q:
        return _json(await mem.search(scope_of(rt, p), q, int(request.query.get('limit', 10))))
    return _json({'enabled': mem.enabled(scope_of(rt, p)),
                  'items': mem.list(scope_of(rt, p), request.query.get('kind') or None, int(request.query.get('limit', 100)))})


@routes.post('/api/v1/memory')
async def memory_add(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    data = await body(request)
    try:
        item = await mem.remember(scope_of(rt, p), data.get('content', ''), data.get('kind', 'fact'), tags=data.get('tags'),
                                  source='api', confirmed=bool(data.get('confirmed', True)))
    except MemoryDisabled as exc:
        return _error(409, str(exc))
    return _json(item, 201)


@routes.patch('/api/v1/memory/{id}')
async def memory_edit(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    data = await body(request)
    return _json(await mem.update(scope_of(rt, p), request.match_info['id'], content=data.get('content'), tags=data.get('tags'),
                                  confirmed=data.get('confirmed'), kind=data.get('kind')))


@routes.delete('/api/v1/memory/{id}')
async def memory_delete(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    if not mem.delete(scope_of(rt, p), request.match_info['id']):
        raise KeyError(request.match_info['id'])
    rt.audit.record(p.id, 'memory.delete', request.match_info['id'])
    return _json({'deleted': True})


@routes.get('/api/v1/memory/export')
async def memory_export(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    rt.audit.record(p.id, 'memory.export', p.id)
    return _json(mem.export(scope_of(rt, p)))


@routes.put('/api/v1/memory/settings')
async def memory_settings(request):
    p = principal(request, 'memory')
    rt, mem = _memory(request)
    data = await body(request)
    mem.set_enabled(scope_of(rt, p), bool(data.get('enabled')))
    if data.get('forget_all'):
        mem.forget_all(scope_of(rt, p))
    rt.audit.record(p.id, 'memory.settings', p.id, details={'enabled': bool(data.get('enabled'))})
    return _json({'enabled': mem.enabled(scope_of(rt, p))})


# -- knowledge -------------------------------------------------------------------------
def _kb(request):
    rt = request.app[RUNTIME]
    if rt.knowledge is None:
        raise web.HTTPNotFound(text='Knowledge module is not installed')
    return rt, rt.knowledge


def _ws(p: Principal, requested: str | None) -> str:
    return (requested or p.workspace) if p.is_owner else p.workspace


@routes.get('/api/v1/knowledge/workspaces')
async def kb_workspaces(request):
    p = principal(request, 'knowledge')
    rt, kb = _kb(request)
    items = kb.workspaces()
    return _json(items if p.is_owner else [w for w in items if w['name'] == p.workspace])


@routes.put('/api/v1/knowledge/workspaces/{name}')
async def kb_workspace_set(request):
    p = owner(request)
    rt, kb = _kb(request)
    data = await body(request)
    kwargs = {k: data[k] for k in ('title', 'data_class', 'cloud_ai') if k in data}
    if 'providers' in data:
        kwargs['providers'] = data['providers']
    ws = kb.set_workspace(request.match_info['name'], **kwargs)
    rt.audit.record(p.id, 'knowledge.workspace', ws.name, details=kwargs)
    return _json(ws.__dict__)


@routes.get('/api/v1/knowledge/sources')
async def kb_sources(request):
    owner(request)
    return _json(_kb(request)[1].sources(request.query.get('workspace')))


@routes.post('/api/v1/knowledge/sources')
async def kb_source_add(request):
    p = owner(request)
    rt, kb = _kb(request)
    data = await body(request)
    src = kb.add_source(data['workspace'], data['path'], data.get('include', '*'), bool(data.get('recursive', True)))
    rt.audit.record(p.id, 'knowledge.source.add', src['root'])
    return _json(src, 201)


@routes.delete('/api/v1/knowledge/sources/{id}')
async def kb_source_delete(request):
    p = owner(request)
    rt, kb = _kb(request)
    removed = kb.remove_source(request.match_info['id'])
    rt.audit.record(p.id, 'knowledge.source.remove', request.match_info['id'])
    return _json({'documents_removed': removed})


@routes.post('/api/v1/knowledge/sync')
async def kb_sync(request):
    owner(request)
    rt, kb = _kb(request)
    data = await body(request)
    if data.get('reindex') and data.get('workspace'):
        return _json(await kb.reindex(data['workspace']))
    return _json(await kb.sync(data.get('workspace')))


@routes.get('/api/v1/knowledge/documents')
async def kb_documents(request):
    p = principal(request, 'knowledge')
    rt, kb = _kb(request)
    return _json(kb.documents(_ws(p, request.query.get('workspace'))))


@routes.delete('/api/v1/knowledge/documents/{id}')
async def kb_document_delete(request):
    p = owner(request)
    rt, kb = _kb(request)
    if not kb.remove_document(request.match_info['id']):
        raise KeyError(request.match_info['id'])
    rt.audit.record(p.id, 'knowledge.document.remove', request.match_info['id'])
    return _json({'deleted': True})


@routes.post('/api/v1/knowledge/upload')
async def kb_upload(request):
    p = owner(request)
    rt, kb = _kb(request)
    reader = await request.multipart()
    workspace, name, data = request.query.get('workspace', 'personal'), None, b''
    async for part in reader:
        if part.name == 'file':
            name = part.filename or 'upload.bin'
            data = await part.read(decode=False)
            if len(data) > 50 * 1024 * 1024:
                raise ValueError('File too large')
    if not name:
        raise ValueError('Send the document as multipart field "file"')
    doc = await kb.index_bytes(workspace, f'upload:{name}', name, data)
    rt.audit.record(p.id, 'knowledge.upload', doc['id'], details={'workspace': workspace, 'name': name})
    return _json(doc, 201)


@routes.get('/api/v1/knowledge/search')
async def kb_search(request):
    p = principal(request, 'knowledge')
    rt, kb = _kb(request)
    return _json(await kb.search(_ws(p, request.query.get('workspace')), request.query.get('q', ''), int(request.query.get('limit', 6))))


@routes.post('/api/v1/knowledge/ask')
async def kb_ask(request):
    p = principal(request, 'knowledge')
    rt, kb = _kb(request)
    data = await body(request)
    return _json(await kb.ask(_ws(p, data.get('workspace')), str(data.get('question', '')), rt.gateway, p.id))


# -- scheduler ---------------------------------------------------------------------------
@routes.get('/api/v1/scheduler/jobs')
async def jobs_list(request):
    p = principal(request, 'scheduler')
    rt = request.app[RUNTIME]
    return _json(rt.jobs.list(None if p.is_owner and request.query.get('all') == '1' else p.id))


@routes.post('/api/v1/scheduler/jobs')
async def jobs_create(request):
    p = principal(request, 'scheduler')
    rt = request.app[RUNTIME]
    data = await body(request)
    action = data.get('action') or {}
    if action.get('type') in ('tool', 'workflow', 'builtin') and not p.is_owner:
        raise PermissionError('Only the owner can schedule tools and workflows')
    job = rt.jobs.create(p.id, p.workspace, data['name'], data['kind'], str(data['spec']), action,
                         data.get('timezone') or rt.settings.timezone, int(data.get('max_retries', 3)))
    rt.audit.record(p.id, 'scheduler.create', job['id'], details={'kind': job['kind'], 'spec': job['spec']})
    return _json(job, 201)


def _own_job(request, p):
    job = request.app[RUNTIME].jobs.get(request.match_info['id'])
    if not job or (job['principal'] != p.id and not p.is_owner):
        raise KeyError(request.match_info['id'])
    return job


@routes.delete('/api/v1/scheduler/jobs/{id}')
async def jobs_delete(request):
    p = principal(request, 'scheduler')
    job = _own_job(request, p)
    request.app[RUNTIME].jobs.delete(job['id'])
    request.app[RUNTIME].audit.record(p.id, 'scheduler.delete', job['id'])
    return _json({'deleted': True})


@routes.post('/api/v1/scheduler/jobs/{id}/{action}')
async def jobs_action(request):
    p = principal(request, 'scheduler')
    job = _own_job(request, p)
    rt = request.app[RUNTIME]
    action = request.match_info['action']
    if action == 'run':
        rt.jobs.run_now(job['id'])
    elif action in ('enable', 'disable'):
        rt.jobs.set_enabled(job['id'], action == 'enable')
    else:
        raise KeyError(action)
    return _json(rt.jobs.get(job['id']))


@routes.get('/api/v1/scheduler/jobs/{id}/runs')
async def jobs_runs(request):
    p = principal(request, 'scheduler')
    job = _own_job(request, p)
    return _json(request.app[RUNTIME].jobs.runs(job['id']))


# -- models, tools, integrations, workflows -------------------------------------------------
@routes.get('/api/v1/models')
async def models(request):
    principal(request, 'models')
    return _json(await request.app[RUNTIME].gateway.status(check_health=request.query.get('health') == '1'))


@routes.get('/api/v1/tools')
async def tools(request):
    p = principal(request)
    rt = request.app[RUNTIME]
    out = []
    for t in rt.tools.all():
        d = rt.policy.decide(t, p)
        out.append({**t.spec(), 'decision': d.action, 'reason': d.reason})
    return _json(out)


@routes.get('/api/v1/integrations')
async def integrations(request):
    owner(request)
    rt = request.app[RUNTIME]
    known = ['mail', 'calendar', 'github', 'filesystem', 'web', 'n8n']
    return _json([{'name': k, 'connected': k in rt.connectors, 'kind': getattr(rt.connectors.get(k), 'kind', None)} for k in known]
                 + [{'name': f'mcp:{c.name}', 'connected': True, 'kind': 'mcp'} for c in rt.mcp_clients])


async def _read_tool(request, name: str, args: dict):
    p = owner(request)
    rt = request.app[RUNTIME]
    if name not in rt.tools:
        raise web.HTTPNotFound(text=f'{name} is not available: connect the integration first')
    from azella_automation.tools.registry import ToolContext
    return await rt.tools.call(name, ToolContext(p, rt), args)


@routes.get('/api/v1/mail')
async def mail(request):
    return _json(await _read_tool(request, 'mail_search', {'query': request.query.get('q', 'in:inbox'), 'limit': 25}))


@routes.get('/api/v1/calendar')
async def calendar(request):
    return _json(await _read_tool(request, 'calendar_list', {'days': int(request.query.get('days', 7))}))


@routes.get('/api/v1/workflows')
async def workflows(request):
    owner(request)
    return _json(request.app[RUNTIME].workflows.names())


@routes.post('/api/v1/workflows/{name}/run')
async def workflow_run(request):
    p = owner(request)
    return _json(await request.app[RUNTIME].workflows.run(request.match_info['name'], p.id))


# -- notifications --------------------------------------------------------------------------
@routes.get('/api/v1/notifications')
async def notifications(request):
    p = principal(request)
    return _json(request.app[RUNTIME].notifier.inbox('owner' if p.is_owner else p.id, request.query.get('unread') == '1'))


@routes.post('/api/v1/notifications/{id}/read')
async def notification_read(request):
    p = principal(request)
    return _json({'ok': request.app[RUNTIME].notifier.mark_read('owner' if p.is_owner else p.id, request.match_info['id'])})


@routes.get('/api/v1/relay/{platform}')
async def relay_pending(request):
    """Bots fetch stored notifications for their own users (never the owner's)."""
    principal(request, 'delegate')
    platform = request.match_info['platform']
    if platform not in ('telegram', 'discord'):
        raise KeyError(platform)
    return _json(request.app[RUNTIME].notifier.relay_pending(f'user:{platform}:'))


@routes.post('/api/v1/relay/{platform}/{id}')
async def relay_done(request):
    principal(request, 'delegate')
    platform = request.match_info['platform']
    return _json({'ok': request.app[RUNTIME].notifier.mark_relayed(request.match_info['id'], f'user:{platform}:')})


# -- voice -------------------------------------------------------------------------------------
@routes.post('/api/v1/voice/transcribe')
async def voice_transcribe(request):
    principal(request, 'assistant')
    rt = request.app[RUNTIME]
    if rt.voice is None:
        raise web.HTTPNotFound(text='Voice module is not installed')
    data = await request.read()
    return _json(await rt.voice.transcribe(data, request.content_type or 'audio/ogg', request.query.get('language')))


@routes.post('/api/v1/voice/speak')
async def voice_speak(request):
    principal(request, 'assistant')
    rt = request.app[RUNTIME]
    if rt.voice is None:
        raise web.HTTPNotFound(text='Voice module is not installed')
    data = await body(request)
    audio, mime = await rt.voice.speak(str(data.get('text', '')), data.get('voice'))
    return web.Response(body=audio, content_type=mime)


# -- security, audit, backups, devices, modules ---------------------------------------------
@routes.get('/api/v1/audit')
async def audit(request):
    p = principal(request, 'audit')
    rt = request.app[RUNTIME]
    return _json(rt.audit.list(int(request.query.get('limit', 100)), None if p.is_owner else p.id, request.query.get('action')))


@routes.get('/api/v1/audit/verify')
async def audit_verify(request):
    principal(request, 'audit')
    ok, bad = request.app[RUNTIME].audit.verify()
    return _json({'ok': ok, 'first_bad_entry': bad})


@routes.get('/api/v1/security/tokens')
async def tokens(request):
    owner(request)
    return _json(request.app[RUNTIME].tokens.list())


@routes.post('/api/v1/security/tokens')
async def token_issue(request):
    p = owner(request)
    rt = request.app[RUNTIME]
    data = await body(request)
    scopes = set(data.get('scopes', []))
    if 'admin' in scopes:
        raise PermissionError('Issue admin tokens with the azella-automation command on the server')
    token_id, token = rt.tokens.issue(data['principal'], scopes, workspace=data.get('workspace', 'public'),
                                      label=data.get('label', ''), ttl_seconds=data.get('ttl_seconds'))
    rt.audit.record(p.id, 'token.issue', token_id, details={'principal': data['principal'], 'scopes': sorted(scopes)})
    return _json({'id': token_id, 'token': token, 'note': 'Shown once. Store it in the bot .env.'}, 201)


@routes.delete('/api/v1/security/tokens/{id}')
async def token_revoke(request):
    p = owner(request)
    rt = request.app[RUNTIME]
    ok = rt.tokens.revoke(request.match_info['id'])
    rt.audit.record(p.id, 'token.revoke', request.match_info['id'])
    return _json({'revoked': ok})


@routes.get('/api/v1/security/allowlist')
async def allowlist(request):
    owner(request)
    return _json(request.app[RUNTIME].tokens.allowed_users())


@routes.post('/api/v1/security/allowlist')
async def allowlist_add(request):
    p = owner(request)
    rt = request.app[RUNTIME]
    data = await body(request)
    rt.tokens.allow_user(data['principal'], workspace=data.get('workspace', 'public'), scopes=set(data.get('scopes', ['assistant', 'tasks'])))
    rt.audit.record(p.id, 'allowlist.add', data['principal'])
    return _json({'ok': True}, 201)


@routes.delete('/api/v1/security/allowlist/{principal}')
async def allowlist_remove(request):
    p = owner(request)
    rt = request.app[RUNTIME]
    ok = rt.tokens.disallow_user(request.match_info['principal'])
    rt.audit.record(p.id, 'allowlist.remove', request.match_info['principal'])
    return _json({'removed': ok})


@routes.get('/api/v1/backups')
async def backups(request):
    owner(request)
    rt = request.app[RUNTIME]
    folder = rt.settings.backup_dir
    files = sorted(folder.glob('azella-backup-*'), reverse=True) if folder.exists() else []
    return _json([{'name': f.name, 'size': f.stat().st_size, 'created': f.stat().st_mtime} for f in files])


@routes.post('/api/v1/backups')
async def backup_create(request):
    p = owner(request)
    rt = request.app[RUNTIME]
    return _json(await rt.workflows.run('backup', p.id), 201)


@routes.get('/api/v1/devices')
async def devices(request):
    owner(request)
    rt = request.app[RUNTIME]
    import httpx
    out = []
    async with httpx.AsyncClient(timeout=5) as client:
        for name, node in rt.settings.nodes.items():
            item = {'name': name, 'role': node.get('role', ''), 'url': node.get('url', ''), 'modules': node.get('modules', [])}
            try:
                r = await client.get(node['url'].rstrip('/') + node.get('health_path', '/healthz'))
                item['online'] = r.status_code == 200
            except (httpx.HTTPError, KeyError):
                item['online'] = False
            out.append(item)
    return _json(out)


@routes.get('/api/v1/modules')
async def modules(request):
    owner(request)
    rt = request.app[RUNTIME]
    from importlib.metadata import PackageNotFoundError, version
    pkgs = {}
    for pkg in ('azella-core', 'azella-telegram', 'azella-discord', 'azella-modules', 'azella-integrations', 'azella-automation', 'azella-cli'):
        try:
            pkgs[pkg] = version(pkg)
        except PackageNotFoundError:
            pkgs[pkg] = None
    return _json({'runtime': rt.modules_status(), 'packages': pkgs,
                  'enabled': rt.settings.raw.get('modules', {}).get('enabled')})


@routes.get('/api/v1/scopes')
async def scopes(request):
    principal(request)
    return _json(sorted(ALL_SCOPES))


@routes.get('/')
async def index(request):
    return web.FileResponse(CONSOLE / 'index.html')


def create_app(runtime) -> web.Application:
    app = web.Application(middlewares=[security_headers, errors], client_max_size=60 * 1024 * 1024)
    app[RUNTIME] = runtime
    app[LIMITER] = RateLimiter(float(os.getenv('AZELLA_API_RATE_PER_MINUTE', 120)), 60)
    app.add_routes(routes)
    app.router.add_static('/console/', CONSOLE, show_index=False)
    return app
