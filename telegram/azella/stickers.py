"""Safe sticker archive preparation and resumable Telegram sticker uploads.

No Telegram call is made while inspecting an archive.  The only operation that
creates a public sticker set is ``upload_job`` after an owner-bound UI confirm.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
import unicodedata
import zipfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from PIL import Image, UnidentifiedImageError, features

from azella_core.catalog_storage import reading, transaction

log = logging.getLogger(__name__)


def _telegram_description(exc: BaseException) -> str:
    """Return a bounded Telegram description with credentials removed."""
    description = str(getattr(exc, "message", "") or str(exc)).strip()
    description = re.sub(r"(?i)\bbot\s*\d{5,}:[A-Za-z0-9_-]{20,}\b", "[redacted-token]", description)
    description = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[redacted-token]", description)
    for key in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        secret = os.getenv(key, "")
        if secret:
            description = description.replace(secret, "[redacted]")
    return description[:320] or type(exc).__name__


def _log_sticker_failure(context: str, exc: BaseException) -> None:
    """Log Telegram's useful error text without attaching private traceback data."""
    try:
        from aiogram.exceptions import TelegramAPIError
    except ImportError:  # pragma: no cover - aiogram is a required runtime dependency
        TelegramAPIError = ()
    if TelegramAPIError and isinstance(exc, TelegramAPIError):
        code = getattr(exc, "error_code", None)
        if code is None:
            code = 400 if type(exc).__name__ == "TelegramBadRequest" else "unknown"
        log.error("%s: Telegram API error code=%s description=%s", context,
                  code, _telegram_description(exc))
    else:
        log.warning("%s (%s)", context, type(exc).__name__)

# Resource limits are intentionally conservative for the 1 GB production VM.
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 300
MAX_MEMBER_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_COMPRESSION_RATIO = 1000
MAX_PIXELS = 16_000_000
MAX_STATIC_BYTES = 10 * 1024 * 1024
MAX_STATIC_UPLOAD_BYTES = 512 * 1024
MAX_TGS_BYTES = 64 * 1024
MAX_WEBM_BYTES = 256 * 1024
MAX_STICKERS_PER_SET = 120
CREATE_BATCH = 50
ALLOWED = {".png", ".webp", ".tgs", ".webm"}

DDL = """
CREATE TABLE IF NOT EXISTS sticker_jobs (
 job_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
 source_message_id INTEGER NOT NULL, archive_sha256 TEXT NOT NULL, title TEXT NOT NULL,
 mode TEXT NOT NULL DEFAULT 'create' CHECK(mode IN ('create','add')),
 target_name TEXT, status TEXT NOT NULL CHECK(status IN
 ('staged','confirmed','uploading','completed','failed','cancel_requested','cancelled','cancelled_partial')),
 staging_dir TEXT NOT NULL, manifest_json TEXT NOT NULL, pack_names_json TEXT NOT NULL DEFAULT '[]',
 progress INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL, errors_json TEXT NOT NULL DEFAULT '[]',
 status_message_id INTEGER, split_confirmed INTEGER NOT NULL DEFAULT 0, remote_base_count INTEGER,
 created_at REAL NOT NULL, updated_at REAL NOT NULL,
 UNIQUE(owner_id, archive_sha256)
);
CREATE INDEX IF NOT EXISTS sticker_jobs_owner ON sticker_jobs(owner_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS sticker_packs (
 name TEXT PRIMARY KEY, title TEXT NOT NULL, owner_id INTEGER NOT NULL,
 url TEXT NOT NULL, item_count INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sticker_packs_owner ON sticker_packs(owner_id, created_at DESC);
CREATE TABLE IF NOT EXISTS sticker_assets (
 owner_id INTEGER NOT NULL, pack_name TEXT NOT NULL, sha256 TEXT NOT NULL,
 source_job_id TEXT NOT NULL, position INTEGER NOT NULL, created_at REAL NOT NULL,
 PRIMARY KEY(owner_id,pack_name,sha256)
);
CREATE INDEX IF NOT EXISTS sticker_assets_job ON sticker_assets(source_job_id);
"""


@dataclass(frozen=True)
class Asset:
    filename: str
    path: str
    format: str
    sha256: str
    emoji: str
    warnings: tuple[str, ...] = ()

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Inspection:
    assets: tuple[Asset, ...]
    errors: tuple[str, ...]
    duplicates: tuple[str, ...]
    ignored: tuple[str, ...]
    archive_sha256: str


def _safe_member_name(name: str) -> str:
    if not name or "\x00" in name or "\\" in name:
        raise ValueError("опасный путь в архиве")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("опасный путь в архиве")
    return "/".join(path.parts)


def _emoji(filename: str) -> str:
    value = unicodedata.normalize("NFKC", Path(filename).stem).casefold()
    mapping = {
        "love": "❤️", "heart": "❤️", "любов": "❤️", "люблю": "❤️",
        "laugh": "😂", "lol": "😂", "смеш": "😂", "смех": "😂",
        "sad": "😢", "груст": "😢", "cry": "😢", "плач": "😢",
        "angry": "😡", "зл": "😡", "mad": "😡", "еда": "🍽️",
        "food": "🍽️", "кот": "🐱", "cat": "🐱", "dog": "🐶",
        "собак": "🐶", "yes": "👍", "да": "👍", "no": "👎",
        "нет": "👎", "fire": "🔥", "огонь": "🔥", "привет": "👋",
        "hello": "👋", "hi": "👋",
    }
    for key, emoji in mapping.items():
        if key in value:
            return emoji
    # A neutral, valid emoji is preferable to guessing from artwork.
    return "🙂"


