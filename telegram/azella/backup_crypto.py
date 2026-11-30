"""Streaming authenticated backup envelopes; keys are separate 32-byte files.

AES-256-GCM authenticates the whole archive before any extraction or restore.
Temporary plaintext is private and deleted on success and failure. Never send keys
with backup files; recovery depends on an independently retained key copy.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile

MAGIC = b'AZELLA-BACKUP\x01'
CHUNK = 1024 * 1024
DEFAULT_MAX_BYTES = 10 * 1024**3


def load_key(path):
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError('Backup key must be a private regular file (0600)')
        key = os.read(fd, 33)
        if len(key) != 32:
            raise ValueError('Backup encryption key must contain exactly 32 random bytes')
        return key
    finally:
        os.close(fd)


def generate_key(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(os.urandom(32))
        stream.flush()
        os.fsync(stream.fileno())


def encrypt_bundle(folder, destination, key_file):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from azella.studio.operations import verify_bundle
    folder = Path(folder).resolve()
    manifest = verify_bundle(folder)
    destination = Path(destination)
    key = load_key(key_file)
    nonce = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(MAGIC)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(MAGIC + nonce)
            class Sink:
                def write(self, data):
                    output.write(cipher.update(data))
                    return len(data)
                def flush(self):
                    output.flush()
            with tarfile.open(fileobj=Sink(), mode='w|') as archive:
                for name in ['manifest.json', *sorted(manifest['files'])]:
                    source = folder/name
                    if source.is_symlink() or not source.is_file():
                        raise ValueError('Invalid backup file')
                    archive.add(source, arcname=name, recursive=False)
            output.write(cipher.finalize())
            output.write(cipher.tag)
            output.flush()
            os.fsync(output.fileno())
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


@contextmanager
def decrypted_bundle(source, key_file, *, max_bytes=DEFAULT_MAX_BYTES):
    """Verify GCM before parsing tar, reject links/path traversal/oversized archives."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from azella.studio.operations import verify_bundle
    key = load_key(key_file)
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError('Invalid archive limit')
    with tempfile.TemporaryDirectory(prefix='azella-decrypt-') as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        archive_file = root/'archive.tar'
        try:
            with open(source, 'rb') as encrypted:
                size = os.fstat(encrypted.fileno()).st_size
                overhead = len(MAGIC) + 12 + 16
                if size < overhead or size - overhead > max_bytes or encrypted.read(len(MAGIC)) != MAGIC:
                    raise ValueError('Invalid encrypted backup format or size')
                nonce = encrypted.read(12)
                encrypted.seek(-16, os.SEEK_END)
                tag = encrypted.read(16)
                encrypted.seek(len(MAGIC) + 12)
                cipher = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
                cipher.authenticate_additional_data(MAGIC)
                remaining = size - overhead
                fd = os.open(archive_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    while remaining:
                        data = encrypted.read(min(CHUNK, remaining))
                        if not data:
                            raise ValueError('Truncated encrypted backup')
                        output.write(cipher.update(data))
                        remaining -= len(data)
                    output.write(cipher.finalize())
            extracted = root/'bundle'
            extracted.mkdir(mode=0o700)
            total = 0
            names = set()
            with tarfile.open(archive_file, mode='r:') as archive:
                for entry in archive:
                    relative = Path(entry.name)
                    if (not entry.isfile() or relative.is_absolute() or '..' in relative.parts
                            or '\\' in entry.name or entry.name in names or len(names) >= 100000):
                        raise ValueError('Unsafe backup archive member')
                    if entry.size < 0 or total + entry.size > max_bytes:
                        raise ValueError('Backup archive exceeds limit')
                    names.add(entry.name)
                    total += entry.size
                    target = extracted/relative
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, 'wb') as output, archive.extractfile(entry) as data:
                        shutil.copyfileobj(data, output, length=CHUNK)
            verify_bundle(extracted)
            yield extracted
        finally:
            archive_file.unlink(missing_ok=True)


def decrypt_bundle(source, destination, key_file):
    """Offline inspection only; never overwrites a working directory or database."""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with decrypted_bundle(source, key_file) as folder:
        # copytree refuses a race-created destination, too.
        shutil.copytree(folder, destination)
    destination.chmod(0o700)
    return destination
