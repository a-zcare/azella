"""Read-only, redacted catalog review and dry-run normalization plan.

This module intentionally has no apply operation. Reports identify rows by ID and
field names only; raw titles, source URLs and payload contents are never emitted.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from azella_core.catalog import duplicate, normalize
from azella_core.search import fold

_REQUIRED = {
    "recipe": ("ingredients",), "movie": ("year",), "series": ("year",),
    "book": ("author",), "place": ("map_url",),
}
_TEXT_FIELDS = {
    "recipe": ("title", "description", "ingredients", "steps", "source", "tags"),
    "movie": ("title", "year", "genres", "description"),
    "series": ("title", "year", "genres", "description"),
    "book": ("title", "author", "genres", "description"),
    "place": ("title", "map_url", "country", "city", "description"),
}
_IMAGE_FIELDS = ("local_image", "file_id", "image_url")
_SOURCE_FIELDS = ("source", "source_url", "website", "map_url")


def _present(value):
    if isinstance(value, (list, dict)):
        return bool(value)
    return bool(str(value or "").strip())


def _valid_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in ("https", "http") and bool(parsed.hostname) and not parsed.username and not parsed.password
    except ValueError:
        return False


def audit_catalog(database: str | Path, *, media_dir: str | Path | None = None) -> dict:
    """Inspect a catalog in a read-only SQLite snapshot and return redacted findings."""
    path = Path(database).resolve(strict=True)
    if not path.is_file():
        raise ValueError("Database must be a regular file")
    media_root = Path(media_dir).resolve(strict=True) if media_dir else None
    if media_root is not None and not media_root.is_dir():
        raise ValueError("Media root must be a directory")
    uri = path.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=10) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "items" not in tables:
            raise ValueError("Catalog table is missing")
        rows = db.execute("SELECT id,category,title,payload FROM items ORDER BY id").fetchall()
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        fk = db.execute("PRAGMA foreign_key_check").fetchall()
        source_counts = {}
        for table in ("imported_sources", "publications", "publication_sources"):
            if table in tables:
                source_counts[table] = int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        fav_count = int(db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]) if "favorites" in tables else None

    categories = Counter()
    records = []
    exact_buckets = defaultdict(list)
    normalized_rows = []
    for row in rows:
        ident, category, title, raw = row["id"], row["category"], row["title"], row["payload"]
        categories[category] += 1
        record = {"id": ident, "category": category, "issues": [], "proposed_fields": [], "images": "absent", "source_fields": []}
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, TypeError, json.JSONDecodeError):
            record["issues"].append("invalid_payload_json")
            records.append(record)
            continue
        if category not in _TEXT_FIELDS:
            record["issues"].append("unknown_category")
            records.append(record)
            continue
        if not isinstance(title, str) or not title.strip():
            record["issues"].append("empty_title")
        elif title != title.strip():
            record["proposed_fields"].append("title_trim")
        missing = [field for field in _REQUIRED.get(category, ()) if not _present(payload.get(field))]
        if missing:
            record["issues"].extend("missing:" + field for field in missing)
        try:
            normalized = normalize(category, payload, title)
            changed = sorted(key for key in set(payload) | set(normalized) if payload.get(key) != normalized.get(key))
            record["proposed_fields"].extend("normalize:" + key for key in changed)
            normalized_rows.append((ident, category, title, normalized))
        except (ValueError, TypeError, KeyError):
            record["issues"].append("invalid_schema")
            normalized_rows.append((ident, category, title, None))
        image = next((payload.get(k) for k in _IMAGE_FIELDS if _present(payload.get(k))), None)
        if image is not None:
            record["images"] = "present_unverified"
            if "image_url" in payload and not _valid_url(payload.get("image_url")):
                record["issues"].append("invalid_image_url")
            if media_root is not None and isinstance(payload.get("local_image"), str):
                candidate = (media_root / payload["local_image"]).resolve()
                record["images"] = "local_present" if candidate.is_relative_to(media_root) and candidate.is_file() else "local_missing_or_outside_root"
        for field in _SOURCE_FIELDS:
            value = payload.get(field)
            if _present(value):
                record["source_fields"].append(field)
                if field in ("source", "source_url", "website", "map_url") and isinstance(value, str) and ("http://" in value or "https://" in value) and not _valid_url(value):
                    record["issues"].append("invalid_source_url:" + field)
        qualifier = fold(str(payload.get("author", ""))) if category=="book" else str(payload.get("year", "")).strip()
        key = (category, fold(title), qualifier)
        if key[1] and category!="recipe" and (category not in ("movie","series","anime","book") or qualifier):
            exact_buckets[key].append(ident)
        records.append(record)

    duplicate_groups = []
    for (category, _title, _year), ids in exact_buckets.items():
        if len(ids) > 1:
            duplicate_groups.append({"kind": "exact_title", "category": category, "ids": ids, "automatic_merge": False})
    likely = []
    by_category = defaultdict(list)
    for ident, category, title, payload in normalized_rows:
        by_category[category].append((ident, title, payload))
    for category, entries in by_category.items():
        if category == "recipe":
            continue
        for i, (left_id, left_title, left_payload) in enumerate(entries):
            if left_payload is None:
                continue
            for right_id, right_title, right_payload in entries[i + 1:]:
                if right_payload is None or fold(left_title) == fold(right_title):
                    continue
                # Only suggest candidates with meaningful token overlap; never merge.
                a, b = set(fold(left_title).split()), set(fold(right_title).split())
                if min(len(a), len(b)) and len(a & b) / max(len(a), len(b)) >= .75:
                    if duplicate(left_payload, right_payload):
                        likely.append({"kind": "likely_duplicate", "category": category, "ids": [left_id, right_id], "automatic_merge": False})
    report = {
        "schema": 1, "mode": "read_only_dry_run", "database_name": path.name,
        "integrity": integrity, "foreign_key_errors": len(fk), "total": len(rows),
        "categories": dict(sorted(categories.items())), "favorites_rows": fav_count,
        "source_reference_rows": source_counts, "records": records,
        "duplicate_candidates": duplicate_groups + likely,
        "summary": {"records_with_issues": sum(bool(r["issues"]) for r in records),
                    "records_with_proposals": sum(bool(r["proposed_fields"]) for r in records),
                    "duplicate_groups": len(duplicate_groups), "likely_duplicate_pairs": len(likely)},
        "apply_supported": False,
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--media-dir", type=Path)
    parser.add_argument("--output", type=Path, help="Optional JSON report, created with owner-only permissions")
    args = parser.parse_args()
    report = audit_catalog(args.database, media_dir=args.media_dir)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fd = __import__("os").open(args.output, __import__("os").O_WRONLY | __import__("os").O_CREAT | __import__("os").O_EXCL, 0o600)
        with __import__("os").fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(rendered + "\n")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
