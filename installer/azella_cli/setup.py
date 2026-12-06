"""``azella setup``: preflight checks, packages, configuration and services."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from azella_cli import registry, system
from azella_cli.state import State, default_config, write_config

ENV_TEMPLATE = '''# Azella private settings. Keep this file readable only by you (chmod 600).
# Telegram (profile telegram/bots/home-server/full)
# BOT_TOKEN=
# OWNER_ID=
# Discord
# DISCORD_BOT_TOKEN=
# AZELLA_STANDALONE_OWNER_ID=
# AI providers (any subset; free tiers and local models work)
# GEMINI_API_KEY=
# GEMINI_MODEL=gemini-2.5-flash
# OPENAI_API_KEY=
# OPENAI_MODEL=
# ANTHROPIC_API_KEY=
# ANTHROPIC_MODEL=
# GROQ_API_KEY=
# GROQ_MODEL=
# OPENROUTER_API_KEY=
# OPENROUTER_MODEL=
# OLLAMA_BASE_URL=http://127.0.0.1:11434
# OLLAMA_MODEL=
# Automation
# AZELLA_TIMEZONE=Europe/Riga
# AZELLA_OWNER_PRINCIPALS=user:telegram:<your Telegram id>,user:discord:<your Discord id>
# AZELLA_AUTOMATION_URL=http://127.0.0.1:8765
# AZELLA_AUTOMATION_TOKEN=
# AZELLA_BACKUP_PASSPHRASE=
'''


def run(cmd: list[str], dry: bool, **kw) -> int:
    print('  $ ' + ' '.join(cmd))
    if dry:
        return 0
    return subprocess.run(cmd, check=False, **kw).returncode


def choose_modules_interactively() -> list[str]:
    print('Available modules:')
    choices = [m for m in registry.MODULES.values() if m.name not in ('cli', 'core')]
    for i, m in enumerate(choices, 1):
        flags = ' [heavy]' if m.heavy else ''
        flags += ' [docker]' if m.docker_only else ''
        flags += ' [experimental]' if m.status == 'experimental' else ''
        print(f'  {i:2}. {m.name:13} {m.description}{flags}')
    raw = input('Numbers or names, comma separated: ').strip()
    picked = []
    for token in raw.replace(' ', '').split(','):
        if token.isdigit() and 1 <= int(token) <= len(choices):
            picked.append(choices[int(token) - 1].name)
        elif token:
            picked.append(token)
    return picked


def choose_profile_interactively() -> str:
    names = list(registry.PROFILES)
    print('Installation profiles:')
    for i, name in enumerate(names, 1):
        print(f'  {i:2}. {name:12} {registry.PROFILES[name].description}')
    raw = input('Choose a profile [automation]: ').strip() or 'automation'
    return names[int(raw) - 1] if raw.isdigit() and 1 <= int(raw) <= len(names) else raw


def find_source(explicit: str | None) -> Path:
    candidates = [explicit, os.getenv('AZELLA_SOURCE'), Path.cwd(), Path(__file__).resolve().parents[2]]
    for c in candidates:
        if c and (Path(c) / 'core' / 'pyproject.toml').exists() and (Path(c) / 'installer' / 'pyproject.toml').exists():
            return Path(c).resolve()
    raise SystemExit('Cannot find the Azella source checkout; pass --source /path/to/azella')


def git_commit(source: Path) -> str:
    try:
        return subprocess.run(['git', '-C', str(source), 'rev-parse', 'HEAD'], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def install_packages(home: Path, source: Path, modules: list[str], dry: bool) -> int:
    venv = home / 'venv'
    py = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not py.exists():
        if run([sys.executable, '-m', 'venv', str(venv)], dry):
            return 1
    targets = [str(source / t.split('[')[0]) + (('[' + t.split('[')[1]) if '[' in t else '') for t in registry.packages_for(modules)]
    rc = run([str(py), '-m', 'pip', 'install', '--disable-pip-version-check', '-q', '--upgrade', 'pip>=24'], dry)
    rc = rc or run([str(py), '-m', 'pip', 'install', '--disable-pip-version-check', *targets], dry)
    rc = rc or run([str(py), '-m', 'pip', 'check'], dry)
    return rc


def setup(args) -> int:
    home = Path(args.home).expanduser().resolve()
    interactive = not args.yes and sys.stdin.isatty()
    profile = args.profile or (None if args.modules else (choose_profile_interactively() if interactive else 'automation'))
    if profile and profile not in registry.PROFILES:
        raise SystemExit(f'Unknown profile {profile!r}. Profiles: {", ".join(registry.PROFILES)}')
    requested: list[str] = []
    if args.role:
        if profile not in (None, 'distributed'):
            raise SystemExit('--role is only used with --profile distributed')
        requested += list(registry.ROLES[args.role])
    elif profile:
        requested += list(registry.PROFILES[profile].modules)
    if profile == 'custom' and interactive and not args.modules:
        requested += choose_modules_interactively()
    if args.modules:
        requested += [m.strip() for m in args.modules.split(',') if m.strip()]
    for extra in args.with_ or []:
        requested += [m.strip() for m in extra.split(',') if m.strip()]
    modules = registry.resolve(requested)
    mode = args.mode
    if mode == 'auto':
        mode = 'docker' if any(registry.MODULES[m].docker_only for m in modules) and shutil.which('docker') else 'native'
    if mode == 'native':
        skipped = [m for m in modules if registry.MODULES[m].docker_only]
        if skipped:
            print(f'Note: {", ".join(skipped)} run only in Docker; configure an existing server instead (e.g. STUDIO_DATABASE_URL).')
    source = find_source(args.source)
    print(f'Azella setup → {home}\n  profile: {profile or "custom"}  mode: {mode}\n  modules: {", ".join(modules)}')

    ports = {registry.MODULES[m].service: registry.MODULES[m].port for m in modules
             if registry.MODULES[m].port and (mode == 'docker' or not registry.MODULES[m].docker_only)}
    checks = system.preflight(home, modules, mode == 'docker', offline=args.offline, ports=ports)
    failed = False
    for c in checks:
        print(f'  {c.symbol} {c.name}: {c.detail}')
        failed |= (not c.ok and c.level == 'error')
    if failed and not args.force:
        print('Preflight failed. Fix the errors above or pass --force.', file=sys.stderr)
        return 2
    if args.check_only:
        return 0

    timezone = args.timezone or os.getenv('AZELLA_TIMEZONE') or _local_timezone()
    env, cfg_path = home / '.env', home / 'config' / 'azella.toml'
    if args.dry_run:
        print(f'  would create {home}/{{config,data,logs,backups,run}}, {home / ".env"} (0600) and {home / "config" / "azella.toml"}')
    else:
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        for sub in ('config', 'data', 'logs', 'backups', 'run'):
            (home / sub).mkdir(exist_ok=True)
        if not env.exists():
            legacy = source / '.env'
            if args.import_env and legacy.exists():
                shutil.copy2(legacy, env)
                print(f'  imported {legacy} → {env}')
            else:
                env.write_text(ENV_TEMPLATE)
        os.chmod(env, 0o600)
        cfg_path = write_config(home, default_config(profile or 'custom', modules, timezone, args.role or ''), overwrite=False)
        print(f'  config: {cfg_path}')

    if mode == 'native':
        if install_packages(home, source, modules, args.dry_run):
            print('Package installation failed.', file=sys.stderr)
            return 1
    else:
        if install_packages(home, source, ['cli'], args.dry_run):  # the azella command itself
            print('Could not install the azella command.', file=sys.stderr)
            return 1
        if run(['docker', 'compose', '--project-directory', str(source), 'config', '--quiet'], args.dry_run,
               env={**os.environ, 'AZELLA_ENV_FILE': str(env)}):
            print('docker compose configuration is invalid.', file=sys.stderr)
            return 1

    previous = None
    try:
        previous = State.load(home)
    except FileNotFoundError:
        pass
    manager = 'docker' if mode == 'docker' else ('systemd' if system.has_systemd_user() and not args.no_systemd else 'process')
    state = State(profile=profile or 'custom', modules=modules, mode=mode, source=str(source), service_manager=manager,
                  role=args.role or '', version='2.0.0a1', commit=git_commit(source),
                  previous_commit=previous.commit if previous else '', installed_at=previous.installed_at if previous else time.time(),
                  updated_at=time.time())
    if not args.dry_run:
        state.save(home)
    if manager == 'systemd' and not args.dry_run:
        from azella_cli.services import Manager
        units = Manager(home, state).install_units()
        print(f'  systemd user units: {", ".join(u.name for u in units) or "none"}')
        print('  To start services at boot without logging in, run once: sudo loginctl enable-linger "$USER"')
    if 'automation' in modules and not args.dry_run and mode == 'native':
        _issue_owner_token(home)
    print('\nNext steps:')
    print(f'  1. Edit {env} (bot tokens, AI keys) and {cfg_path} if needed.')
    print('  2. azella config validate')
    print('  3. azella start   (azella status / azella logs / azella doctor)')
    if not args.no_start and not args.dry_run and args.start:
        from azella_cli.services import Manager
        return Manager(home, state).start()
    return 0


def _issue_owner_token(home: Path) -> None:
    marker = home / 'config' / 'owner-token.issued'
    if marker.exists():
        return
    py = home / 'venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    r = subprocess.run([str(py), '-m', 'azella_automation', 'token', 'issue', '--owner', '--label', 'installer'],
                       env={**os.environ, 'AZELLA_HOME': str(home)}, capture_output=True, text=True, cwd=home)
    if r.returncode == 0:
        token_file = home / 'config' / 'owner-token.txt'
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as fh:
            fh.write(r.stdout)
        marker.write_text(time.strftime('%Y-%m-%d %H:%M:%S'))
        print(f'  owner API token saved to {token_file} (read it once, then delete the file)')
    else:
        print('  could not issue the owner token yet: ' + (r.stderr.strip().splitlines() or ['unknown error'])[-1])


def _local_timezone() -> str:
    try:
        link = os.readlink('/etc/localtime')
        if 'zoneinfo/' in link:
            return link.split('zoneinfo/', 1)[1]
    except OSError:
        pass
    tzfile = Path('/etc/timezone')
    if tzfile.exists():
        return tzfile.read_text().strip() or 'UTC'
    return 'UTC'
