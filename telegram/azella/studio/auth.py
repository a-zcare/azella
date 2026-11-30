"""Argon2id for new passwords; legacy scrypt verification during migration."""
import hashlib
import hmac
import secrets
import threading

# Bound memory-hard work on the small VM even under parallel login attempts.
_HASH_SLOTS = threading.BoundedSemaphore(2)


def password_hash(password, salt=None):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise ValueError('Пароль должен содержать 12–256 символов')
    # salt is retained only for verification of existing scrypt passwords.
    if salt is not None:
        with _HASH_SLOTS:
            value = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
        return f'scrypt${salt}${value.hex()}'
    from argon2 import PasswordHasher, Type
    with _HASH_SLOTS:
        return PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, type=Type.ID).hash(password)


def verify(password, encoded):
    if not isinstance(password,str) or not isinstance(encoded,str) or not 12 <= len(password) <= 256:
        return False
    try:
        if encoded.startswith('$argon2id$'):
            from argon2 import PasswordHasher
            from argon2.exceptions import VerificationError, InvalidHashError
            try:
                with _HASH_SLOTS:return PasswordHasher().verify(encoded,password)
            except (VerificationError, InvalidHashError): return False
        method, salt, _ = encoded.split('$')
        return method == 'scrypt' and hmac.compare_digest(password_hash(password, salt), encoded)
    except (ValueError, TypeError):
        return False


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()
