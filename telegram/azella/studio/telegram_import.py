"""Offline Telegram Desktop JSON adapter. No Telegram calls or remote downloads."""
from collections import Counter
from copy import deepcopy
import re
from urllib.parse import urlsplit

from azella.desktop_parser import extract_desktop, map_link, text_of
from azella.intake import parse_media

MAX_MESSAGES = 20_000
KINDS = {'media', 'movie', 'series', 'anime', 'book', 'place', 'recipe', 'article'}
TOPIC_NAMES = {
    'media': ('фильмы', 'кино', 'movies', 'films', 'media'),
    'series': ('сериалы', 'series'), 'anime': ('аниме', 'anime'),
    'book': ('книги', 'books'), 'place': ('места', 'локации', 'places', 'locations'),
    'recipe': ('рецепты', 'recipes'), 'article': ('статьи', 'articles'),
}


class TelegramRows(list):
    def __init__(self):
        super().__init__()
        self.summary = Counter()
        self.skipped = []


def topic_kind(title):
    words = set(re.findall(r'\w+', str(title).casefold()))
    matches = {kind for kind, names in TOPIC_NAMES.items() if words.intersection(names)}
    return next(iter(matches)) if len(matches) == 1 else None


def valid_id(value):
    return type(value) is int and value > 0


def source_key(attributes):
    """Never equate message IDs from different chats or without a known chat."""
    chat = attributes.get('source_chat_id')
    message = attributes.get('source_message_id')
    if not isinstance(chat, (str, int)) or isinstance(chat, bool):
        return None
    if not re.fullmatch(r'-?[0-9]+', str(chat)) or not valid_id(message):
        return None
    return str(int(chat)), message


def _links(message):
    entities = message.get('text_entities', [])
    if not isinstance(entities, list):
        entities = []
    if isinstance(message.get('text'), list):
        entities = entities + message['text']
    urls = re.findall(r'https://[^\s<>]+', text_of(message))
    for entity in entities:
        if isinstance(entity, dict):
            if isinstance(entity.get('href'), str):
                urls.append(entity['href'])
            elif entity.get('type') == 'link' and isinstance(entity.get('text'), str):
                urls.append(entity['text'])
    result = []
    for url in urls:
        url = url.rstrip('.,);')
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                    or parsed.password or len(url) > 2000 or any(ord(c) < 32 for c in url)):
                continue
        except ValueError:
            continue
        if url not in result:
            result.append(url)
    return result[:30]


