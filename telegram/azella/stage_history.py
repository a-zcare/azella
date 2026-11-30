"""Offline Telegram Desktop staging. Never extracts the source ZIP or writes SQLite."""
import argparse
import json
import os
from collections import Counter
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from azella.desktop_parser import MEDIA_HEADER, text_of
from azella.import_history import TOPICS, extract, read_export

MAX_IMAGE_BYTES = 15_000_000
MAX_STAGED_PHOTOS = 2_000
MAX_STAGED_PHOTO_BYTES = 256_000_000
_MAGIC = {
    ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".webp": (b"RIFF",),
}


def _valid_image(name, data):
    suffix = Path(name).suffix.casefold()
    if suffix not in _MAGIC or not data or len(data) > MAX_IMAGE_BYTES:
        return False
    if not any(data.startswith(prefix) for prefix in _MAGIC[suffix]):
        return False
    return suffix != ".webp" or (len(data) >= 12 and data[8:12] == b"WEBP")


def safe_photo(export_root, photo):
    if not isinstance(photo, str) or not photo or "\\" in photo:
        return None
    relative = PurePosixPath(photo)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    root = Path(export_root).resolve()
    source = (root / Path(*relative.parts)).resolve()
    if not source.is_relative_to(root) or not source.is_file():
        return None
    if source.suffix.casefold() not in _MAGIC or source.stat().st_size > MAX_IMAGE_BYTES:
        return None
    try:
        with source.open("rb") as stream:
            header = stream.read(12)
    except OSError:
        return None
    return source if _valid_image(source.name, header) else None


def _archive_photo(archive, photo):
    if not isinstance(photo, str) or not photo or "\\" in photo:
        return None
    relative = PurePosixPath(photo)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    matches = [i for i in archive.infolist()
               if not i.is_dir() and (i.filename == photo or i.filename.endswith("/" + photo))]
    if len(matches) != 1:
        return None
    info = matches[0]
    if info.file_size > MAX_IMAGE_BYTES or Path(info.filename).suffix.casefold() not in _MAGIC:
        return None
    with archive.open(info) as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if not _valid_image(info.filename, data):
        return None
    return info, data


def _messages_and_photos(export_path):
    path = Path(export_path)
    if path.suffix.casefold() != ".zip":
        return read_export(path), None
    try:
        archive = ZipFile(path)
        return read_export(path), archive
    except (BadZipFile, OSError):
        raise ValueError("Invalid or unreadable Telegram Desktop ZIP archive")


def _skip_reason(message, category):
    text = text_of(message).strip()
    if not text:
        return "missing_text"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if category == "recipe":
        from azella.desktop_parser import _section_heading
        if not lines or len(lines[0]) > 250:
            return "missing_or_invalid_title"
        if not any(_section_heading(line) == "ingredients" for line in lines[1:]):
            return "ingredients_section_missing"
        return "ingredients_section_empty"
    if category == "media":
        return "invalid_media_title_or_year" if not MEDIA_HEADER.fullmatch(lines[0]) else "invalid_media_record"
    if category == "book":
        return "missing_book_author_or_title"
    if category == "place":
        return "missing_safe_map_link_or_title"
    return "unmapped_topic_or_service_message"


