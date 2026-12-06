"""azella-automation: run the assistant server and manage tokens and connections."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys

from azella_modules.security.secrets import install_log_redaction


def _runtime():
    from azella_automation.config import load_settings
    from azella_automation.runtime import Runtime
    return Runtime(load_settings())


async def serve(host: str, port: int, with_worker: bool = True) -> None:
    from aiohttp import web
    from azella_automation.server import create_app
    rt = _runtime()
    await rt.start_mcp_clients()
    app = create_app(rt)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logging.info('Azella Automation listening on http://%s:%s', host, port)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, rt.stop)
        except NotImplementedError:  # Windows
            pass
    jobs = [asyncio.create_task(rt._stop.wait())]
    if with_worker:
        jobs += [asyncio.create_task(rt.worker()), asyncio.create_task(rt.scheduler.run())]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        rt.stop()
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await runner.cleanup()
        await rt.close()
        logging.info('Azella Automation stopped')


async def ask(text: str, timeout: float) -> int:
    from azella_modules.security.auth import Principal
    rt = _runtime()
    try:
        task = rt.submit(Principal('owner', frozenset({'admin'}), 'personal', True), text, 'cli')
        task = await rt.run_until_done(task['id'], timeout)
        if task['status'] == 'waiting_approval':
            for a in rt.approvals.list('pending'):
                if a['task_id'] == task['id']:
                    print(f'Needs approval {a["id"]}:\n{a["summary"]}')
            return 3
        print(task['result'] or task['error'] or task['status'])
        return 0 if task['status'] == 'succeeded' else 1
    finally:
        await rt.close()


async def connect(features: list[str], account: str) -> None:
    from azella_integrations.oauth import OAuthClient, loopback_flow, scopes_for
    from azella_modules.security.crypto import TokenVault
    rt = _runtime()
    provider, scopes = scopes_for(features)
    oauth = OAuthClient(provider, TokenVault(rt.db), account)
    print('Open this URL in a browser on this computer and approve access:')
    code, verifier, redirect = await asyncio.to_thread(loopback_flow, oauth, scopes)
    await oauth.exchange(code, verifier, redirect, scopes)
    rt.audit.record('owner', 'integration.connect', provider.name, details={'scopes': scopes})
    print(f'Connected {provider.name} with scopes: {", ".join(scopes)}')
    await rt.close()


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)  # databases, keys and exports are private to the service account
    from azella_automation.config import azella_home, load_dotenv
    load_dotenv(azella_home() / '.env')  # before argument defaults read the environment
    parser = argparse.ArgumentParser(prog='azella-automation', description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('serve', help='Run API, console, task worker and scheduler')
    p.add_argument('--host', default=os.getenv('AZELLA_AUTOMATION_HOST', '127.0.0.1'))
    p.add_argument('--port', type=int, default=int(os.getenv('AZELLA_AUTOMATION_PORT', 8765)))
    p.add_argument('--no-worker', action='store_true', help='API only (run workers elsewhere)')
    sub.add_parser('worker', help='Run only the task worker and scheduler')
    p = sub.add_parser('ask', help='Run one request as the owner and print the answer')
    p.add_argument('text')
    p.add_argument('--timeout', type=float, default=120)
    p = sub.add_parser('token', help='Manage API tokens')
    tsub = p.add_subparsers(dest='action', required=True)
    t = tsub.add_parser('issue')
    t.add_argument('--principal', default='owner')
    t.add_argument('--owner', action='store_true', help='Owner token with full rights')
    t.add_argument('--scopes', default='assistant,tasks')
    t.add_argument('--workspace', default='personal')
    t.add_argument('--label', default='')
    tsub.add_parser('list')
    t = tsub.add_parser('revoke')
    t.add_argument('id')
    p = sub.add_parser('allow', help='Allow a bot user, e.g. user:telegram:123')
    p.add_argument('principal')
    p.add_argument('--workspace', default='public')
    p.add_argument('--scopes', default='assistant,tasks')
    p.add_argument('--remove', action='store_true')
    p = sub.add_parser('connect', help='Connect Google or Microsoft with OAuth (opens a local callback)')
    p.add_argument('features', help='Comma list, e.g. gmail.read,gmail.drafts,calendar.write or outlook.read,outlook.calendar.read')
    p.add_argument('--account', default='default')
    sub.add_parser('mcp', help='Serve Azella tools over MCP stdio (owner rights, approvals still apply)')
    sub.add_parser('audit-verify', help='Verify the tamper-evident audit chain')
    args = parser.parse_args(argv)

    logging.basicConfig(level=os.getenv('AZELLA_LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(name)s: %(message)s',
                        stream=sys.stderr)
    install_log_redaction()

    if args.cmd == 'serve':
        asyncio.run(serve(args.host, args.port, not args.no_worker))
    elif args.cmd == 'worker':
        async def work():
            rt = _runtime()
            await asyncio.gather(rt.worker(), rt.scheduler.run())
        asyncio.run(work())
    elif args.cmd == 'ask':
        return asyncio.run(ask(args.text, args.timeout))
    elif args.cmd == 'token':
        rt = _runtime()
        if args.action == 'issue':
            scopes = {'admin'} if args.owner else {s.strip() for s in args.scopes.split(',') if s.strip()}
            tid, token = rt.tokens.issue(args.principal, scopes, workspace=args.workspace, owner=args.owner, label=args.label)
            rt.audit.record('cli', 'token.issue', tid, details={'principal': args.principal, 'scopes': sorted(scopes)})
            print(json.dumps({'id': tid, 'token': token, 'note': 'Shown once; store it securely.'}, indent=2))
        elif args.action == 'list':
            print(json.dumps(rt.tokens.list(), indent=2, default=str))
        else:
            print('revoked' if rt.tokens.revoke(args.id) else 'not found')
    elif args.cmd == 'allow':
        rt = _runtime()
        if args.remove:
            print('removed' if rt.tokens.disallow_user(args.principal) else 'not found')
        else:
            rt.tokens.allow_user(args.principal, workspace=args.workspace, scopes={s for s in args.scopes.split(',') if s})
            print(f'allowed {args.principal} in workspace {args.workspace}')
    elif args.cmd == 'connect':
        asyncio.run(connect([f.strip() for f in args.features.split(',') if f.strip()], args.account))
    elif args.cmd == 'mcp':
        from azella_modules.security.auth import Principal
        from azella_automation.mcp import serve_stdio
        rt = _runtime()
        asyncio.run(serve_stdio(rt, Principal('owner', frozenset({'admin'}), 'personal', True)))
    elif args.cmd == 'audit-verify':
        ok, bad = _runtime().audit.verify()
        print('audit chain OK' if ok else f'audit chain broken at entry {bad}')
        return 0 if ok else 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