def _ebml_vint(data: bytes, pos: int, *, identifier: bool = False):
    if pos >= len(data) or data[pos] == 0:
        raise ValueError("повреждённый EBML заголовок")
    first = data[pos]
    mask, length = 0x80, 1
    while not first & mask:
        mask >>= 1
        length += 1
        if length > 8: raise ValueError("некорректный EBML размер")
    if pos + length > len(data): raise ValueError("обрезанный EBML заголовок")
    raw = data[pos:pos+length]
    if identifier:
        return int.from_bytes(raw, "big"), pos + length
    value = first & (mask - 1)
    for byte in raw[1:]: value = (value << 8) | byte
    unknown = value == (1 << (7 * length)) - 1
    return (None if unknown else value), pos + length


def _ebml_children(data: bytes, start: int, end: int):
    pos = start
    while pos < end:
        ident, pos = _ebml_vint(data, pos, identifier=True)
        size, pos = _ebml_vint(data, pos)
        child_end = end if size is None else pos + size
        if child_end > end or child_end < pos:
            raise ValueError("EBML элемент выходит за границы файла")
        yield ident, pos, child_end
        pos = child_end


def _ebml_int(data: bytes, start: int, end: int) -> int:
    if not 1 <= end-start <= 8: raise ValueError("некорректное EBML число")
    return int.from_bytes(data[start:end], "big")


def _webm_valid(data: bytes) -> bool:
    """Inspect Matroska metadata without invoking an external media decoder."""
    if not data.startswith(b"\x1aE\xdf\xa3"):
        return False
    roots = list(_ebml_children(data, 0, len(data)))
    segment = next(((a, b) for ident, a, b in roots if ident == 0x18538067), None)
    if segment is None: raise ValueError("в WebM отсутствует Segment")
    children = list(_ebml_children(data, *segment))
    info = next(((a, b) for ident, a, b in children if ident == 0x1549A966), None)
    tracks = next(((a, b) for ident, a, b in children if ident == 0x1654AE6B), None)
    if not info or not tracks: raise ValueError("в WebM отсутствуют Info или Tracks")
    timescale, duration = 1_000_000, None
    for ident, a, b in _ebml_children(data, *info):
        if ident == 0x2AD7B1: timescale = _ebml_int(data, a, b)
        elif ident == 0x4489:
            if b-a == 4: duration = __import__("struct").unpack(">f", data[a:b])[0]
            elif b-a == 8: duration = __import__("struct").unpack(">d", data[a:b])[0]
    if not timescale or duration is None or duration * timescale > 3_000_000_000:
        raise ValueError("длительность WebM не указана или превышает 3 секунды")
    videos, audios = [], 0
    for ident, start, end in _ebml_children(data, *tracks):
        if ident != 0xAE: continue
        entry = {child_id: (a, b) for child_id, a, b in _ebml_children(data, start, end)}
        track_type = _ebml_int(data, *entry[0x83]) if 0x83 in entry else None
        codec = data[slice(*entry[0x86])].decode("ascii", "ignore") if 0x86 in entry else ""
        if track_type == 2: audios += 1
        if track_type == 1:
            if codec != "V_VP9": raise ValueError("видео должно использовать кодек VP9")
            if 0x23E383 not in entry or _ebml_int(data, *entry[0x23E383]) > 33_333_333:
                raise ValueError("частоту кадров WebM нельзя подтвердить в пределах 30 FPS")
            if 0xE0 not in entry: raise ValueError("в WebM отсутствуют размеры видеокадра")
            video = {child_id: (a, b) for child_id, a, b in _ebml_children(data, *entry[0xE0])}
            width = _ebml_int(data, *video[0xB0]) if 0xB0 in video else 0
            height = _ebml_int(data, *video[0xBA]) if 0xBA in video else 0
            videos.append((width, height))
    if audios: raise ValueError("WebM стикер не должен содержать аудиодорожку")
    if len(videos) != 1: raise ValueError("WebM должен содержать одну видеодорожку")
    width, height = videos[0]
    if not (width == 512 and 1 <= height <= 512 or height == 512 and 1 <= width <= 512):
        raise ValueError("одна сторона WebM должна быть 512 px, другая — не более 512 px")
    return True


