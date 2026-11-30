"""Offline import of human-reviewed Telegram Desktop staging previews."""
import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import shutil
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from azella_core.catalog_storage import is_duplicate as catalog_is_duplicate
from azella.desktop_parser import extract_desktop

TOPICS = {3: "media", 10: "place", 12: "book", 23: "recipe"}
MAX_EXPORT_JSON = 25_000_000


def read_export(export_path):
    """Read a bounded Telegram Desktop JSON document, including ZIP, without extraction."""
    path = Path(export_path)
    if path.suffix.casefold() != ".zip":
        if path.stat().st_size > MAX_EXPORT_JSON:
            raise ValueError("Telegram Desktop export is too large")
        raw = path.read_bytes()
    else:
        try:
            with ZipFile(path) as archive:
                candidates = [info for info in archive.infolist()
                              if PurePosixPath(info.filename).name.casefold() == "result.json"]
                if len(candidates) != 1 or candidates[0].file_size > MAX_EXPORT_JSON:
                    raise ValueError("Archive must contain one bounded result.json")
                with archive.open(candidates[0]) as stream:
                    raw = stream.read(MAX_EXPORT_JSON + 1)
        except BadZipFile as exc:
            raise ValueError("Invalid Telegram Desktop ZIP archive") from exc
    if len(raw) > MAX_EXPORT_JSON:
        raise ValueError("Telegram Desktop export is too large")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError("Expected Telegram Desktop JSON export with messages array")
    if len(data["messages"]) > 100_000:
        raise ValueError("Telegram Desktop export contains too many messages")
    return data


def extract(message, topics=None):
    topics = topics or TOPICS
    if not isinstance(message, dict) or not isinstance(message.get("id"), int):
        return None
    thread = message.get("message_thread_id")
    if thread is None:
        reply = message.get("reply_to_message_id")
        thread = reply if reply in topics else None
    category = topics.get(thread)
    if not category:
        return None
    return extract_desktop(message, category)


def _reviewed_rows(path):
    if path.suffix.casefold() != ".json" or path.stat().st_size > MAX_EXPORT_JSON:
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, list):
        return None
    allowed = {"recipe", "movie", "series", "book", "place"}
    if any(not isinstance(row, dict) or type(row.get("source_message_id")) is not int
           or row.get("category") not in allowed or not isinstance(row.get("title"), str)
           for row in parsed):
        raise ValueError("Invalid staged catalog preview")
    return parsed


def _safe_local_image(payload, preview_path):
    value = payload.get("local_image")
    if value is None:
        return True
    try:
        image = Path(value).resolve(strict=True)
        # Stage layout is <output>/catalog_preview.json and <output>/photos/*.
        if not image.is_file() or not image.is_relative_to(preview_path.parent.resolve() / "photos"):
            return False
        if image.stat().st_size > 15_000_000:
            return False
        extension = image.suffix.casefold()
        magic = {".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
                 ".png": b"\x89PNG\r\n\x1a\n", ".webp": b"RIFF"}.get(extension)
        if magic is None:
            return False
        with image.open("rb") as stream:
            header = stream.read(12)
        return header.startswith(magic) and (extension != ".webp" or header[8:12] == b"WEBP")
    except (OSError, RuntimeError, TypeError):
        return False


