"""Passphrase encryption for backups (scrypt + AES-256-GCM).

Uses the ``cryptography`` package when present (installed with Automation).
The format is compatible with ``azella_modules.security.crypto``.
"""
from __future__ import annotations

import hashlib
import secrets


def _aes():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError('Encrypted backups need the "cryptography" package (pip install cryptography)') from exc
    return AESGCM


def _key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def encrypt(passphrase: str, data: bytes) -> bytes:
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    return b'AZP1' + salt + b'AZE1' + nonce + _aes()(_key(passphrase, salt)).encrypt(nonce, data, None)


def decrypt(passphrase: str, blob: bytes) -> bytes:
    if not blob.startswith(b'AZP1') or blob[20:24] != b'AZE1':
        raise ValueError('Not an Azella encrypted backup')
    salt, nonce = blob[4:20], blob[24:36]
    return _aes()(_key(passphrase, salt)).decrypt(nonce, blob[36:], None)
