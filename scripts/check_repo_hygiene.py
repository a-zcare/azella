#!/usr/bin/env python3
"""Fail when the repository would publish secrets or private data.

Checks every file Git would track (tracked + untracked, not ignored):
  * forbidden file types: .env files, databases, keys, Telegram sessions, owner tokens;
  * high-signal credential patterns (API keys, bot tokens, private keys, JWTs).
A line may opt out with the marker ``pragma: allowlist secret`` (synthetic fixtures only).
Standard library only; run from the repository root.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

FORBIDDEN = [
    (re.compile(r'(^|/)\.env($|\.(?!example$)[^/]+$)'), 'environment file'),
    (re.compile(r'\.(sqlite3?|db)(-wal|-shm|-journal)?$'), 'database'),
    (re.compile(r'\.(pem|key|p12|pfx)$'), 'key material'),
    (re.compile(r'\.session(-journal)?$'), 'Telegram session'),
    (re.compile(r'(^|/)owner-token\.txt$'), 'API token file'),
    (re.compile(r'\.tar\.gz\.aze$|(^|/)azella-backup-'), 'backup archive'),
]
PATTERNS = [
    ('private key', re.compile(r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----')),
    ('OpenAI/Anthropic key', re.compile(r'\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{32,}')),
    ('GitHub token', re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})')),
    ('Google API key', re.compile(r'\bAIza[0-9A-Za-z_\-]{35}\b')),
    ('Slack token', re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{20,}')),
    ('AWS key', re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b')),
    ('Telegram bot token', re.compile(r'\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b')),
    ('Discord bot token', re.compile(r'\b[MNO][A-Za-z\d]{23,25}\.[\w-]{6}\.[\w-]{27,38}\b')),
    ('JWT', re.compile(r'\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}')),
    ('Azella API token', re.compile(r'\bazt_[A-Za-z0-9_\-]{40,}')),
]
ALLOW = 'pragma: allowlist secret'
SKIP_SUFFIXES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.pdf', '.woff', '.woff2', '.ttf', '.whl', '.gz', '.zip')


def candidate_files() -> list[str]:
    out = subprocess.run(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
                         capture_output=True, check=True).stdout.decode()
    return sorted({f for f in out.split('\0') if f})


def main() -> int:
    problems = []
    for name in candidate_files():
        path = Path(name)
        if not path.is_file():
            continue
        for rx, what in FORBIDDEN:
            if rx.search(name):
                problems.append(f'{name}: {what} must not be committed')
        if name.lower().endswith(SKIP_SUFFIXES) or path.stat().st_size > 5_000_000:
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if ALLOW in line:
                continue
            for what, rx in PATTERNS:
                if rx.search(line):
                    problems.append(f'{name}:{lineno}: looks like a {what}')
    for p in problems:
        print(p)
    print(f'hygiene: {len(problems)} problem(s) in {len(candidate_files())} files')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
