"""Offline, read-only preflight. Does not load .env or contact Telegram/AI.

Run: python -m azella.diagnostics_rc [--database PATH] [--root PATH]
Statuses describe configuration and local checks, never API availability.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit


def _available(module):
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def inspect_database(path):
    if not path:
        return 'NOT_CONFIGURED'
    database = Path(path)
    if not database.is_file():
        return 'MISSING'
    # Immutable mode cannot create journals/SHM, but ignores WAL. Refuse stale checks.
    if Path(str(database) + '-wal').exists():
        return 'BLOCKED_WAL_REQUIRES_CONSISTENT_BACKUP'
    try:
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro&immutable=1', uri=True) as db:
            db.execute('PRAGMA query_only=ON')
            ok = db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            return 'PASS_OFFLINE_SNAPSHOT' if ok else 'FAIL'
    except (OSError, sqlite3.Error, ValueError):
        return 'FAIL'


def diagnose(env=None, *, database=None, root=None):
    env = dict(os.environ if env is None else env)
    root = Path(root) if root is not None else Path(__file__).resolve().parent.parent
    checks = {}
    token = env.get('BOT_TOKEN', '')
    checks['bot_token'] = 'CONFIGURED_NOT_VERIFIED' if re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]{20,}', token) else 'MISSING_OR_INVALID'
    checks['explicit_owner'] = 'CONFIGURED_NOT_VERIFIED' if re.fullmatch(r'[1-9][0-9]*', env.get('OWNER_ID', '')) else 'MISSING_OR_INVALID'
    target = env.get('TARGET_CHAT_ID', '')
    checks['target_chat'] = 'CONFIGURED_NOT_VERIFIED' if re.fullmatch(r'-[1-9][0-9]*', target) else 'NOT_CONFIGURED_OR_INVALID'
    checks['sqlite'] = inspect_database(database if database is not None else env.get('DATABASE_PATH'))
    checks['sdk'] = {name: 'AVAILABLE' if _available(module) else 'MISSING' for name, module in (
        ('aiogram', 'aiogram'), ('aiosqlite', 'aiosqlite'), ('gemini', 'google.genai'))}
    kind = env.get('AI_PROVIDER', 'legacy' if env.get('OPENAI_API_KEY') else 'none').lower()
    if kind == 'none':
        checks['ai_provider'] = 'DISABLED_LOCAL_FALLBACK'
    elif kind == 'gemini':
        checks['ai_provider'] = 'CONFIGURED_NOT_VERIFIED' if env.get('GEMINI_API_KEY') and env.get('GEMINI_MODEL') and checks['sdk']['gemini'] == 'AVAILABLE' else 'INCOMPLETE'
    elif kind == 'legacy':
        checks['ai_provider'] = 'CONFIGURED_NOT_VERIFIED' if env.get('OPENAI_API_KEY') else 'INCOMPLETE'
    elif kind == 'ollama':
        # Mirror the local-only endpoint policy without importing runtime providers.
        try:
            endpoint = urlsplit(env.get('OLLAMA_BASE_URL', 'http://127.0.0.1:11434'))
            valid = (bool(env.get('OLLAMA_MODEL')) and endpoint.scheme in ('http', 'https')
                     and endpoint.hostname in ('localhost', '127.0.0.1', '::1', 'ollama')
                     and not any((endpoint.username, endpoint.password, endpoint.query, endpoint.fragment))
                     and endpoint.path in ('', '/'))
            checks['ai_provider'] = 'CONFIGURED_NOT_VERIFIED' if valid else 'INCOMPLETE_OR_INVALID'
        except ValueError:
            checks['ai_provider'] = 'INCOMPLETE_OR_INVALID'
    else:
        checks['ai_provider'] = 'UNKNOWN_PROVIDER'
    try:
        manifest = root / 'assets/avatars/manifest.json'
        data = json.loads(manifest.read_text(encoding='utf-8'))
        paths = [root / name for name in data['assets'].values()]
        checks['avatar_assets'] = 'PRESENT_NOT_DECODED' if paths and all(p.is_file() and p.resolve().is_relative_to(root.resolve()) for p in paths) else 'MISSING_OR_INVALID'
    except (OSError, ValueError, KeyError, TypeError):
        checks['avatar_assets'] = 'MISSING_OR_INVALID'
    return {'mode': 'offline_read_only', 'live_telegram': 'NOT_TESTED', 'live_ai': 'NOT_TESTED', 'checks': checks}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database')
    parser.add_argument('--root')
    args = parser.parse_args(argv)
    print(json.dumps(diagnose(database=args.database, root=args.root), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
