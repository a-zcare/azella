"""Read-only JSON/CSV catalog import preview.

The module deliberately produces a review manifest only. It never writes to the
catalogue or submits Telegram messages; an operator must review and separately
approve each prepared record before using a trusted import/moderation path.
"""
from __future__ import annotations

import csv
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from azella_core.catalog import duplicate, normalize

MAX_INPUT_BYTES = 10_000_000
MAX_RECORDS = 5_000
MAX_FIELD_CHARS = 20_000
CATEGORIES = {"movie", "series", "book", "place", "recipe"}
FIELDS = {
    "category", "title", "original_title", "year", "genres", "genre", "director",
    "runtime", "seasons", "status", "rating", "description", "author", "country",
    "city", "address", "location_text", "type", "sights", "best_time", "price",
    "website", "map_url", "image_url", "source", "source_url", "tags",
    "ingredients", "ingredients_text", "steps", "servings", "preparation_minutes", "meal",
}


class BulkImportError(ValueError):
    """Input file cannot be safely previewed."""


def _read(path: str | Path) -> tuple[list[dict], str]:
    source = Path(path)
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise BulkImportError("Cannot read input file") from exc
    if not raw or len(raw) > MAX_INPUT_BYTES:
        raise BulkImportError("Input file is empty or exceeds the size limit")
    digest = hashlib.sha256(raw).hexdigest()
    suffix = source.suffix.casefold()
    try:
        if suffix == ".json":
            value = json.loads(raw.decode("utf-8-sig"))
            rows = value.get("records") if isinstance(value, dict) else value
            if not isinstance(rows, list):
                raise BulkImportError("JSON must be an array or an object with a records array")
        elif suffix == ".csv":
            text = raw.decode("utf-8-sig")
            rows = list(csv.DictReader(text.splitlines()))
            if not rows or not rows[0]:
                raise BulkImportError("CSV must contain a header and at least one record")
        else:
            raise BulkImportError("Use a .json or .csv input file")
    except (UnicodeError, json.JSONDecodeError, csv.Error) as exc:
        raise BulkImportError("Input is not valid UTF-8 JSON/CSV") from exc
    if not 1 <= len(rows) <= MAX_RECORDS:
        raise BulkImportError("Record count is outside the allowed limit")
    if any(not isinstance(row, dict) for row in rows):
        raise BulkImportError("Every record must be an object")
    return rows, digest


def _cell(value):
    if isinstance(value, str):
        value = value.strip()
        if len(value) > MAX_FIELD_CHARS:
            raise BulkImportError("A field exceeds the size limit")
        if value.startswith("[") or value.startswith("{"):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
    return value


def _prepare(row: dict) -> tuple[str, dict, list[str]]:
    raw = {str(k).strip(): _cell(v) for k, v in row.items() if k is not None}
    category = raw.get("category")
    if not isinstance(category, str) or category.strip().casefold() not in CATEGORIES:
        raise BulkImportError("Unsupported or missing category")
    category = category.strip().casefold()
    payload = {key: value for key, value in raw.items() if key in FIELDS and key != "category"}
    if "genre" in payload and "genres" not in payload:
        payload["genres"] = payload.pop("genre")
    if raw.get("local_image"):
        raise BulkImportError("Local media paths need a separately verified media-root mapping")

    def validate_url(field, value):
        if not isinstance(value, str) or len(value) > 2048:
            raise BulkImportError("Invalid URL field: " + field)
        try:
            parsed = urlsplit(value)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError
            hostname = parsed.hostname.casefold().rstrip(".")
            try:
                address = ipaddress.ip_address(hostname)
            except ValueError:
                address = None
            if ((address is not None and not address.is_global)
                    or hostname in {"localhost", "localhost.localdomain"}
                    or hostname.endswith((".localhost", ".local", ".internal", ".lan"))):
                raise ValueError
        except ValueError as exc:
            raise BulkImportError("Only public-looking HTTPS URLs are accepted for " + field) from exc

    for field in ("image_url", "website", "map_url", "source_url"):
        value = payload.get(field)
        if value:
            validate_url(field, value)
    source = payload.get("source")
    if isinstance(source, str) and source.casefold().startswith(("http://", "https://")):
        validate_url("source", source)
    if "source_url" in payload and "source" not in payload:
        payload["source"] = payload.pop("source_url")
    payload = normalize(category, payload)
    warnings = []
    if category in {"movie", "series"} and not payload.get("year"):
        warnings.append("missing_year: moderation will require a verified year")
    if category == "book" and not payload.get("author"):
        warnings.append("missing_author: verify before approval")
    if category == "place" and not (payload.get("source") or payload.get("map_url") or payload.get("website")):
        warnings.append("missing_source: add a verifiable source before approval")
    if category == "recipe" and not payload.get("source"):
        warnings.append("missing_source: add a verifiable source before approval")
    if payload.get("image_url"):
        warnings.append("image_not_downloaded: confirm permission and review manually")
    return category, payload, warnings


def preview_catalog_batch(database: str | Path, input_path: str | Path) -> dict:
    """Validate a JSON/CSV batch and compare against a read-only catalog snapshot."""
    rows, source_sha256 = _read(input_path)
    db_path = Path(database).resolve(strict=True)
    if not db_path.is_file():
        raise BulkImportError("Database path must be an existing file")
    try:
        db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            existing = []
            for row in db.execute("SELECT id,category,title,payload FROM items ORDER BY id"):
                payload = json.loads(row["payload"])
                payload.update(category=row["category"], title=row["title"])
                existing.append((int(row["id"]), payload))
            for row in db.execute("SELECT category,payload FROM submissions WHERE status IN ('pending','review','publishing')"):
                payload = json.loads(row["payload"])
                payload["category"] = row["category"]
                existing.append((None, payload))
        finally:
            db.close()
    except (sqlite3.Error, json.JSONDecodeError, KeyError) as exc:
        raise BulkImportError("Cannot safely inspect catalogue database") from exc

    result = []
    prepared = list(existing)
    for index, raw in enumerate(rows, 1):
        entry = {"row": index, "status": "invalid", "issues": [], "payload": None, "duplicate_of": None}
        try:
            category, payload, warnings = _prepare(raw)
            match = next(((ident, item) for ident, item in prepared if duplicate(payload, item)), None)
            entry["payload"] = payload
            entry["issues"] = warnings
            if match:
                entry["status"] = "duplicate"
                entry["duplicate_of"] = match[0]
            else:
                entry["status"] = "review"
                prepared.append((None, payload))
        except (BulkImportError, TypeError, ValueError, KeyError) as exc:
            entry["issues"] = [str(exc)]
        result.append(entry)
    return {
        "format": "azella-catalog-import-preview-v1",
        "input_sha256": source_sha256,
        "scanned": len(result),
        "review": sum(row["status"] == "review" for row in result),
        "duplicates": sum(row["status"] == "duplicate" for row in result),
        "invalid": sum(row["status"] == "invalid" for row in result),
        "database_unchanged": True,
        "requires_explicit_human_approval": True,
        "records": result,
    }


def write_preview(path: str | Path, report: dict) -> str:
    """Create a private, non-overwriting preview file; never replace prior output."""
    output = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(output, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except BaseException:
        # Keep partial evidence for manual review; do not unlink operator files.
        raise
    return str(output)


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = preview_catalog_batch(args.database, args.input)
        write_preview(args.output, report)
    except (BulkImportError, OSError) as exc:
        parser.exit(1, f"Preview failed: {exc}\n")
    print(json.dumps({k: report[k] for k in ("scanned", "review", "duplicates", "invalid", "input_sha256", "database_unchanged")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