def stage(export_path, output_dir, *, copy_photos=True, topics=None):
    """Create a new, owner-controlled preview directory; existing output is never overwritten."""
    export_path = Path(export_path)
    output_dir = Path(output_dir)
    if output_dir.resolve().is_relative_to(export_path.parent.resolve()):
        raise ValueError("Staging output must be outside the Telegram export folder")
    data, archive = _messages_and_photos(export_path)
    entries = []
    record_report = []
    stats = Counter()
    seen = {}
    copied_photos = []
    staged_photo_bytes = 0
    try:
        for message in data["messages"]:
            stats["scanned"] += 1
            payload = extract(message, topics)
            if not payload:
                stats["skipped"] += 1
                category = (topics or TOPICS).get(message.get("message_thread_id") or message.get("reply_to_message_id"))
                reason = _skip_reason(message, category)
                stats["skip_reason:" + reason] += 1
                record_report.append({"message_id": message.get("id"), "status": "skipped", "reason": reason})
                continue
            stats["recognized"] += 1
            category = payload["category"]
            title = str(payload.get("title", "")).strip()
            key = (category, title.casefold(), str(payload.get("year", "")),
                   str(payload.get("author", "")).casefold())
            if key in seen:
                stats["duplicate_candidates"] += 1
                stats["skipped"] += 1
                record_report.append({"message_id": message.get("id"), "status": "duplicate_candidate",
                                      "candidate_of_message_id": seen[key], "automatic_merge": False})
                continue
            seen[key] = message.get("id")
            payload = dict(payload)
            payload["source_message_id"] = message["id"]
            reply = message.get("reply_to_message_id")
            payload["source_topic_id"] = message.get("message_thread_id") or (reply if reply in (topics or TOPICS) else None)
            payload["source_text"] = text_of(message)
            photo = message.get("photo")
            photo_data = None
            photo_name = None
            if photo:
                if archive is not None:
                    found = _archive_photo(archive, photo)
                    if found:
                        info, photo_data = found
                        photo_name = Path(info.filename).name
                else:
                    source = safe_photo(export_path.parent, photo)
                    if source:
                        photo_data = source.read_bytes()
                        photo_name = source.name
                if photo_data is not None:
                    staged_photo_bytes += len(photo_data)
                    if stats["photos_found"] >= MAX_STAGED_PHOTOS or staged_photo_bytes > MAX_STAGED_PHOTO_BYTES:
                        raise ValueError("Staged photo count or total byte limit exceeded")
                    stats["photos_found"] += 1
                    if copy_photos:
                        suffix = Path(photo_name).suffix.casefold()
                        target_name = f"{message['id']}{suffix}"
                        payload["local_image"] = str((output_dir / "photos" / target_name).resolve())
                        copied_photos.append((target_name, photo_data))
                    payload["source_photo_name"] = photo_name
                else:
                    stats["photos_invalid_or_missing"] += 1
                    record_report.append({"message_id": message.get("id"), "status": "photo_unverified"})
            else:
                stats["messages_without_photo"] += 1
            if category == "movie" and payload.get("classification_pending"):
                stats["media_needing_classification"] += 1
            if category == "recipe":
                stats["recipes"] += 1
            elif category == "book":
                stats["books"] += 1
            elif category == "place":
                stats["places"] += 1
            record_report.append({"message_id": message.get("id"), "status": "staged", "category": category,
                                  "photo": "verified" if photo_data else ("missing" if not photo else "unverified")})
            entries.append(payload)
        stats["staged"] = len(entries)
    finally:
        if archive is not None:
            archive.close()

    # Create a fresh staging area; never clobber an earlier preview or its media.
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(mode=0o700, exist_ok=False)
    # Telegram exports can contain private group messages and media. Keep every
    # staged artifact owner-readable only, regardless of the user's umask.
    output_dir.chmod(0o700)
    if copy_photos and copied_photos:
        photo_dir = output_dir / "photos"
        photo_dir.mkdir(mode=0o700)
        for name, data in copied_photos:
            fd = os.open(photo_dir / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
    for name, content in (
        ("catalog_preview.json", json.dumps(entries, ensure_ascii=False, indent=2)),
        ("record_report.json", json.dumps(record_report, ensure_ascii=False, indent=2)),
        ("report.json", json.dumps(dict(stats), ensure_ascii=False, indent=2)),
    ):
        fd = os.open(output_dir / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
    return dict(stats)


def main():
    p = argparse.ArgumentParser(description="Stage Telegram export locally without database writes")
    p.add_argument("export", type=Path)
    p.add_argument("--output", type=Path, default=Path("data/import_staging"))
    p.add_argument("--without-photos", action="store_true", help="Preview metadata only")
    args = p.parse_args()
    print(json.dumps(stage(args.export, args.output, copy_photos=not args.without_photos), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