def read_telegram_export(document, *, topics=None, default_kind=''):
    if not isinstance(document, dict) or not isinstance(document.get('messages'), list):
        raise ValueError('Экспортируй одну группу Telegram в JSON: нужен объект с массивом messages')
    messages = document['messages']
    if len(messages) > MAX_MESSAGES:
        raise ValueError('Экспорт Telegram: до 20000 сообщений за один импорт')
    if default_kind and default_kind not in KINDS:
        raise ValueError('Неизвестный тип записей Telegram')
    if topics is None:
        topics = {}
    if not isinstance(topics, dict) or len(topics) > 100:
        raise ValueError('Темы Telegram: объект ID темы → тип, до 100 тем')
    configured = {}
    for key, kind in topics.items():
        if not str(key).isdigit() or int(key) <= 0 or kind not in KINDS:
            raise ValueError('Темы Telegram: положительный ID и тип media/book/place/recipe/movie/series/anime/article')
        configured[int(key)] = kind

    indexed = {}
    discovered = {}
    for message in messages:
        if not isinstance(message, dict) or not valid_id(message.get('id')):
            raise ValueError('Некорректное сообщение Telegram: нужен положительный числовой id')
        if message['id'] in indexed:
            raise ValueError('Повторяется ID сообщения в экспорте Telegram')
        indexed[message['id']] = message
        if message.get('action') in ('topic_created', 'topic_create'):
            kind = topic_kind(message.get('title', ''))
            if kind:
                discovered[message['id']] = kind
    discovered.update(configured)
    chat = document.get('id')
    chat = chat if type(chat) is int and chat != 0 else None
    if chat and chat > 0 and document.get('type') in ('private_supergroup', 'public_supergroup'):
        chat = -int('100' + str(chat))

    def resolve(message):
        visited = set()
        current = message
        for _ in range(64):
            thread = current.get('message_thread_id')
            if type(thread) is int and thread in discovered:
                return discovered[thread], thread
            reply = current.get('reply_to_message_id')
            if type(reply) is not int or reply in visited:
                return None, None
            if reply in discovered:
                return discovered[reply], reply
            visited.add(reply)
            current = indexed.get(reply)
            if current is None:
                return None, None
        return None, None

    rows = TelegramRows()
    rows.summary['scanned'] = len(messages)
    for message in messages:
        ident = message['id']
        if message.get('type') != 'message':
            rows.summary['service_skipped'] += 1
            rows.skipped.append({'message_id': ident, 'reason': 'Служебное сообщение'})
            continue
        original = text_of(message).strip()
        if not original:
            rows.summary['empty_skipped'] += 1
            rows.skipped.append({'message_id': ident, 'reason': 'Нет текста или подписи; медиа отдельно не импортировано'})
            continue
        kind, thread = resolve(message)
        lines = [line.strip() for line in original.splitlines() if line.strip()]
        warnings = []
        if not kind:
            kind = default_kind
        if not kind:
            # Accept explicit formats, not arbitrary chat as catalogue records.
            explicit = parse_media(lines[0])
            if explicit:
                kind = explicit['category']
            elif extract_desktop(message, 'recipe'):
                kind = 'recipe'
            elif map_link(message):
                kind = 'place'
            else:
                hashtags = set(re.findall(r'#(\w+)', original.casefold()))
                signals = {k for k, names in TOPIC_NAMES.items() if hashtags.intersection(names)}
                kind = next(iter(signals)) if len(signals) == 1 else None
        if not kind:
            rows.summary['unrecognized_skipped'] += 1
            rows.skipped.append({'message_id': ident, 'reason': 'Не определён тип: задай тему или тип по умолчанию'})
            continue
        parser_kind = 'media' if kind in ('movie', 'series', 'anime', 'media') else kind
        payload = extract_desktop(message, parser_kind) or {}
        explicit = parse_media(lines[0]) if parser_kind == 'media' else None
        if explicit:
            payload.update(explicit)
        resolved_kind = payload.get('category', kind)
        if kind in ('movie', 'series', 'anime'):
            resolved_kind = kind
        elif resolved_kind == 'media':
            resolved_kind = 'movie'
        if not payload:
            warnings.append('Формат полей не распознан; сохранён исходный текст для ручной проверки')
        title = payload.get('title') or lines[0]
        description = payload.get('description') or '\n'.join(lines[1:])
        attributes = {k: v for k, v in payload.items() if k not in ('category', 'title', 'description')}
        attributes.update(source_message_id=ident, source_text=original,
                          source_chat_name=str(document.get('name', ''))[:300],
                          import_provider='telegram_desktop')
        if chat is not None:
            attributes['source_chat_id'] = chat
        if thread is not None:
            attributes['source_topic_id'] = thread
        if isinstance(message.get('date'), str):
            attributes['source_message_date'] = message['date'][:80]
        if message.get('photo'):
            photo = message['photo']
            if isinstance(photo, str):
                # Metadata only. Never open a path supplied by uploaded JSON.
                attributes['telegram_photo'] = photo
            warnings.append('В JSON есть ссылка на фото; сам файл фото не загружен')
            rows.summary['photo_references'] += 1
        if kind == 'media' and not explicit:
            attributes['classification_pending'] = True
            warnings.append('Фильм/сериал/аниме: проверь тип вручную')
        if warnings:
            attributes['import_warnings'] = warnings
        tags = list(dict.fromkeys(re.findall(r'#(\w+)', original)))[:100]
        rows.append(dict(kind=resolved_kind, title=title, description=description,
                         attributes=attributes, tags=tags,
                         sources=[{'url': url, 'provider': 'telegram_desktop'} for url in _links(message)]))
        rows.summary['recognized'] += 1
        if len(rows) > 2000:
            raise ValueError('Распознано более 2000 карточек: раздели экспорт по датам')
    rows.summary['topics'] = {str(key): value for key, value in discovered.items()}
    return rows