def _durable_image(payload, preview_path, media_dir, chat_id, message_id):
    """Copy one reviewed stage image into an explicit existing media root, without overwrite."""
    source = Path(payload["local_image"]).resolve(strict=True)
    if not _safe_local_image(payload, preview_path):
        raise ValueError("A staged image is missing or outside the staging photos directory")
    root = Path(media_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Media directory must already exist")
    import_dir = root / "desktop-import"
    if import_dir.exists():
        if import_dir.is_symlink() or not import_dir.is_dir():
            raise ValueError("Unsafe media import directory")
    else:
        import_dir.mkdir(mode=0o700)
    target = import_dir / f"{chat_id}_{message_id}{source.suffix.casefold()}"
    if target.exists():
        if target.is_symlink() or not target.is_file() or target.stat().st_size != source.stat().st_size:
            raise ValueError("Media destination already exists with conflicting content")
        if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(target.read_bytes()).digest():
            raise ValueError("Media destination already exists with conflicting content")
    else:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with source.open("rb") as input_stream, os.fdopen(fd, "wb") as output_stream:
            shutil.copyfileobj(input_stream, output_stream)
    return str(target.resolve(strict=True))


async def import_export(db_path, export_path, chat_id, *, dry_run=True, topics=None, media_dir=None, submitter_id=0):
    """Preview an export or apply a reviewed stage JSON in one atomic transaction.

    A direct ZIP/JSON export is never applied. Call stage_history first, inspect its
    preview and report, then explicitly pass catalog_preview.json with dry_run=False.
    """
    if type(chat_id) is not int or chat_id >= 0:
        raise ValueError("Specify the negative numeric Telegram supergroup chat ID")
    if type(submitter_id) is not int or submitter_id < 0:
        raise ValueError("Specify a non-negative importer user ID")
    source = Path(export_path)
    staged_rows = _reviewed_rows(source)
    if not dry_run and staged_rows is None:
        raise ValueError("Apply requires a reviewed staging catalog_preview.json")
    rows = staged_rows if staged_rows is not None else read_export(source)["messages"]
    if staged_rows is not None and not all(_safe_local_image(row, source) for row in staged_rows):
        raise ValueError("A staged image is missing or outside the staging photos directory")

    database = Path(db_path)
    if not database.is_file():
        raise ValueError("Catalog database must already exist; refusing to create it")
    db = sqlite3.connect(database, timeout=30)
    db.row_factory = sqlite3.Row
    report = {"scanned": 0, "recognized": 0, "queued": 0, "duplicates": 0, "skipped": 0}
    seen_in_export = set()
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"items", "submissions", "imported_sources"} <= tables:
            raise ValueError("Existing catalog schema is incomplete")
        db.execute("BEGIN IMMEDIATE")
        for message in rows:
            report["scanned"] += 1
            payload = dict(message) if staged_rows is not None else extract(message, topics)
            if not payload:
                report["skipped"] += 1
                continue
            report["recognized"] += 1
            message_id = payload["source_message_id"] if staged_rows is not None else message["id"]
            payload["source_chat_id"] = chat_id
            payload["source_message_id"] = message_id
            if staged_rows is None:
                from azella.desktop_parser import text_of
                payload["source_text"] = text_of(message)
                payload["source_topic_id"] = message.get("message_thread_id") or message.get("reply_to_message_id")
            exists = db.execute(
                "SELECT 1 FROM imported_sources WHERE chat_id=? AND message_id=?", (chat_id, message_id)
            ).fetchone()
            exists = exists or db.execute(
                "SELECT 1 FROM submissions WHERE source_chat_id=? AND source_message_id=?",
                (chat_id, message_id),
            ).fetchone()
            key = (chat_id,message_id)
            if exists or key in seen_in_export or catalog_is_duplicate(db, payload["category"], payload):
                report["duplicates"] += 1
                continue
            seen_in_export.add(key)
            if not dry_run:
                if payload.get("local_image"):
                    if media_dir is None:
                        raise ValueError("Applying staged photos requires an explicit media directory")
                    payload["local_image"] = _durable_image(payload, source, media_dir, chat_id, message_id)
                topic_id = payload.get("source_topic_id")
                topic_id = topic_id if type(topic_id) is int and topic_id > 0 else 0
                db.execute(
                    "INSERT INTO submissions(user_id,category,payload,source_chat_id,source_message_id,topic_id,status) "
                    "VALUES(?,?,?,?,?,?, 'pending')",
                    (submitter_id, payload["category"], json.dumps(payload, ensure_ascii=False), chat_id, message_id, topic_id),
                )
            report["queued"] += 1
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return report


def main():
    parser = argparse.ArgumentParser(description="Safe Telegram Desktop staging/import helper")
    parser.add_argument("export", type=Path)
    parser.add_argument("--database", type=Path, default=Path("data/azella.sqlite3"))
    parser.add_argument("--chat-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="Apply an already reviewed catalog_preview.json")
    parser.add_argument("--media-directory", type=Path, help="Existing configured media directory required when applying staged photos")
    args = parser.parse_args()
    if args.apply:
        reviewed = _reviewed_rows(args.export)
        if reviewed is None:
            raise SystemExit("Apply requires a reviewed staged catalog_preview.json")
        if type(args.chat_id) is not int or args.chat_id >= 0:
            raise SystemExit("Specify the negative numeric Telegram supergroup chat ID")
        if not all(_safe_local_image(row, args.export) for row in reviewed):
            raise SystemExit("A staged image is missing or outside the staging photos directory")
        if args.media_directory is None and any(row.get("local_image") for row in reviewed):
            raise SystemExit("--media-directory is required when applying staged photos")
        if not args.database.is_file():
            raise SystemExit("Database does not exist; refusing to create one during import")
        from datetime import datetime, timezone
        from azella.backup import backup
        backup_path = args.database.with_name(args.database.name + ".backup-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        manifest = backup(args.database, backup_path)
        print(json.dumps({"backup": backup_path.name, "integrity": manifest["integrity"]}, ensure_ascii=False))
    result = asyncio.run(import_export(args.database, args.export, args.chat_id, dry_run=not args.apply,
                                       media_dir=args.media_directory))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
