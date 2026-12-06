"""Encryption for stored tokens and backups (AES-256-GCM, scrypt for passphrases).

Requires ``cryptography`` (``azella-modules[security]``). The instance key is
read from ``AZELLA_MASTER_KEY`` (urlsafe base64, 32 bytes) or from a 0600 key
file that is generated on first use.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from pathlib import Path

from azella_modules.common.db import Database, data_dir, now

MAGIC = b'AZE1'


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError('Install azella-modules[security] (cryptography) to encrypt data') from exc
    return AESGCM


def available() -> bool:
    try:
        _aesgcm()
        return True
    except RuntimeError:
        return False


def load_master_key(key_file: Path | None = None) -> bytes:
    env = os.getenv('AZELLA_MASTER_KEY', '').strip()
    if env:
        key = base64.urlsafe_b64decode(env + '=' * (-len(env) % 4))
        if len(key) != 32:
            raise ValueError('AZELLA_MASTER_KEY must decode to 32 bytes')
        return key
    path = key_file or (data_dir() / 'master.key')
    if path.exists():
        if os.name == 'posix' and path.stat().st_mode & 0o077:
            raise PermissionError(f'{path} must not be readable by other users (chmod 600)')
        key = base64.urlsafe_b64decode(path.read_text().strip())
        if len(key) != 32:
            raise ValueError('Invalid master key file')
        return key
    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as fh:
        fh.write(base64.urlsafe_b64encode(key).decode())
    return key


def encrypt(key: bytes, plaintext: bytes, aad: bytes = b'') -> bytes:
    nonce = secrets.token_bytes(12)
    return MAGIC + nonce + _aesgcm()(key).encrypt(nonce, plaintext, aad or None)


def decrypt(key: bytes, blob: bytes, aad: bytes = b'') -> bytes:
    if not blob.startswith(MAGIC):
        raise ValueError('Not an Azella encrypted blob')
    nonce, body = blob[4:16], blob[16:]
    return _aesgcm()(key).decrypt(nonce, body, aad or None)


def passphrase_key(passphrase: str, salt: bytes) -> bytes:
    import hashlib
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def encrypt_with_passphrase(passphrase: str, plaintext: bytes) -> bytes:
    salt = secrets.token_bytes(16)
    return b'AZP1' + salt + encrypt(passphrase_key(passphrase, salt), plaintext)


def decrypt_with_passphrase(passphrase: str, blob: bytes) -> bytes:
    if not blob.startswith(b'AZP1'):
        raise ValueError('Not a passphrase-encrypted Azella file')
    salt = blob[4:20]
    return decrypt(passphrase_key(passphrase, salt), blob[20:])


class TokenVault:
    """Encrypted key-value store for OAuth tokens and integration credentials."""

    def __init__(self, db: Database, key: bytes | None = None):
        self.db = db
        self._key = key
        db.executescript('''CREATE TABLE IF NOT EXISTS vault (
            name TEXT PRIMARY KEY, value BLOB NOT NULL, updated_at REAL NOT NULL)''')

    @property
    def key(self) -> bytes:
        if self._key is None:
            self._key = load_master_key()
        return self._key

    def put(self, name: str, value: dict | str) -> None:
        raw = json.dumps(value).encode()
        blob = encrypt(self.key, raw, aad=name.encode())
        if self.db.kind == 'postgres':
            self.db.execute('INSERT INTO vault(name,value,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at', (name, blob, now()))
        else:
            self.db.execute('INSERT OR REPLACE INTO vault(name,value,updated_at) VALUES(?,?,?)', (name, blob, now()))

    def get(self, name: str):
        row = self.db.one('SELECT value FROM vault WHERE name=?', (name,))
        if not row:
            return None
        return json.loads(decrypt(self.key, bytes(row['value']), aad=name.encode()))

    def delete(self, name: str) -> bool:
        return self.db.execute('DELETE FROM vault WHERE name=?', (name,)) > 0

    def names(self) -> list[str]:
        return [r['name'] for r in self.db.query('SELECT name FROM vault ORDER BY name')]
