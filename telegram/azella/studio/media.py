"""Bounded media validation, sanitized images, content-addressed storage."""
import hashlib
import fcntl
import shutil
import time
from contextlib import contextmanager
import io
from pathlib import Path
import warnings
import os
import re
import tempfile
import threading
from PIL import Image, ImageOps, UnidentifiedImageError
from dataclasses import dataclass
from azella.studio.domain import MAX_FILE, checked_zip

# Optional decoder only; absence must not prevent normal JPEG/PNG/WebP startup.
try:
    import pillow_heif
except ImportError:
    pass
else:
    pillow_heif.register_heif_opener()


@dataclass(frozen=True)
class ImagePolicy:
    """Limits are explicit, injectable for previews/tests and bounded for this VM."""
    source_bytes: int = 10 * 1024 * 1024
    long_edge: int = 1600
    quality: int = 80
    target_bytes: int = 300 * 1024
    hard_bytes: int = 500 * 1024
    pixels: int = 20_000_000

    def __post_init__(self):
        if not (0 < self.source_bytes <= 10 * 1024 * 1024 and
                64 <= self.long_edge <= 4096 and 1 <= self.quality <= 95 and
                1024 <= self.target_bytes <= self.hard_bytes <= 500 * 1024 and
                0 < self.pixels <= 20_000_000):
            raise ValueError('Недопустимая политика обработки изображений')


IMAGE_MIMES = ('image/jpeg', 'image/png', 'image/webp')
IMAGE_SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.heif', '.avif'}
_image_slots = threading.BoundedSemaphore(1)


