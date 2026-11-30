"""Conservative normalization and provider merges shared by CLI and bot."""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json

from azella_core.core import CARD_SCHEMAS
from azella_core.import_staged import duplicate as source_duplicate
from azella_core.providers import enrich, map_identity

CATALOG_DDL = (
    '''CREATE TABLE IF NOT EXISTS imported_sources (
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        item_id INTEGER NOT NULL REFERENCES items(id), PRIMARY KEY(chat_id,message_id))''',
    '''CREATE TABLE IF NOT EXISTS catalog_versions (
        id INTEGER PRIMARY KEY, item_id INTEGER REFERENCES items(id),
        submission_id INTEGER REFERENCES submissions(id), category TEXT NOT NULL,
        title TEXT NOT NULL, payload TEXT NOT NULL, reason TEXT NOT NULL,
        actor_id INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS catalog_changes (
        id INTEGER PRIMARY KEY, item_id INTEGER REFERENCES items(id),
        submission_id INTEGER REFERENCES submissions(id), category TEXT NOT NULL,
        payload TEXT NOT NULL, base_category TEXT NOT NULL, base_title TEXT NOT NULL,
        base_payload TEXT NOT NULL, source_chat_id INTEGER, source_message_id INTEGER,
        source_text TEXT, edit_at INTEGER, reason TEXT NOT NULL,
        fingerprint TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','approved','rejected','superseded')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK((item_id IS NULL) != (submission_id IS NULL)))''',
    'CREATE INDEX IF NOT EXISTS idx_catalog_changes_pending ON catalog_changes(status,id)',
)


def duplicate(a, b):
    if a['category'] == b['category'] == 'recipe':
        return False  # Same recipe title does not imply the same recipe.
    unresolved_place = (a['category'] == b['category'] == 'place'
                        and any(str(x.get('title', '')).startswith('Место по ссылке') for x in (a, b)))
    if unresolved_place:
        # A parser placeholder is not evidence that two different map links are one place.
        if any(a.get(key) and a[key] == b.get(key) for key in ('external_id', 'map_url')):
            return True
    elif source_duplicate(a, b):
        return True
    if a['category'] != 'place' or b['category'] != 'place':
        return False
    identities = []
    for item in (a, b):
        ids = {str(item['external_id'])} if item.get('external_id') else set()
        if isinstance(item.get('map_url'), str):
            try:
                ids.add(map_identity(item['map_url']))
            except ValueError:
                pass
        identities.append(ids)
    return bool(identities[0] & identities[1])


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def fingerprint(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def normalize(category, payload, title=None):
    """Retain unknown/source/media fields. Missing facts stay empty, never guessed."""
    if category not in CARD_SCHEMAS or not isinstance(payload, dict):
        raise ValueError('Invalid catalog category or payload')
    result = deepcopy(payload)
    if result.get('category', category) != category:
        raise ValueError('Payload/category conflict requires review')
    result['category'] = category
    name = result.get('title') or title
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Catalog title is missing')
    result['title'] = name.strip()
    if category == 'recipe':
        from azella.recipes import normalize_recipe
        result = normalize_recipe(result)
    for field, _ in CARD_SCHEMAS[category]:
        value = result.get(field)
        if value is None:
            result[field] = ''
        elif isinstance(value, list) and field == 'genres':
            result[field] = ', '.join(str(v) for v in value if v is not None)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            result[field] = str(value)
        elif not isinstance(value, str):
            raise ValueError('Invalid card field type: ' + field)
    result['normalization_version'] = 12
    return result


def same_value(a, b):
    if isinstance(a, list) and isinstance(b, list):
        return a == b
    return str(a or '').strip().casefold() == str(b or '').strip().casefold()


@dataclass
class Enrichment:
    payload: dict
    confident: bool
    note: str
    suggestions: dict


async def safe_enrich(category, payload):
    """Provider data fills blanks only on exact/confident matches.

    Existing nonempty values, IDs and source/media references always win.
    Disagreements or uncertain suggestions need explicit administrator approval.
    """
    original = deepcopy(payload)
    supplied, confident, note = await enrich(category, deepcopy(payload))
    allowed = {k for k, _ in CARD_SCHEMAS[category]} | {'title', 'external_id', 'image_url', 'tags', 'map_url'}
    merged, suggestions = deepcopy(original), {}
    identity_conflict = bool(original.get('external_id') and supplied.get('external_id') and original['external_id'] != supplied['external_id'])
    for key in allowed:
        value = supplied.get(key)
        if value in (None, '', []) or same_value(original.get(key), value):
            continue
        if confident and not identity_conflict and original.get(key) in (None, '', []):
            merged[key] = deepcopy(value)
        else:
            suggestions[key] = deepcopy(value)
    return Enrichment(merged, bool(confident and not suggestions), note, suggestions)


def edited_payload(category, incoming, existing):
    """Source edits replace explicit facts only; missing fields retain originals."""
    merged = deepcopy(existing)
    # Identity from a previous provider match is no longer evidence for a changed title/year.
    identity_changed = any(k in incoming and not same_value(incoming[k], existing.get(k)) for k in ('title', 'year', 'author', 'map_url'))
    merged.update(incoming)
    merged['category'] = category
    if identity_changed:
        for key in ('external_id', 'verification'):
            merged.pop(key, None)
    return normalize(category, merged)


def change_values(target, category, proposed, reason, *, chat_id=None, message_id=None, text=None, edit_at=None):
    raw = encoded(proposed)
    key = fingerprint({'item_id': target.get('item_id'), 'submission_id': target.get('submission_id'),
                       'category': category, 'payload': proposed, 'base_payload': target['payload'],
                       'chat_id': chat_id, 'message_id': message_id, 'edit_at': edit_at, 'reason': reason})
    return (target.get('item_id'), target.get('submission_id'), category, raw,
            target['category'], target['title'], target['payload'], chat_id, message_id,
            text, edit_at, reason, key)

CHANGE_INSERT = '''INSERT OR IGNORE INTO catalog_changes
    (item_id,submission_id,category,payload,base_category,base_title,base_payload,
     source_chat_id,source_message_id,source_text,edit_at,reason,fingerprint)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)'''