def _read_limited(zf: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(min(64 * 1024, cap + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise ValueError("файл превышает ограничение размера")
            chunks.append(chunk)
    if total != info.file_size:
        raise ValueError("размер распакованных данных не совпадает с архивом")
    return b"".join(chunks)


def validate_asset(filename: str, data: bytes) -> tuple[str, tuple[str, ...]]:
    """Validate content and Telegram format constraints without altering pixels."""
    suffix = Path(filename).suffix.casefold()
    if suffix not in ALLOWED:
        raise ValueError("формат не поддерживается")
    warnings: list[str] = []
    if suffix in (".png", ".webp"):
        if len(data) > MAX_STATIC_BYTES:
            raise ValueError("статический стикер больше 10 MiB — локального лимита безопасности")
        try:
            with __import__("warnings").catch_warnings():
                __import__("warnings").simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    if image.format != ("PNG" if suffix == ".png" else "WEBP"):
                        raise ValueError("расширение не совпадает с форматом изображения")
                    if image.width * image.height > MAX_PIXELS:
                        raise ValueError("слишком большое разрешение изображения")
                    image.verify()
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    has_alpha = "A" in image.getbands() or "transparency" in image.info
                    if not has_alpha:
                        warnings.append("прозрачность не обнаружена; фон не изменён")
                    if image.width != 512 and image.height != 512 or image.width > 512 or image.height > 512:
                        warnings.append("размер будет пропорционально приведён к ограничению Telegram без кадрирования")
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ValueError("повреждённое изображение или превышен лимит декодирования") from exc
        return "static", tuple(warnings)
    if suffix == ".tgs":
        if len(data) > MAX_TGS_BYTES or not data.startswith(b"\x1f\x8b"):
            raise ValueError("TGS должен быть gzip-файлом размером не более 64 KiB")
        try:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = decompressor.decompress(data, 2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024 or decompressor.unconsumed_tail:
                raise ValueError("распакованный TGS превышает лимит")
            raw += decompressor.flush(2 * 1024 * 1024 + 1 - len(raw))
            if len(raw) > 2 * 1024 * 1024 or not decompressor.eof or decompressor.unused_data:
                raise ValueError("распакованный TGS превышает лимит")
            document = json.loads(raw)
            if not isinstance(document, dict) or not all(key in document for key in ("w", "h", "fr", "ip", "op")):
                raise ValueError("некорректная структура TGS")
            if document["w"] != 512 or document["h"] != 512:
                raise ValueError("холст TGS должен быть ровно 512×512 px")
            if document["fr"] != 60 or (document["op"] - document["ip"]) / document["fr"] > 3:
                raise ValueError("частота или длительность TGS превышает лимит Telegram")
        except (OSError, EOFError, zlib.error, json.JSONDecodeError, TypeError, KeyError, ZeroDivisionError) as exc:
            raise ValueError("повреждённая или некорректная TGS-анимация") from exc
        return "animated", ("границы объектов и корректность цикла подтвердит Telegram",)
    if len(data) > MAX_WEBM_BYTES or not data.startswith(b"\x1aE\xdf\xa3"):
        raise ValueError("WebM должен быть корректным EBML-файлом размером не более 256 KiB")
    _webm_valid(data)
    warnings.append("окончательный рендер и совместимость проверит Telegram Bot API")
    return "video", tuple(warnings)


def _prepare_static_upload(filename: str, data: bytes) -> tuple[bytes, str, tuple[str, ...]]:
    """Keep compliant images byte-for-byte; otherwise make a bounded WebP.

    Resizing preserves the full canvas and aspect ratio. Lossless WebP is tried
    first; lossy encoding is used only when necessary to meet Telegram's limit.
    """
    suffix = Path(filename).suffix.casefold()
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        width, height = image.size
        if len(data) <= MAX_STATIC_UPLOAD_BYTES and max(width, height) == 512:
            return data, suffix, ()
        if not Image.registered_extensions().get(".webp") or not features.check("webp"):
            raise ValueError("Изображение требует подготовки, но WebP-кодек недоступен")
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA" if has_alpha else "RGB")
        scale = 512 / max(width, height)
        target = (max(1, round(width * scale)), max(1, round(height * scale)))
        if image.size != target:
            image = image.resize(target, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="WEBP", lossless=True, method=6)
        converted = output.getvalue()
        if len(converted) > MAX_STATIC_UPLOAD_BYTES:
            for quality in (95, 90, 85, 80, 75, 70, 65, 60, 55, 50):
                output = io.BytesIO()
                image.save(output, format="WEBP", lossless=False, quality=quality, method=6, exact=True)
                converted = output.getvalue()
                if len(converted) <= MAX_STATIC_UPLOAD_BYTES:
                    break
        if len(converted) > MAX_STATIC_UPLOAD_BYTES:
            raise ValueError("Не удалось подготовить изображение к лимиту Telegram 512 KiB без сильного ухудшения")
    return converted, ".webp", ("Подготовлено как WebP без кадрирования; прозрачность сохранена, при необходимости снижено качество для лимита 512 KiB",)


def _inspect_zip_bytes(archive: bytes, staging: Path, *, source_name: str = "stickers.zip") -> Inspection:
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise ValueError("архив превышает 32 MiB")
    digest = hashlib.sha256(archive).hexdigest()
    if staging.is_symlink():
        raise ValueError("небезопасный путь временного каталога")
    staging.mkdir(parents=True, exist_ok=True, mode=0o700)
    if staging.is_symlink() or not staging.is_dir():
        raise ValueError("небезопасный путь временного каталога")
    os.chmod(staging, 0o700)
    assets: list[Asset] = []
    errors: list[str] = []
    duplicates: list[str] = []
    ignored: list[str] = []
    hashes: set[str] = set()
    names: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(__import__("io").BytesIO(archive)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ValueError("в архиве более 300 элементов")
            for info in sorted(infos, key=lambda item: unicodedata.normalize("NFKC", item.filename).casefold()):
                try:
                    name = _safe_member_name(info.filename.rstrip("/")) if not info.is_dir() else _safe_member_name(info.filename.rstrip("/"))
                    mode = (info.external_attr >> 16) & 0xFFFF
                    file_type = stat.S_IFMT(mode)
                    if stat.S_ISLNK(mode) or (file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR)):
                        raise ValueError("ссылка или special file в ZIP")
                    if info.flag_bits & 0x1:
                        raise ValueError("зашифрованные файлы не поддерживаются")
                    if info.is_dir():
                        continue
                    folded = unicodedata.normalize("NFKC", name).casefold()
                    if folded in names:
                        raise ValueError("повторяющееся имя файла")
                    names.add(folded)
                    suffix = Path(name).suffix.casefold()
                    if suffix not in ALLOWED:
                        ignored.append(name)
                        continue
                    if info.file_size > MAX_MEMBER_BYTES:
                        raise ValueError("файл превышает 10 MiB")
                    if info.file_size and info.compress_size == 0:
                        raise ValueError("некорректный коэффициент сжатия")
                    if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                        raise ValueError("подозрительный коэффициент сжатия ZIP")
                    total += info.file_size
                    if total > MAX_TOTAL_BYTES:
                        raise ValueError("распакованный архив превышает 64 MiB")
                    content = _read_limited(zf, info, MAX_MEMBER_BYTES)
                    try:
                        kind, warnings = validate_asset(name, content)
                        if kind == "static":
                            content, suffix, prep_warnings = _prepare_static_upload(name, content)
                            warnings = warnings + prep_warnings
                    except ValueError as exc:
                        errors.append(f"{name}: {exc}")
                        continue
                    file_hash = hashlib.sha256(content).hexdigest()
                    if file_hash in hashes:
                        duplicates.append(name)
                        continue
                    hashes.add(file_hash)
                    target = staging / f"{len(assets):04d}_{file_hash[:12]}{suffix}"
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(target, flags, 0o600)
                    with os.fdopen(fd, "wb") as output:
                        output.write(content)
                    assets.append(Asset(name, str(target), kind, file_hash, _emoji(name), warnings))
                except (ValueError, OSError, zipfile.BadZipFile, RuntimeError) as exc:
                    errors.append(f"{info.filename[:160]}: {str(exc)[:180]}")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("архив повреждён или не является ZIP") from exc
    if not assets:
        raise ValueError("не найдено ни одного подходящего стикера")
    canonical = hashlib.sha256("\n".join(f"{a.format}:{a.sha256}" for a in assets).encode()).hexdigest()
    return Inspection(tuple(assets), tuple(errors), tuple(duplicates), tuple(ignored), canonical)


def inspect_zip(archive_path: str | Path, staging: str | Path) -> Inspection:
    path = Path(archive_path)
    size = path.stat().st_size
    if size > MAX_ARCHIVE_BYTES:
        raise ValueError("архив превышает 32 MiB")
    return _inspect_zip_bytes(path.read_bytes(), Path(staging), source_name=path.name)


def inspect_single(path: str | Path, staging: str | Path) -> Inspection:
    source = Path(path)
    data = source.read_bytes()
    if len(data) > MAX_MEMBER_BYTES:
        raise ValueError("файл превышает 10 MiB")
    kind, warnings = validate_asset(source.name, data)
    suffix = source.suffix.casefold()
    if kind == "static":
        data, suffix, prep_warnings = _prepare_static_upload(source.name, data)
        warnings = warnings + prep_warnings
    digest = hashlib.sha256(data).hexdigest()
    root = Path(staging)
    if root.is_symlink():
        raise ValueError("небезопасный путь временного каталога")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("небезопасный путь временного каталога")
    os.chmod(root, 0o700)
    target = root / f"0000_{digest[:12]}{suffix}"
    if not target.exists():
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
    canonical = hashlib.sha256(f"{kind}:{digest}".encode()).hexdigest()
    return Inspection((Asset(source.name, str(target), kind, digest, _emoji(source.name), warnings),), (), (), (), canonical)


class StickerRepository:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def create_job(self, job: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        now = time.time()
        with transaction(self.db_path) as db:
            old = db.execute("SELECT * FROM sticker_jobs WHERE owner_id=? AND archive_sha256=?", (job["owner_id"], job["archive_sha256"])).fetchone()
            if old:
                return dict(old), False
            db.execute("""INSERT INTO sticker_jobs(job_id,owner_id,chat_id,source_message_id,archive_sha256,title,mode,
                target_name,status,staging_dir,manifest_json,total,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job["job_id"], job["owner_id"], job["chat_id"], job["source_message_id"], job["archive_sha256"],
                 job["title"], job.get("mode", "create"), job.get("target_name"), "staged", job["staging_dir"],
                 json.dumps(job["manifest"], ensure_ascii=False), len(job["manifest"]), now, now))
            return dict(db.execute("SELECT * FROM sticker_jobs WHERE job_id=?", (job["job_id"],)).fetchone()), True

    def get(self, job_id: str) -> dict[str, Any] | None:
        with reading(self.db_path) as db:
            row = db.execute("SELECT * FROM sticker_jobs WHERE job_id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def latest(self, owner_id: int, active_only: bool = False) -> dict[str, Any] | None:
        clause = "AND status IN ('staged','confirmed','uploading','cancel_requested')" if active_only else ""
        with reading(self.db_path) as db:
            row = db.execute(f"SELECT * FROM sticker_jobs WHERE owner_id=? {clause} ORDER BY updated_at DESC LIMIT 1", (owner_id,)).fetchone()
            return dict(row) if row else None

    def packs(self, owner_id: int) -> list[dict[str, Any]]:
        with reading(self.db_path) as db:
            return [dict(row) for row in db.execute("SELECT * FROM sticker_packs WHERE owner_id=? ORDER BY created_at DESC LIMIT 20", (owner_id,))]

    def update_pack_count(self, name: str, owner_id: int, count: int) -> None:
        with transaction(self.db_path) as db:
            db.execute("UPDATE sticker_packs SET item_count=?,updated_at=? WHERE name=? AND owner_id=?",
                       (count, time.time(), name, owner_id))

    def asset_hashes(self, owner_id: int, name: str) -> set[str]:
        with reading(self.db_path) as db:
            return {row[0] for row in db.execute("SELECT sha256 FROM sticker_assets WHERE owner_id=? AND pack_name=?", (owner_id, name))}

    def save_assets(self, owner_id: int, name: str, job_id: str, assets: list[dict[str, Any]], start: int = 0) -> None:
        now = time.time()
        with transaction(self.db_path) as db:
            db.executemany("INSERT OR IGNORE INTO sticker_assets(owner_id,pack_name,sha256,source_job_id,position,created_at) VALUES(?,?,?,?,?,?)",
                [(owner_id, name, asset["sha256"], job_id, start + index, now) for index, asset in enumerate(assets)])

    def confirm(self, job_id: str, owner_id: int, chat_id: int, status_message_id: int, *, split: bool) -> bool:
        with transaction(self.db_path) as db:
            changed = db.execute("""UPDATE sticker_jobs SET status='confirmed',status_message_id=?,split_confirmed=?,updated_at=?
                WHERE job_id=? AND owner_id=? AND chat_id=? AND status='staged'""",
                (status_message_id, int(split), time.time(), job_id, owner_id, chat_id)).rowcount
            return changed == 1

    def update(self, job_id: str, *, status: str | None = None, progress: int | None = None,
               errors: list[str] | None = None, names: list[str] | None = None,
               remote_base_count: int | None = None) -> None:
        fields, values = [], []
        if status is not None: fields.append("status=?"); values.append(status)
        if progress is not None: fields.append("progress=?"); values.append(progress)
        if errors is not None: fields.append("errors_json=?"); values.append(json.dumps(errors, ensure_ascii=False))
        if names is not None: fields.append("pack_names_json=?"); values.append(json.dumps(names))
        if remote_base_count is not None: fields.append("remote_base_count=?"); values.append(remote_base_count)
        fields.append("updated_at=?"); values.append(time.time()); values.append(job_id)
        with transaction(self.db_path) as db:
            db.execute(f"UPDATE sticker_jobs SET {','.join(fields)} WHERE job_id=?", values)

    def save_pack(self, *, name: str, title: str, owner_id: int, count: int) -> None:
        with transaction(self.db_path) as db:
            db.execute("""INSERT INTO sticker_packs(name,title,owner_id,url,item_count,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET item_count=excluded.item_count,updated_at=excluded.updated_at""",
                (name, title, owner_id, f"https://t.me/addstickers/{name}", count, time.time(), time.time()))

    def cancellation_requested(self, job_id: str) -> bool:
        with reading(self.db_path) as db:
            row = db.execute("SELECT status FROM sticker_jobs WHERE job_id=?", (job_id,)).fetchone()
            return bool(row and row[0] == "cancel_requested")


class StickerCancelled(Exception):
    pass


class StickerService:
    """Serialized Bot API writes; each acknowledged step is persisted for resume."""
    def __init__(self, db_path: str, staging_root: str | Path):
        self.repo = StickerRepository(db_path)
        self.staging_root = Path(staging_root)
        self._api_lock = asyncio.Lock()
        self._prepare_limit = asyncio.Semaphore(2)
        self.tasks: dict[str, asyncio.Task] = {}

    def purge_staging(self, now=None, job_id=None):
        """Erase completed upload bytes, and abandon expired staging after 24h.

        Only direct real children of our configured staging root may be removed.
        Telegram identifiers, hashes and job history remain available.
        """
        now=time.time() if now is None else now
        root=self.staging_root
        if root.is_symlink() or not root.is_dir():return 0
        resolved=root.resolve();removed=0
        with transaction(self.repo.db_path) as db:
            rows=db.execute('SELECT * FROM sticker_jobs'+(' WHERE job_id=?' if job_id else ''),(job_id,) if job_id else ()).fetchall()
            for row in rows:
                terminal=row['status'] in ('completed','cancelled','cancelled_partial')
                expired=row['status'] in ('staged','failed') and row['updated_at']<now-86400
                if not terminal and not expired:continue
                if row['staging_dir']:
                    stage=Path(row['staging_dir'])
                    if stage.is_symlink() or stage.parent.resolve()!=resolved or stage.resolve()==resolved:continue
                    if stage.exists():
                        if not stage.is_dir():continue
                        shutil.rmtree(stage);removed+=1
                manifest=json.loads(row['manifest_json'])
                manifest=[{k:v for k,v in asset.items() if k!='path'} for asset in manifest]
                db.execute('UPDATE sticker_jobs SET staging_dir=?,manifest_json=?,status=?,updated_at=? WHERE job_id=?',
                    ('',json.dumps(manifest,ensure_ascii=False),('cancelled_partial' if row['progress'] else 'cancelled') if expired else row['status'],now,row['job_id']))
        incoming=root/'incoming'
        if incoming.is_dir() and not incoming.is_symlink():
            for path in incoming.iterdir():
                if path.is_symlink() or path.stat().st_mtime>=now-86400:continue
                if path.is_dir():shutil.rmtree(path)
                elif path.is_file():path.unlink()
        self.tasks={key:task for key,task in self.tasks.items() if not task.done()}
        return removed

    async def prepare(self, archive_path: str | Path, *, owner_id: int, chat_id: int,
                      source_message_id: int, title: str, mode: str = "create", target_name: str | None = None) -> tuple[dict[str, Any], bool, Inspection]:
        return await self.prepare_many([archive_path], owner_id=owner_id, chat_id=chat_id,
            source_message_id=source_message_id, title=title, mode=mode, target_name=target_name)

    async def prepare_many(self, archive_paths: list[str | Path], *, owner_id: int, chat_id: int,
                           source_message_id: int, title: str, mode: str = "create",
                           target_name: str | None = None) -> tuple[dict[str, Any], bool, Inspection]:
        """Validate multiple user uploads as one deduplicated, resumable job."""
        if not archive_paths or len(archive_paths) > 10:
            raise ValueError("Можно объединить от 1 до 10 файлов за одну операцию")
        job_id = hashlib.sha256(f"{owner_id}:{chat_id}:{source_message_id}".encode()).hexdigest()[:32]
        stage = self.staging_root / (job_id + "_" + os.urandom(4).hex())
        try:
            async with self._prepare_limit:
                result = await asyncio.to_thread(self._inspect_many, archive_paths, stage, job_id)
        except Exception:
            if stage.exists() and not stage.is_symlink():
                await asyncio.to_thread(shutil.rmtree, stage)
            raise
        if mode == "add" and target_name:
            known = await asyncio.to_thread(self.repo.asset_hashes, owner_id, target_name)
            repeated = [asset.filename for asset in result.assets if asset.sha256 in known]
            remaining = tuple(asset for asset in result.assets if asset.sha256 not in known)
            if not remaining:
                if stage.exists() and not stage.is_symlink():
                    await asyncio.to_thread(shutil.rmtree, stage)
                raise ValueError("все стикеры из файла уже добавлены в выбранный пак")
            result = Inspection(remaining, result.errors, result.duplicates + tuple(repeated), result.ignored,
                                hashlib.sha256("\n".join(f"{a.format}:{a.sha256}" for a in remaining).encode()).hexdigest())
        archive_key = hashlib.sha256(f"{mode}:{target_name or ''}:{result.archive_sha256}".encode()).hexdigest()
        job, created = await asyncio.to_thread(self.repo.create_job, {
            "job_id": job_id, "owner_id": owner_id, "chat_id": chat_id,
            "source_message_id": source_message_id, "archive_sha256": archive_key,
            "title": title[:64].strip() or "Azella Stickers", "mode": mode, "target_name": target_name,
            "staging_dir": str(stage), "manifest": [asset.json() for asset in result.assets],
        })
        if not created and stage.exists() and not stage.is_symlink():
            await asyncio.to_thread(shutil.rmtree, stage)
        return job, created, result

    def _inspect_many(self, archive_paths: list[str | Path], stage: Path, job_id: str) -> Inspection:
        if stage.is_symlink():
            raise ValueError("небезопасный путь временного каталога")
        stage.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(stage, 0o700)
        assets: list[Asset] = []
        errors: list[str] = []
        duplicates: list[str] = []
        ignored: list[str] = []
        hashes: set[str] = set()
        total = 0
        for index, source in enumerate(archive_paths):
            path = Path(source)
            scratch = self.staging_root / "incoming" / f"{job_id}_{index}_{os.urandom(4).hex()}"
            inspect = inspect_zip if path.suffix.casefold() == ".zip" else inspect_single
            try:
                part = inspect(path, scratch)
                errors.extend(part.errors)
                duplicates.extend(part.duplicates)
                ignored.extend(part.ignored)
                for asset in part.assets:
                    if asset.sha256 in hashes:
                        duplicates.append(asset.filename)
                        continue
                    source_path = Path(asset.path)
                    total += source_path.stat().st_size
                    if total > MAX_TOTAL_BYTES:
                        raise ValueError("Общий размер подготовленных стикеров превышает 64 MiB")
                    suffix = source_path.suffix.casefold()
                    target = stage / f"{len(assets):04d}_{asset.sha256[:12]}{suffix}"
                    if target.exists() or target.is_symlink():
                        raise ValueError("временный файл уже существует; начни новую операцию")
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    with os.fdopen(fd, "wb") as output, source_path.open("rb") as input_file:
                        shutil.copyfileobj(input_file, output, 64 * 1024)
                    hashes.add(asset.sha256)
                    assets.append(Asset(asset.filename, str(target), asset.format, asset.sha256, asset.emoji, asset.warnings))
            finally:
                if scratch.exists() and not scratch.is_symlink():
                    shutil.rmtree(scratch)
        if not assets:
            raise ValueError("не найдено ни одного подходящего стикера")
        canonical = hashlib.sha256("\n".join(f"{a.format}:{a.sha256}" for a in assets).encode()).hexdigest()
        return Inspection(tuple(assets), tuple(errors), tuple(duplicates), tuple(ignored), canonical)

    def _name(self, title: str, username: str, job_id: str, part: int = 1) -> str:
        suffix = "_by_" + re.sub(r"[^A-Za-z0-9_]", "", username)
        marker = f"_{job_id[:7]}" + (f"_{part}" if part > 1 else "")
        base = re.sub(r"[^A-Za-z0-9]+", "_", unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()).strip("_")
        base = re.sub(r"_+", "_", base) or "Azella"
        prefix = (base[:64-len(suffix)-len(marker)].rstrip("_") or "A") + marker
        name = prefix + suffix
        if len(name) > 64 or "__" in name or not name[0].isalpha():
            raise ValueError("Не удалось сформировать допустимое имя набора Telegram")
        return name

    async def _retry(self, action, *, owner_id=None):
        from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
        for attempt in range(6):
            from azella.modules import enabled
            if not await asyncio.to_thread(enabled,'stickers',self.repo.db_path):raise ValueError('Sticker Manager выключен администратором')
            from azella.platform_access import background_allowed
            from azella.modules import configuration_path
            root,_=configuration_path(self.repo.db_path)
            if not await asyncio.to_thread(background_allowed,root,'stickers',owner_id):raise ValueError('Доступ к Sticker Manager приостановлен')
            try:
                return await action()
            except TelegramRetryAfter as exc:
                if attempt == 5: raise
                await asyncio.sleep(max(0.0, float(exc.retry_after)))
            except (TelegramNetworkError, TelegramServerError):
                if attempt == 5: raise
                await asyncio.sleep(min(2 ** attempt, 30))

    async def _progress(self, bot, job: dict[str, Any], amount: int, total: int, status: str):
        await asyncio.to_thread(self.repo.update, job["job_id"], status=status, progress=amount)
        ident = job.get("status_message_id")
        if ident and (amount == total or amount % 5 == 0 or amount == 1):
            try:
                await bot.edit_message_text(f"Загрузка стикеров: {amount}/{total}.", chat_id=job["chat_id"], message_id=ident)
            except Exception as exc:
                # UI progress is best effort; upload state is committed first.
                log.warning("Sticker progress update failed (%s)", type(exc).__name__)

    async def upload_job(self, bot, job_id: str):
        async with self._api_lock:
            job = await asyncio.to_thread(self.repo.get, job_id)
            if job and job["status"] == "cancel_requested":
                await asyncio.to_thread(self.repo.update, job_id, status="cancelled" if job["progress"] == 0 else "cancelled_partial")
                await asyncio.to_thread(self.purge_staging,job_id=job_id)
                return
            if not job or job["status"] not in ("confirmed", "uploading"):
                return
            try:
                me = await bot.get_me()
                username = (me.username or "").lstrip("@")
                if not username:
                    raise ValueError("У бота не задан username")
                assets = json.loads(job["manifest_json"])
                names = json.loads(job["pack_names_json"])
                if job["mode"] == "add":
                    await self._upload_add(bot, job, assets, job["target_name"])
                    names = [job["target_name"]]
                else:
                    parts = [assets[i:i+MAX_STICKERS_PER_SET] for i in range(0, len(assets), MAX_STICKERS_PER_SET)]
                    if len(parts) > 1 and not job["split_confirmed"]:
                        raise ValueError("Для разделения на несколько наборов требуется явное согласие")
                    for part_num, chunk in enumerate(parts, 1):
                        offset = sum(len(part) for part in parts[:part_num-1])
                        name = names[part_num-1] if len(names) >= part_num else self._name(job["title"], username, job_id, part_num)
                        names = names[:part_num-1] + [name]
                        await asyncio.to_thread(self.repo.update, job_id, names=names, status="uploading")
                        await self._upload_create_part(bot, job, chunk, name, offset, part_num)
                        await asyncio.to_thread(self.repo.save_pack, name=name, title=job["title"], owner_id=job["owner_id"], count=len(chunk))
                    names = json.loads((await asyncio.to_thread(self.repo.get, job_id))["pack_names_json"])
                await asyncio.to_thread(self.repo.update, job_id, status="completed", progress=len(assets), names=names)
                latest = await asyncio.to_thread(self.repo.get, job_id)
                links = "\n".join(f"https://t.me/addstickers/{name}" for name in names)
                try:
                    await bot.edit_message_text(f"Готово: {len(assets)} стикеров.\n{links}", chat_id=job["chat_id"], message_id=job["status_message_id"])
                except Exception:
                    await bot.send_message(job["chat_id"], f"Готово: {len(assets)} стикеров.\n{links}")
            except asyncio.CancelledError:
                await asyncio.to_thread(self.repo.update, job_id, status="cancelled_partial")
                raise
            except StickerCancelled:
                latest = await asyncio.to_thread(self.repo.get, job_id)
                await asyncio.to_thread(self.repo.update, job_id, status="cancelled" if latest and latest["progress"] == 0 else "cancelled_partial")
            except Exception as exc:
                _log_sticker_failure("Sticker job failed", exc)
                latest = await asyncio.to_thread(self.repo.get, job_id)
                errors = json.loads(latest["errors_json"]) if latest else []
                errors.append(type(exc).__name__)
                await asyncio.to_thread(self.repo.update, job_id, status="failed", errors=errors[-20:])
                if latest and latest.get("status_message_id"):
                    try:
                        await bot.edit_message_text("Загрузка остановилась на ошибке Telegram. Прогресс сохранён; /stickers_status покажет состояние.", chat_id=job["chat_id"], message_id=job["status_message_id"])
                    except Exception: pass
            finally:
                await asyncio.to_thread(self.purge_staging,job_id=job_id)

    async def _input(self, asset: dict[str, Any]):
        from aiogram.types import FSInputFile, InputSticker
        path = Path(asset["path"])
        original = Path(asset["filename"])
        # Preparation may transcode a PNG to WebP to meet Telegram's byte cap.
        # The multipart filename must describe the bytes actually uploaded.
        filename = original.stem + (path.suffix or original.suffix)
        return InputSticker(sticker=FSInputFile(path, filename=filename), format=asset["format"], emoji_list=[asset["emoji"]])

    async def _remote_set(self, bot, name: str):
        try:
            return await bot.get_sticker_set(name)
        except __import__("aiogram.exceptions", fromlist=["TelegramBadRequest"]).TelegramBadRequest as exc:
            description = _telegram_description(exc).casefold()
            compact = re.sub(r"[^a-z]", "", description)
            if "stickersetinvalid" in compact or "stickersetnotfound" in compact:
                return None
            raise

    async def _upload_create_part(self, bot, job, assets, name, offset, part_num):
        if await asyncio.to_thread(self.repo.cancellation_requested, job["job_id"]): raise StickerCancelled
        remote = await self._remote_set(bot, name)
        desired = min(len(assets), CREATE_BATCH)
        if remote is None:
            try:
                inputs = [await self._input(a) for a in assets[:CREATE_BATCH]]
                await self._retry(lambda: bot.create_new_sticker_set(user_id=job["owner_id"], name=name,
                    title=(job["title"] if part_num == 1 else f"{job['title']} ({part_num})")[:64],
                    stickers=inputs, sticker_type="regular"),owner_id=job["owner_id"])
            except Exception:
                # A timeout can happen after Telegram created the set. Reconcile before retry.
                remote = await self._remote_set(bot, name)
                if remote is None:
                    raise
        remote = remote or await self._remote_set(bot, name)
        if remote is None:
            raise RuntimeError("Sticker set creation not confirmed")
        count = len(remote.stickers)
        if count > len(assets):
            raise ValueError("Удалённый набор содержит больше стикеров, чем подтверждённый импорт")
        if count < desired:
            raise RuntimeError("Telegram создал набор, но число начальных стикеров не совпало")
        await asyncio.to_thread(self.repo.save_assets, job["owner_id"], name, job["job_id"], assets[:count], 0)
        await asyncio.to_thread(self.repo.save_pack, name=name, title=job["title"], owner_id=job["owner_id"], count=count)
        await self._progress(bot, job, min(offset + count, job["total"]), job["total"], "uploading")
        for index in range(count, len(assets)):
            if await asyncio.to_thread(self.repo.cancellation_requested, job["job_id"]): raise StickerCancelled
            asset = assets[index]
            try:
                    sticker_input = await self._input(asset)
                    await self._retry(lambda: bot.add_sticker_to_set(user_id=job["owner_id"], name=name, sticker=sticker_input),owner_id=job["owner_id"])
            except Exception:
                remote = await self._remote_set(bot, name)
                if remote is None or len(remote.stickers) < index + 1:
                    raise
            count = index + 1
            await asyncio.to_thread(self.repo.save_assets, job["owner_id"], name, job["job_id"], [asset], index)
            await asyncio.to_thread(self.repo.save_pack, name=name, title=job["title"], owner_id=job["owner_id"], count=count)
            progress = offset + count
            await self._progress(bot, job, min(progress, job["total"]), job["total"], "uploading")
        await asyncio.to_thread(self.repo.save_pack, name=name, title=job["title"], owner_id=job["owner_id"], count=len(assets))

    async def _upload_add(self, bot, job, assets, name):
        saved = next((p for p in await asyncio.to_thread(self.repo.packs, job["owner_id"]) if p["name"] == name), None)
        if not saved:
            raise ValueError("Можно добавлять стикеры только в пак, созданный Azella")
        remote = await self._remote_set(bot, name)
        if remote is None:
            raise ValueError("Telegram не нашёл этот стикерпак")
        if len(remote.stickers) + len(assets) > MAX_STICKERS_PER_SET:
            raise ValueError("В наборе недостаточно места; сначала создайте отдельный пак")
        base = job.get("remote_base_count")
        if base is None:
            base = len(remote.stickers)
            await asyncio.to_thread(self.repo.update, job["job_id"], status="uploading", remote_base_count=base)
        count = len(remote.stickers)
        if count < base or count > base + len(assets):
            raise ValueError("Состояние набора изменилось независимо; автоматическое продолжение остановлено")
        completed = max(int(job["progress"]), count - base)
        await asyncio.to_thread(self.repo.save_assets, job["owner_id"], name, job["job_id"], assets[:completed], base)
        for index in range(completed, len(assets)):
            if await asyncio.to_thread(self.repo.cancellation_requested, job["job_id"]): raise StickerCancelled
            asset = assets[index]
            try:
                sticker_input = await self._input(asset)
                await self._retry(lambda: bot.add_sticker_to_set(user_id=job["owner_id"], name=name, sticker=sticker_input),owner_id=job["owner_id"])
            except Exception:
                remote = await self._remote_set(bot, name)
                if remote is None or len(remote.stickers) < count + index + 1:
                    raise
            await asyncio.to_thread(self.repo.save_assets, job["owner_id"], name, job["job_id"], [asset], base+index)
            await self._progress(bot, job, index+1, len(assets), "uploading")
        remote = await self._remote_set(bot, name)
        await asyncio.to_thread(self.repo.save_pack, name=name, title=saved["title"], owner_id=job["owner_id"], count=len(remote.stickers) if remote else count+len(assets))

    async def resume(self, bot):
        def pending_jobs():
            with reading(self.repo.db_path) as db:
                return [dict(row) for row in db.execute("SELECT job_id FROM sticker_jobs WHERE status IN ('confirmed','uploading')")]
        rows = await asyncio.to_thread(pending_jobs)
        for row in rows:
            task = asyncio.create_task(self.upload_job(bot, row["job_id"]), name=f"sticker-upload-{row['job_id'][:8]}")
            self.tasks[row["job_id"]] = task
        return list(self.tasks.values())

    def start(self, bot, job_id):
        task = self.tasks.get(job_id)
        if task and not task.done():
            return task
        task = asyncio.create_task(self.upload_job(bot, job_id), name=f"sticker-upload-{job_id[:8]}")
        self.tasks[job_id] = task
        return task

    async def verified_packs(self, bot, owner_id: int):
        packs = await asyncio.to_thread(self.repo.packs, owner_id)
        result = []
        for pack in packs:
            remote = await self._remote_set(bot, pack["name"])
            if remote is not None:
                pack["item_count"] = len(remote.stickers)
                await asyncio.to_thread(self.repo.update_pack_count, pack["name"], owner_id, pack["item_count"])
            result.append(pack)
        return result

    async def cancel(self, job_id: str, owner_id: int) -> bool:
        job = await asyncio.to_thread(self.repo.get, job_id)
        if not job or job["owner_id"] != owner_id or job["status"] not in ("staged", "confirmed", "uploading", "failed"):
            return False
        task = self.tasks.get(job_id)
        if task and not task.done():
            await asyncio.to_thread(self.repo.update, job_id, status="cancel_requested")
        else:
            await asyncio.to_thread(self.repo.update, job_id, status="cancelled" if job["progress"] == 0 else "cancelled_partial")
            await asyncio.to_thread(self.purge_staging,job_id=job_id)
        return True
