"""Backups and restore with checksums, optional encryption and a safety copy.

A backup is a gzip tarball with ``manifest.json`` (SHA-256 of every file).
SQLite databases are copied with the online backup API, so they are
consistent while services run. Secrets (``.env``, ``master.key``) are
included only in encrypted backups (``--encrypt`` / AZELLA_BACKUP_PASSPHRASE).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

SKIP_DIRS = {'venv', '.venv', 'backups', 'logs', 'src', 'run', '__pycache__', 'tmp'}
SECRET_FILES = {'.env', 'master.key'}
SQLITE_SUFFIXES = ('.sqlite3', '.sqlite', '.db')


class BackupError(Exception):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _is_sqlite(path: Path) -> bool:
    if path.suffix not in SQLITE_SUFFIXES:
        return False
    with path.open('rb') as fh:
        return fh.read(16) == b'SQLite format 3\x00'


def _collect(home: Path, include_secrets: bool) -> list[Path]:
    files = []
    for root, dirs, names in os.walk(home):
        rel_root = Path(root).relative_to(home)
        dirs[:] = [d for d in dirs if not (rel_root == Path('.') and d in SKIP_DIRS) and d != '__pycache__']
        for name in names:
            p = Path(root, name)
            rel = p.relative_to(home)
            if name.endswith(('-wal', '-shm', '-journal', '.tmp', '.pid', '.lock')):
                continue
            if name in SECRET_FILES and not include_secrets:
                continue
            if rel.parts and rel.parts[0] == 'state.json.tmp':
                continue
            files.append(p)
    return files


def create_backup(home: Path, out_dir: Path, *, passphrase: str | None = None, keep: int | None = None,
                  extra: dict[str, Path] | None = None) -> Path:
    """Create a backup of ``home``; ``extra`` maps archive folder → directory (e.g. Docker volume copies)."""
    home, out_dir = Path(home), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    encrypted = bool(passphrase)
    t = time.time()
    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(t)) + f'{int(t * 1000) % 1000:03d}'  # sortable, millisecond suffix
    manifest = {'format': 'azella-backup/1', 'created_at': time.time(), 'home': str(home), 'encrypted': encrypted,
                'includes_secrets': encrypted, 'files': {}}
    with tempfile.TemporaryDirectory(prefix='azella-backup-') as tmp:
        stage = Path(tmp, 'stage')
        stage.mkdir()
        sources = [(p, Path('home') / p.relative_to(home)) for p in _collect(home, encrypted)]
        for prefix, folder in (extra or {}).items():
            sources += [(p, Path(prefix) / p.relative_to(folder)) for p in Path(folder).rglob('*') if p.is_file()]
        for src, rel in sources:
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if _is_sqlite(src):
                s, d = sqlite3.connect(f'file:{src}?mode=ro', uri=True), sqlite3.connect(dst)
                try:
                    s.backup(d)
                finally:
                    d.close()
                    s.close()
            else:
                shutil.copy2(src, dst)
            manifest['files'][rel.as_posix()] = _sha256(dst)
        (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            tar.add(stage, arcname='azella-backup')
        data = buf.getvalue()
    suffix = '.tar.gz.aze' if encrypted else '.tar.gz'
    if encrypted:
        from azella_cli.crypto import encrypt
        data = encrypt(passphrase, data)
    target = out_dir / f'azella-backup-{stamp}{suffix}'
    while target.exists():  # two backups within the same millisecond
        stamp = stamp[:-3] + f'{(int(stamp[-3:]) + 1) % 1000:03d}'
        target = out_dir / f'azella-backup-{stamp}{suffix}'
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
    (target.parent / (target.name + '.sha256')).write_text(hashlib.sha256(data).hexdigest() + '  ' + target.name + '\n')
    if keep:
        prune(out_dir, keep)
    return target


def prune(out_dir: Path, keep: int) -> list[Path]:
    backups = sorted((p for p in out_dir.glob('azella-backup-*') if not p.name.endswith('.sha256')), key=lambda p: p.name)
    removed = []
    for old in backups[:-keep] if keep > 0 else []:
        old.unlink()
        sidecar = old.parent / (old.name + '.sha256')
        if sidecar.exists():
            sidecar.unlink()
        removed.append(old)
    return removed


def _safe_members(tar: tarfile.TarFile):
    for member in tar.getmembers():
        name = Path(member.name)
        if name.is_absolute() or '..' in name.parts or member.issym() or member.islnk() or member.isdev():
            raise BackupError(f'Unsafe path in backup: {member.name}')
        yield member


def verify_backup(path: Path, passphrase: str | None = None) -> dict:
    """Extract to a temporary folder and check every checksum. Returns the manifest."""
    with tempfile.TemporaryDirectory(prefix='azella-verify-') as tmp:
        return _extract(path, Path(tmp), passphrase)


def _extract(path: Path, dest: Path, passphrase: str | None) -> dict:
    data = Path(path).read_bytes()
    sidecar = Path(str(path) + '.sha256')
    if sidecar.exists() and sidecar.read_text().split()[0] != hashlib.sha256(data).hexdigest():
        raise BackupError('Backup file checksum does not match its .sha256 file')
    if path.name.endswith('.aze'):
        if not passphrase:
            raise BackupError('This backup is encrypted; provide the passphrase (AZELLA_BACKUP_PASSPHRASE)')
        from azella_cli.crypto import decrypt
        try:
            data = decrypt(passphrase, data)
        except Exception as exc:
            raise BackupError('Wrong passphrase or damaged backup') from exc
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            tar.extractall(dest, members=list(_safe_members(tar)), filter='data')
        root = dest / 'azella-backup'
        manifest = json.loads((root / 'manifest.json').read_text())
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        raise BackupError(f'Damaged or incomplete backup archive: {type(exc).__name__}') from exc
    if manifest.get('format') != 'azella-backup/1':
        raise BackupError('Unknown backup format')
    for rel, digest in manifest['files'].items():
        f = root / rel
        if not f.exists() or _sha256(f) != digest:
            raise BackupError(f'Checksum mismatch for {rel}')
    manifest['_root'] = str(root)
    return manifest


def restore_backup(path: Path, home: Path, *, passphrase: str | None = None, safety_dir: Path | None = None) -> dict:
    """Verify, save the current state, then replace files under ``home``.

    Files not in the backup are left in place (new databases are kept) except
    that databases present in the backup are replaced as a whole.
    """
    home = Path(home)
    with tempfile.TemporaryDirectory(prefix='azella-restore-') as tmp:
        manifest = _extract(path, Path(tmp), passphrase)
        safety = None
        if home.exists() and any(home.iterdir()):
            safety = create_backup(home, safety_dir or (home / 'backups' / 'pre-restore'), passphrase=passphrase)
        root = Path(manifest['_root']) / 'home'
        restored = 0
        for src in root.rglob('*') if root.exists() else []:
            if not src.is_file():
                continue
            dst = home / src.relative_to(root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            for side in ('-wal', '-shm'):
                stale = Path(str(dst) + side)
                if stale.exists():
                    stale.unlink()
            tmp_dst = dst.with_name(dst.name + '.restore-tmp')
            shutil.copy2(src, tmp_dst)
            os.replace(tmp_dst, dst)
            if dst.name in SECRET_FILES:
                os.chmod(dst, 0o600)
            restored += 1
        volumes = {p.name: p for p in Path(manifest['_root']).iterdir() if p.is_dir() and p.name.startswith('volume-')}
        extra_dir = None
        if volumes:
            extra_dir = home / 'restore-volumes'
            shutil.rmtree(extra_dir, ignore_errors=True)
            shutil.copytree(Path(manifest['_root']), extra_dir, ignore=shutil.ignore_patterns('home', 'manifest.json'))
    return {'restored_files': restored, 'safety_backup': str(safety) if safety else None,
            'volumes_staged': str(extra_dir) if extra_dir else None, 'created_at': manifest['created_at']}
