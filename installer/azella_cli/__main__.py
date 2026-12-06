"""azella — install, run and maintain Azella."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from azella_cli import registry, system
from azella_cli.state import State, home_dir, read_env, validate


def _state(home: Path) -> State:
    try:
        return State.load(home)
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from None


def cmd_modules(args, home: Path) -> int:
    if args.action == 'list':
        try:
            state = State.load(home)
            enabled = set(state.modules)
        except FileNotFoundError:
            enabled = set()
        print(f'{"module":14} {"state":10} {"kind":9} description')
        for m in registry.MODULES.values():
            kind = 'service' if m.service else 'library'
            mark = 'enabled' if m.name in enabled else '-'
            flags = ' (heavy)' if m.heavy else ''
            flags += ' (experimental)' if m.status == 'experimental' else ''
            print(f'{m.name:14} {mark:10} {kind:9} {m.description}{flags}')
        print('\nProfiles: ' + ', '.join(registry.PROFILES))
        return 0
    state = _state(home)
    names = [n.strip() for n in args.names.split(',')]
    if args.action == 'enable':
        modules = registry.resolve(state.modules + names)
    else:
        for n in names:
            if n in ('core', 'cli'):
                raise SystemExit(f'{n} cannot be disabled')
            dependants = [m for m in state.modules if n in registry.MODULES[m].depends and m not in names]
            if dependants:
                raise SystemExit(f'{n} is needed by {", ".join(dependants)}; disable those first')
        modules = [m for m in state.modules if m not in names]
    added = [m for m in modules if m not in state.modules]
    if added and state.mode == 'native':
        from azella_cli.setup import install_packages
        if install_packages(home, Path(state.source), modules, args.dry_run):
            return 1
    if args.action == 'disable' and not args.dry_run:
        from azella_cli.services import Manager
        stopping = [registry.MODULES[n].service for n in names if registry.MODULES[n].service in Manager(home, state).services]
        if stopping:
            Manager(home, state).stop(stopping)
    state.modules = modules
    if not args.dry_run:
        state.save(home)
        _sync_config_modules(home, modules)
        if state.service_manager == 'systemd':
            from azella_cli.services import Manager
            Manager(home, state).install_units()
    print(f'Enabled modules: {", ".join(modules)}')
    print('Restart to apply: azella restart')
    return 0


def _sync_config_modules(home: Path, modules: list[str]) -> None:
    import tomllib
    from azella_cli.state import CONFIG_HEADER, dump_toml
    path = home / 'config' / 'azella.toml'
    cfg = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault('modules', {})['enabled'] = modules
    backup = path.with_suffix('.toml.bak')
    if path.exists():
        shutil.copy2(path, backup)
    path.write_text(CONFIG_HEADER + dump_toml(cfg))


def cmd_doctor(home: Path) -> int:
    problems = 0
    state = None
    try:
        state = State.load(home)
        print(f'Azella at {home}: profile {state.profile}, mode {state.mode}, {state.service_manager} services')
    except FileNotFoundError:
        print(f'Azella is not set up in {home}')
    modules = state.modules if state else ['core']
    for c in system.preflight(home, modules, bool(state and state.mode == 'docker'), offline=False):
        print(f'  {c.symbol} {c.name}: {c.detail}')
        problems += (not c.ok and c.level == 'error')
    for level, msg in validate(home, state):
        print(f'  {"✔" if level == "ok" else "!" if level == "warning" else "✘"} {msg}')
        problems += level == 'error'
    if state:
        from azella_cli.services import Manager
        for s in Manager(home, state).status():
            ok = s['state'].startswith(('running', 'active')) or 'healthy' in s['state']
            print(f'  {"✔" if ok else "!"} service {s["service"]}: {s["state"]}')
        if 'automation' in state.modules:
            env = read_env(home / '.env')
            port = env.get('AZELLA_AUTOMATION_PORT', '8765')
            try:
                import urllib.request
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3) as r:
                    print(f'  ✔ automation API healthy on port {port}' if r.status == 200 else f'  ! automation API HTTP {r.status}')
            except OSError:
                print(f'  ! automation API not reachable on 127.0.0.1:{port}')
        if 'telegram' in state.modules and state.mode == 'native':
            lock = home / 'data' / '.azella-runtime.lock'
            print(f'  ✔ single Telegram polling process is enforced by {lock.name}' if lock.parent.exists() else '  ! Telegram data folder missing')
        backups = sorted((home / 'backups').glob('azella-backup-*.tar.gz*'))
        backups = [b for b in backups if not b.name.endswith('.sha256')]
        if not backups:
            print('  ! no backups yet: run "azella backup" (and schedule it)')
        else:
            age = (time.time() - backups[-1].stat().st_mtime) / 86400
            print(f'  {"✔" if age < 8 else "!"} last backup {backups[-1].name} ({age:.1f} days old)')
    print('doctor: ' + ('no blocking problems' if not problems else f'{problems} problem(s) need attention'))
    return 1 if problems else 0


def cmd_backup(args, home: Path) -> int:
    from azella_cli.backup import create_backup
    state = None
    try:
        state = State.load(home)
    except FileNotFoundError:
        pass
    passphrase = os.getenv(args.passphrase_env) if args.encrypt else None
    if args.encrypt and not passphrase:
        raise SystemExit(f'Set {args.passphrase_env} to the backup passphrase')
    extra = {}
    tmp_vol = None
    if state and state.mode == 'docker':
        import tempfile
        from azella_cli.services import Manager
        tmp_vol = Path(tempfile.mkdtemp(prefix='azella-vol-'))
        mgr = Manager(home, state)
        for svc, path in (('telegram', '/app/data'), ('automation', '/data')):
            if svc in mgr.services:
                dest = tmp_vol / f'volume-{svc}'
                if mgr.compose('cp', f'{svc}:{path}', str(dest), capture=True).returncode == 0:
                    extra[f'volume-{svc}'] = dest
    keep = args.keep
    out = Path(args.output).expanduser() if args.output else home / 'backups'
    target = create_backup(home, out, passphrase=passphrase, keep=keep, extra=extra)
    if tmp_vol:
        shutil.rmtree(tmp_vol, ignore_errors=True)
    print(f'Backup written: {target}')
    if not passphrase:
        print('Note: unencrypted backups exclude .env and master.key. Use --encrypt to include them.')
    return 0


def cmd_restore(args, home: Path) -> int:
    from azella_cli.backup import BackupError, restore_backup, verify_backup
    passphrase = os.getenv(args.passphrase_env)
    path = Path(args.file).expanduser()
    try:
        manifest = verify_backup(path, passphrase)
    except BackupError as exc:
        raise SystemExit(f'Backup check failed: {exc}') from None
    print(f'Backup from {time.strftime("%Y-%m-%d %H:%M", time.localtime(manifest["created_at"]))}: {len(manifest["files"])} files verified.')
    if args.verify_only:
        return 0
    if not args.yes and sys.stdin.isatty():
        if input(f'Replace current data in {home}? A safety backup is made first. Type "restore": ').strip() != 'restore':
            print('Cancelled.')
            return 1
    state = None
    try:
        state = State.load(home)
    except FileNotFoundError:
        pass
    from azella_cli.services import Manager
    if state:
        Manager(home, state).stop()
    result = restore_backup(path, home, passphrase=passphrase)
    print(json.dumps(result, indent=2))
    if result['volumes_staged']:
        print('Docker volume copies were staged; copy them back with "docker compose cp" after starting the containers.')
    if state and not args.no_start:
        state = State.load(home) if (home / 'state.json').exists() else state
        return Manager(home, state).start()
    return 0


def cmd_update(args, home: Path) -> int:
    from azella_cli.backup import create_backup
    from azella_cli.services import Manager
    from azella_cli.setup import install_packages
    state = _state(home)
    src = Path(state.source)
    git = ['git', '-C', str(src)]
    if args.rollback:
        if not state.previous_commit:
            raise SystemExit('No previous version recorded')
        target = state.previous_commit
    else:
        if subprocess.run(git + ['status', '--porcelain', '--untracked-files=no'], capture_output=True, text=True).stdout.strip():
            raise SystemExit(f'{src} has local changes; commit or stash them before updating')
        if subprocess.run(git + ['fetch', '--tags', '--quiet'], check=False).returncode:
            raise SystemExit('git fetch failed')
        target = args.ref or 'origin/main'
    resolved = subprocess.run(git + ['rev-parse', '--verify', f'{target}^{{commit}}'], capture_output=True, text=True)
    if resolved.returncode:
        raise SystemExit(f'Unknown version {target}')
    new_commit = resolved.stdout.strip()
    current = state.commit
    if new_commit == current and not args.force:
        print('Already at this version.')
        return 0
    if args.check:
        log = subprocess.run(git + ['log', '--oneline', f'{current}..{new_commit}'], capture_output=True, text=True).stdout
        print(f'Update available {current[:8]} → {new_commit[:8]}:\n{log}')
        return 0
    backup = create_backup(home, home / 'backups', passphrase=os.getenv('AZELLA_BACKUP_PASSPHRASE') or None)
    print(f'Pre-update backup: {backup}')
    mgr = Manager(home, state)
    mgr.stop()
    if subprocess.run(git + ['switch', '--detach', new_commit], check=False).returncode:
        mgr.start()
        raise SystemExit('Checkout failed; services restarted on the previous version')
    rc = 0
    if state.mode == 'native':
        rc = install_packages(home, src, state.modules, False)
    if rc:
        print('Install failed; rolling back code', file=sys.stderr)
        subprocess.run(git + ['switch', '--detach', current], check=False)
        install_packages(home, src, state.modules, False)
        mgr.start()
        return 1
    state.previous_commit, state.commit, state.updated_at = current, new_commit, time.time()
    state.save(home)
    rc = mgr.start()
    print(f'Updated to {new_commit[:8]}. Roll back with: azella update --rollback (restore data with: azella restore {backup})')
    return rc


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy code page
        if hasattr(stream, 'reconfigure') and (stream.encoding or '').lower().replace('-', '') != 'utf8':
            stream.reconfigure(errors='replace')
    parser = argparse.ArgumentParser(prog='azella', description=__doc__)
    parser.add_argument('--home', default=str(home_dir()), help='Installation folder (default ~/.azella or $AZELLA_HOME)')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('setup', help='Install or reconfigure Azella')
    p.add_argument('--profile', choices=list(registry.PROFILES))
    p.add_argument('--modules', help='Comma-separated modules (added to the profile)')
    p.add_argument('--with', dest='with_', action='append', help='Add optional modules, e.g. --with ocr,ollama')
    p.add_argument('--role', choices=list(registry.ROLES), help='Node role for --profile distributed')
    p.add_argument('--mode', choices=['auto', 'native', 'docker'], default='native')
    p.add_argument('--source', help='Azella checkout (default: auto-detect)')
    p.add_argument('--timezone')
    p.add_argument('--yes', '-y', action='store_true', help='Non-interactive')
    p.add_argument('--start', action='store_true', help='Start services after setup')
    p.add_argument('--no-start', action='store_true')
    p.add_argument('--no-systemd', action='store_true', help='Use PID-file process management')
    p.add_argument('--import-env', action='store_true', help='Copy .env from the source checkout (existing installs)')
    p.add_argument('--dry-run', action='store_true', help='Show what would be done')
    p.add_argument('--check-only', action='store_true', help='Run preflight checks only')
    p.add_argument('--offline', action='store_true', help='Skip network checks')
    p.add_argument('--force', action='store_true', help='Continue despite failed checks')
    for name in ('start', 'stop', 'restart'):
        sp = sub.add_parser(name, help=f'{name.title()} services')
        sp.add_argument('services', nargs='*')
    sub.add_parser('status', help='Show service status')
    p = sub.add_parser('logs', help='Show logs')
    p.add_argument('service', nargs='?')
    p.add_argument('-f', '--follow', action='store_true')
    p.add_argument('-n', '--lines', type=int, default=100)
    sub.add_parser('doctor', help='Diagnose the installation')
    p = sub.add_parser('update', help='Update to a release tag or main, with backup and rollback')
    p.add_argument('--ref')
    p.add_argument('--check', action='store_true', help='Only show what would change')
    p.add_argument('--rollback', action='store_true')
    p.add_argument('--force', action='store_true')
    p = sub.add_parser('backup', help='Create a backup')
    p.add_argument('--output')
    p.add_argument('--encrypt', action='store_true')
    p.add_argument('--passphrase-env', default='AZELLA_BACKUP_PASSPHRASE')
    p.add_argument('--keep', type=int, default=None, help='Keep only the newest N backups')
    p = sub.add_parser('restore', help='Restore a backup')
    p.add_argument('file')
    p.add_argument('--passphrase-env', default='AZELLA_BACKUP_PASSPHRASE')
    p.add_argument('--verify-only', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--no-start', action='store_true')
    p = sub.add_parser('modules', help='List, enable or disable modules')
    msub = p.add_subparsers(dest='action', required=True)
    msub.add_parser('list')
    for name in ('enable', 'disable'):
        mp = msub.add_parser(name)
        mp.add_argument('names')
        mp.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('config', help='Configuration commands')
    csub = p.add_subparsers(dest='action', required=True)
    csub.add_parser('validate')
    csub.add_parser('show')
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser()
    os.environ['AZELLA_HOME'] = str(home)

    if args.cmd == 'setup':
        from azella_cli.setup import setup
        return setup(args)
    if args.cmd in ('start', 'stop', 'restart'):
        from azella_cli.services import Manager
        mgr = Manager(home, _state(home))
        return getattr(mgr, args.cmd)(args.services or None)
    if args.cmd == 'status':
        from azella_cli.services import Manager
        state = _state(home)
        print(f'profile {state.profile} · mode {state.mode} · modules: {", ".join(state.modules)}')
        for s in Manager(home, state).status():
            print(f'  {s["service"]:12} {s["state"]}')
        return 0
    if args.cmd == 'logs':
        from azella_cli.services import Manager
        return Manager(home, _state(home)).logs(args.service, args.follow, args.lines)
    if args.cmd == 'doctor':
        return cmd_doctor(home)
    if args.cmd == 'update':
        return cmd_update(args, home)
    if args.cmd == 'backup':
        return cmd_backup(args, home)
    if args.cmd == 'restore':
        return cmd_restore(args, home)
    if args.cmd == 'modules':
        return cmd_modules(args, home)
    if args.cmd == 'config':
        if args.action == 'show':
            path = home / 'config' / 'azella.toml'
            print(path.read_text() if path.exists() else f'{path} does not exist')
            return 0
        state = None
        try:
            state = State.load(home)
        except FileNotFoundError:
            pass
        results = validate(home, state)
        for level, msg in results:
            print(f'{"✔" if level == "ok" else "!" if level == "warning" else "✘"} {msg}')
        return 1 if any(level == 'error' for level, _ in results) else 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