def fill_blanks(existing, incoming):
    """Only absent description/attributes; never replace facts, tags, type or title."""
    changes = []
    result = deepcopy(existing)

    def merge(target, source, prefix):
        for key, value in source.items():
            # Studio/private metadata and local filesystem references are not importable.
            if key.startswith('_studio') or key == 'local_image':
                continue
            path = prefix + key
            if value is None or value == '' or value == [] or value == {}:
                continue
            current = target.get(key)
            if current is None or current == '' or current == [] or current == {}:
                target[key] = deepcopy(value)
                changes.append(path)
            elif isinstance(current, dict) and isinstance(value, dict):
                merge(current, value, path + '.')

    if not result.get('description') and incoming.get('description'):
        result['description'] = incoming['description']
        changes.append('description')
    merge(result.setdefault('attributes', {}), incoming.get('attributes', {}), 'attributes.')
    return result, changes


def reconciliation(report, existing, *, fill_missing=False, preserve_duplicates=False):
    """Match within a chat first, then exact catalogue identity. No fuzzy overwrites."""
    by_identity = {row['identity']: row for row in existing}
    by_source = {}
    for row in existing:
        key = source_key(row.get('attributes', {}))
        if key:
            by_source.setdefault(key, []).append(row)
    touched = set()
    for entry in report:
        if entry['status'] == 'error':
            continue
        item = entry['item']
        attributes = item.get('attributes', {})
        entry['message_id'] = attributes.get('source_message_id')
        entry['warnings'] = attributes.get('import_warnings', [])
        matches = by_source.get(source_key(attributes), [])
        if len(matches) > 1:
            entry.update(status='error', error='Несколько карточек с этим Telegram ID: требуется ручная сверка')
            continue
        target = matches[0] if matches else (None if preserve_duplicates else by_identity.get(item['identity']))
        if not target:
            continue
        entry.update(status='duplicate', existing_id=target['id'])
        if target.get('archived') or target['id'] in touched:
            continue
        touched.add(target['id'])
        candidate, changes = fill_blanks(target, item)
        entry['missing_fields'] = changes
        if fill_missing and changes:
            from azella.studio.domain import validate_item
            validate_item(candidate)
            entry.update(status='update', revision=target['revision'])
    return report



def read_telegram_archive(data, **kwargs):
    """Bounded Desktop JSON + photo import; never opens paths on the server filesystem."""
    import json
    from pathlib import PurePosixPath
    from azella.studio.domain import checked_zip
    from azella.studio.media import validate
    with checked_zip(data, max_members=2100) as archive:
        members = {m.filename: m for m in archive.infolist() if not m.is_dir()}
        if any((m.external_attr >> 16) & 0o170000 == 0o120000 for m in members.values()):
            raise ValueError('Символические ссылки в экспорте запрещены')
        manifests = [name for name in members if PurePosixPath(name).name == 'result.json']
        if len(manifests) != 1:
            raise ValueError('В ZIP нужен один result.json из экспорта Telegram Desktop')
        manifest = manifests[0]
        rows = read_telegram_export(json.loads(archive.read(manifest).decode('utf-8-sig')), **kwargs)
        base = PurePosixPath(manifest).parent
        rows.media_assets = {}
        for number, row in enumerate(rows, 2):
            photo = row['attributes'].get('telegram_photo')
            if not photo: continue
            path = PurePosixPath(str(photo).replace('\\', '/'))
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('Небезопасный путь фото в Telegram JSON')
            name = str(base / path)
            if name not in members:
                rows.summary['photos_missing'] += 1
                continue
            try:
                asset = validate(path.name, archive.read(members[name]))
                if asset[2] not in ('image/jpeg', 'image/png', 'image/webp'): raise ValueError('Нужно изображение')
            except (OSError, ValueError):
                rows.summary['photos_invalid'] += 1
                continue
            row['attributes']['import_warnings']=[warning for warning in row['attributes'].get('import_warnings',[]) if warning!='В JSON есть ссылка на фото; сам файл фото не загружен']
            rows.media_assets[number] = asset
            rows.summary['photos_ready'] += 1
        return rows