def optimize_image(name, data, policy=None):
    """Decode validated pixels, retain only a bounded, metadata-free first frame."""
    policy = policy or ImagePolicy()
    if not isinstance(data, bytes) or not 0 < len(data) <= policy.source_bytes:
        raise ValueError('Исходное изображение: до 10 МБ')
    with _image_slots, warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        try:
            # Restrict parser selection before examining attacker-controlled
            # headers; a later source.format check cannot protect Image.open.
            Image.init()
            formats=[name for name in ('JPEG','PNG','WEBP','GIF','HEIF','HEIC','AVIF') if name in Image.OPEN]
            with Image.open(io.BytesIO(data),formats=formats) as source:
                # HEIF/AVIF are accepted only if Pillow has a working decoder.
                if source.format not in ('JPEG', 'PNG', 'WEBP', 'GIF', 'HEIF', 'HEIC', 'AVIF'):
                    raise ValueError('Неподдерживаемое содержимое изображения')
                if min(source.size) < 1 or source.width * source.height > policy.pixels:
                    raise ValueError('Слишком много пикселей в изображении')
                source.seek(0)
                source.load()
                image = ImageOps.exif_transpose(source)
                alpha = image.mode in ('RGBA', 'LA') or 'transparency' in image.info
                image = image.convert('RGBA' if alpha else 'RGB')
                image.info.clear()
                image.thumbnail((policy.long_edge, policy.long_edge), Image.Resampling.LANCZOS)
                # Prefer original dimensions at quality 80; lower quality before size.
                best = None
                for _ in range(12):
                    for quality in dict.fromkeys((policy.quality, min(policy.quality, 65), min(policy.quality, 50), min(policy.quality, 35))):
                        output = io.BytesIO()
                        image.save(output, 'WEBP', quality=quality, method=4)
                        encoded = output.getvalue()
                        if best is None or len(encoded) < len(best):
                            best = encoded
                        if len(encoded) <= policy.target_bytes:
                            return Path(name).stem[:120] + '.webp', encoded, 'image/webp'
                    if max(image.size) <= 64:
                        break
                    image.thumbnail((max(1, int(image.width * .8)), max(1, int(image.height * .8))), Image.Resampling.LANCZOS)
                if best is not None and len(best) <= policy.hard_bytes:
                    return Path(name).stem[:120] + '.webp', best, 'image/webp'
                raise ValueError('Не удалось сжать изображение до 500 КБ')
        except (UnidentifiedImageError, OSError, EOFError, Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise ValueError('Изображение повреждено, небезопасно или декодер недоступен') from None


def validate(name, data):
    suffix = Path(name).suffix.casefold()
    if suffix in IMAGE_SUFFIXES:
        return optimize_image(name, data)
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError('Размер файла: до 12 МБ')
    # Explicit document-library uploads remain supported for backward compatibility.
    # They are never accepted by image-only import/cover paths.
    if suffix == '.pdf' and data.startswith(b'%PDF-'):
        return Path(name).name[:150], data, 'application/pdf'
    if suffix == '.txt':
        data.decode('utf-8')
        return Path(name).name[:150], data, 'text/plain'
    raise ValueError('Разрешены JPG, PNG, WebP, GIF и поддерживаемые HEIF/AVIF, PDF, TXT')


def unpack(name, data):
    if not name.casefold().endswith('.zip'):
        return [validate(name, data)]
    with checked_zip(data) as archive:
        return [validate(member.filename, archive.read(member)) for member in archive.infolist() if not member.is_dir()]


def _storage_limit(name, default, minimum=0):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError('Неверный лимит хранилища') from None
    if value < minimum:
        raise ValueError('Неверный лимит хранилища')
    return value


@contextmanager
def storage_lock(folder):
    """A filesystem lock covers quota accounting across Studio worker processes."""
    with (folder / '.azella-media.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _ensure_capacity(folder, amount):
    """Account immutable assets and published thumbnail cache under writer lock."""
    quota = _storage_limit('STUDIO_MEDIA_QUOTA_BYTES', 1024 ** 3, 1)
    reserve = _storage_limit('STUDIO_MEDIA_MIN_FREE_BYTES', 50 * 1024 ** 2)
    used = sum(p.stat().st_size for p in folder.iterdir()
               if p.is_file() and not p.is_symlink() and re.fullmatch(r'[a-f0-9]{64}', p.name))
    cache = folder / 'thumbnails'
    if cache.is_dir() and not cache.is_symlink():
        used += sum(p.stat().st_size for p in cache.iterdir()
                    if p.is_file() and not p.is_symlink() and re.fullmatch(r'[a-f0-9]{64}-(320|640)\.webp', p.name))
    if used + amount > quota:
        raise ValueError('Превышена квота хранилища')
    if shutil.disk_usage(folder).free - amount < reserve:
        raise ValueError('Недостаточно свободного места для безопасного сохранения')


def store(folder, name, data):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(data).hexdigest()
    path = folder / key
    with storage_lock(folder):
        if path.exists():
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != key:
                raise ValueError('Существующий медиафайл повреждён')
            os.utime(path,None,follow_symlinks=False)
            return key
        _ensure_capacity(folder, len(data))
        # Publish complete bytes atomically; no partial file is visible to readers.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.azella-media-', delete=False) as target:
                temporary = Path(target.name)
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != key:
                    raise ValueError('Существующий медиафайл повреждён')
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return key


def cleanup_temporary(folder, age_seconds=86400):
    """Remove only our stale interrupted-write files while holding the writer lock."""
    if type(age_seconds) is not int or age_seconds < 3600:
        raise ValueError('Минимальный срок очистки — один час')
    folder = Path(folder)
    if not folder.is_dir():
        return 0
    removed = 0
    with storage_lock(folder):
        cutoff = time.time() - age_seconds
        candidates = list(folder.glob('.azella-media-*'))
        cache = folder / 'thumbnails'
        if cache.is_dir() and not cache.is_symlink():
            candidates.extend(cache.glob('.azella-preview-*'))
        for path in candidates:
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
    return removed


_thumbnail_slots = threading.BoundedSemaphore(2)


def thumbnail(folder, digest, width=640):
    # A small VM must not decode every visible original simultaneously.
    with _thumbnail_slots, storage_lock(Path(folder)):
        return _thumbnail(folder, digest, width)


def _thumbnail(folder, digest, width):
    """Cache a bounded WebP preview without modifying the original media."""
    if not re.fullmatch(r'[a-f0-9]{64}', digest) or width not in (320, 640):
        raise ValueError('Недопустимый размер или идентификатор превью')
    folder = Path(folder)
    cache = folder / 'thumbnails'
    if cache.is_symlink() or (folder / digest).is_symlink():
        raise ValueError('Символические ссылки для медиа запрещены')
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = cache / f'{digest}-{width}.webp'
    if target.is_file():
        return target
    temporary = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(folder / digest) as source:
                if source.width * source.height > 20_000_000:
                    raise ValueError('Слишком большое изображение')
                source.thumbnail((width, width))
                image = source.convert('RGBA' if source.mode in ('RGBA', 'LA') or 'transparency' in source.info else 'RGB')
                image.info.clear()
                with tempfile.NamedTemporaryFile(dir=cache, prefix='.azella-preview-', delete=False) as output:
                    temporary = Path(output.name)
                    image.save(output, 'WEBP', quality=76, method=4)
        _ensure_capacity(folder, temporary.stat().st_size)
        os.replace(temporary, target)
        return target
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def import_local_media(repo, source_root, destination):
    """Explicit server-side migration; JSON-supplied paths cannot escape source_root."""
    root = Path(source_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Укажи существующую папку старого проекта')
    rows = repo.query("SELECT id,attributes->>'local_image' AS image FROM studio_items WHERE COALESCE(attributes->>'local_image','')<>'' ORDER BY id")
    report = {'scanned': len(rows), 'linked': 0, 'missing': [], 'errors': []}
    for row in rows:
        try:
            raw = Path(row['image'])
            paths = [raw] if raw.is_absolute() else [root/raw, root/'data'/raw]
            if 'data' in raw.parts:
                paths.append(root.joinpath(*raw.parts[raw.parts.index('data'):]))
            source = next((p.resolve() for p in paths if p.resolve().is_relative_to(root) and p.is_file()), None)
            if source is None:
                report['missing'].append(row['id'])
                continue
            with source.open('rb') as stream:
                data = stream.read(MAX_FILE + 1)
            filename, data, mime = validate(source.name, data)
            if mime not in IMAGE_MIMES:
                raise ValueError('Expected image')
            digest = store(destination, filename, data)
            repo.media(digest, filename, mime, len(data), {'item_id': row['id']}, None)
            report['linked'] += 1
        except (OSError, ValueError, RuntimeError):
            report['errors'].append(row['id'])
    return report



def inventory(repo, folder):
    """Read-only orphan report; referenced files are never removed by this action.

    Include every registered media row, even unattached uploads: they can still be
    used by drafts, albums, versions or an in-progress editorial workflow.
    """
    root = Path(folder)
    known = {row['digest'] for row in repo.query('SELECT digest FROM studio_media')}
    sizes, unexpected = {}, []
    if root.is_dir():
        for entry in root.iterdir():
            if entry.is_symlink():
                unexpected.append(entry.name)
            elif entry.is_file() and re.fullmatch(r'[a-f0-9]{64}', entry.name):
                sizes[entry.name] = entry.stat().st_size
            elif entry.name not in ('thumbnails', '.azella-media.lock'):
                unexpected.append(entry.name)
    cache = root / 'thumbnails'
    cache_bytes = sum(p.stat().st_size for p in cache.iterdir() if p.is_file() and not p.is_symlink()) if cache.is_dir() and not cache.is_symlink() else 0
    missing = sorted(known - sizes.keys())
    orphans = sorted(sizes.keys() - known)
    return dict(files=len(sizes), bytes=sum(sizes.values()) + cache_bytes,
                asset_bytes=sum(sizes.values()), cache_bytes=cache_bytes, registered=len(known),
                quota_bytes=_storage_limit('STUDIO_MEDIA_QUOTA_BYTES', 1024 ** 3, 1),
                minimum_free_bytes=_storage_limit('STUDIO_MEDIA_MIN_FREE_BYTES', 50 * 1024 ** 2),
                orphaned=[dict(digest=key, bytes=sizes[key]) for key in orphans],
                missing=missing, unexpected=sorted(unexpected), cleanup_performed=False)

def download_image(url):
    """Explicit image URL: DNS-pinned public HTTPS, no redirects/proxy/cookies."""
    import http.client
    import socket
    import ssl
    from urllib.parse import urlsplit
    from azella.media import public_image_url
    from azella.studio.source_import import checked_target
    public_image_url(url)
    parts,addresses=checked_target(url,allowed_hosts={urlsplit(url).hostname})
    connection=http.client.HTTPSConnection(parts.hostname,timeout=12,context=ssl.create_default_context())
    try:
        raw=socket.create_connection((addresses[0],443),timeout=12)
        try:connection.sock=connection._context.wrap_socket(raw,server_hostname=parts.hostname)
        except BaseException:raw.close();raise
        connection.request('GET',(parts.path or '/')+('?' + parts.query if parts.query else ''),headers={
            'User-Agent':'AzellaStudio/1.0','Accept':'image/jpeg,image/png,image/webp','Accept-Encoding':'identity'})
        reply=connection.getresponse()
        if reply.status!=200:raise ValueError('Изображение недоступно; используй прямую ссылку без перенаправления')
        if reply.getheader('Content-Type','').split(';')[0].lower() not in IMAGE_MIMES:
            raise ValueError('Ссылка должна возвращать JPG, PNG или WebP')
        if reply.getheader('Content-Encoding','identity').lower()!='identity':raise ValueError('Сжатый сетевой ответ не поддерживается')
        data=reply.read(ImagePolicy().source_bytes+1)
        return optimize_image('linked-image',data)
    except (OSError,http.client.HTTPException):
        raise ValueError('Не удалось безопасно скачать изображение') from None
    finally:connection.close()
