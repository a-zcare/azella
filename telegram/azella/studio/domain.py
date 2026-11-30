"""Validated extensible catalog; no network or inferred facts."""
import csv
import hashlib
import io
import json
import re
import unicodedata
import zipfile
import uuid

MAX_FILE = 12 * 1024 * 1024
MAX_ROWS = 2000
TYPES = {
    'movie': ['year', 'director', 'genres', 'runtime_minutes'],
    'series': ['year', 'director', 'genres', 'seasons'],
    'anime': ['year', 'studio', 'genres', 'episodes'],
    'recipe': ['ingredients', 'steps', 'equipment', 'preparation_minutes', 'servings', 'dietary'],
    'place': ['coordinates', 'country', 'region', 'natural_features', 'terrain',
              'activities', 'amenities', 'distances', 'photos'],
    'article': ['author', 'published_at', 'url', 'content'],
    'book': ['author', 'year', 'genres'],
}


def normalized(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())


def slug(value):
    value = normalized(value)
    if not re.fullmatch(r'[\w-]{1,64}', value):
        raise ValueError('Тип: 1–64 буквы, цифры, дефис или подчёркивание')
    return value


def text(value, maximum=300):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum or '\x00' in value:
        raise ValueError('Недопустимая длина или формат текста')
    return value.strip()


def strings(value):
    if value in (None, ''):
        return []
    if isinstance(value, str):
        value = re.split(r'[,;\n]', value)
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError('Ожидается список до 100 значений')
    return list(dict.fromkeys(normalized(text(v, 100)) for v in value if str(v).strip()))


def normalize_attributes(attributes):
    """Convert unambiguous legacy numbers, retaining original facts and unknown values."""
    result = dict(attributes)
    for key in ('year', 'runtime_minutes', 'seasons', 'episodes', 'preparation_minutes', 'servings'):
        value = result.get(key)
        if isinstance(value, str) and re.fullmatch(r'[0-9]{1,7}', value.strip()):
            result[key] = int(value.strip())
    if result.get('runtime_minutes') in (None, ''):
        runtime = result.get('runtime')
        if isinstance(runtime, str):
            match = re.fullmatch(r'\s*([0-9]{1,4})\s*(?:мин(?:ут[аы]?)?\.?|minutes?|mins?\.?)\s*', runtime, re.I)
            if match and 0 < int(match[1]) <= 10080:
                result['runtime_minutes'] = int(match[1])
    return result


def item_identity(kind, title, attributes):
    # Do not change identity merely because optional provider metadata was fetched.
    # Year/author distinguish remakes and same-title books; IDs of stored rows never change.
    parts = [kind, normalized(title)]
    if kind in ('movie', 'series', 'anime'):
        parts.append(str(attributes.get('year') or ''))
    elif kind == 'book':
        parts.append(normalized(attributes.get('author') or ''))
    elif kind == 'article' and attributes.get('url'):
        parts = [kind, str(attributes['url']).strip()]
    if attributes.get('_entry_key'):
        parts.append('entry:'+str(attributes['_entry_key']))
    return hashlib.sha256('\0'.join(parts).encode()).hexdigest()


def separate_entry(item):
    """Give a deliberately retained copy its own stable storage identity."""
    value=dict(item,attributes=dict(item.get('attributes',{})))
    value['attributes']['_entry_key']=uuid.uuid4().hex
    return validate_item(value)


def validate_item(raw):
    if not isinstance(raw, dict):
        raise ValueError('Ожидается объект записи')
    kind = slug(raw.get('kind', raw.get('category', '')))
    title = text(raw.get('title'))
    attributes = raw.get('attributes', {})
    if isinstance(attributes, str):
        attributes = json.loads(attributes or '{}')
    if not isinstance(attributes, dict) or len(json.dumps(attributes, ensure_ascii=False, allow_nan=False)) > 32000:
        raise ValueError('Характеристики должны быть JSON-объектом до 32 КБ')
    # Dedicated columns remain separate from type-specific structured attributes.
    attributes = dict(attributes)
    for key in TYPES.get(kind, []):
        if key in raw and raw[key] not in (None, ''):
            value = raw[key]
            if isinstance(value, str) and value.startswith(('[', '{')):
                value = json.loads(value)
            attributes[key] = value
    attributes = normalize_attributes(attributes)
    for alias_key in ('alternative_titles','author_aliases'):
        if alias_key not in attributes:continue
        values=attributes[alias_key]
        if isinstance(values,str):values=[values] if values.strip() else []
        if not isinstance(values,list) or len(values)>20 or any(not isinstance(v,str) or not 1<=len(v.strip())<=200 or '\x00' in v for v in values):
            raise ValueError('Другие названия/написания: до 20 строк, по 1–200 символов')
        unique={}
        for value in values:unique.setdefault(normalized(value),' '.join(value.split()))
        attributes[alias_key]=list(unique.values())
    if kind == 'place':
        coordinates = attributes.get('coordinates')
        if coordinates is not None:
            if not isinstance(coordinates, dict) or set(coordinates) != {'lat', 'lon'}:
                raise ValueError('Координаты: {"lat": число, "lon": число}')
            for key, bound in (('lat', 90), ('lon', 180)):
                value = coordinates[key]
                if type(value) not in (int, float) or not -bound <= value <= bound:
                    raise ValueError('Координаты вне допустимых границ')
        for key in ('natural_features', 'terrain', 'activities', 'amenities'):
            if key in attributes:
                attributes[key] = strings(attributes[key])
        if 'distances' in attributes:
            distances = attributes['distances']
            if not isinstance(distances, dict) or len(distances) > 50:
                raise ValueError('Расстояния: объект название → метры')
            if any(type(v) not in (int, float) or not 0 <= v <= 50_000_000 for v in distances.values()):
                raise ValueError('Расстояние должно быть числом метров')
    for key in ('equipment','dietary'):
        if key in attributes:attributes[key]=strings(attributes[key])
    sources = raw.get('sources', [])
    if kind=='recipe' and 'ingredients' in attributes:
        from azella.recipes import normalize_recipe
        recipe=normalize_recipe(dict(attributes,title=title))
        attributes.update(recipe)
        attributes.pop('title',None)
    if isinstance(sources, str):
        sources = json.loads(sources or '[]')
    if not isinstance(sources, list) or len(sources) > 30:
        raise ValueError('Источники: список до 30 объектов')
    for source in sources:
        if not isinstance(source, dict) or not str(source.get('url', '')).startswith('https://'):
            raise ValueError('Источник должен содержать HTTPS URL')
        for key in ('url', 'license', 'attribution', 'provider'):
            if key in source:
                text(source[key], 2000)
    if len(json.dumps(attributes, ensure_ascii=False, allow_nan=False)) > 32000:
        raise ValueError('Характеристики должны занимать не более 32 КБ')
    description = raw.get('description', '')
    if not isinstance(description, str) or len(description) > 10000:
        raise ValueError('Описание до 10000 символов')
    result = dict(kind=kind, title=title, description=description, attributes=attributes,
                  tags=strings(raw.get('tags')), sources=sources)
    result['identity'] = item_identity(kind, title, attributes)
    return result


def checked_zip(data, *, max_members=100):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError('Повреждённый ZIP/XLSX файл') from None
    members = archive.infolist()
    if len(members) > max_members or sum(x.file_size for x in members) > 40 * 1024 * 1024:
        archive.close()
        raise ValueError('Архив слишком большой')
    for member in members:
        path = member.filename.replace('\\', '/')
        if path.startswith('/') or '..' in path.split('/') or member.flag_bits & 1:
            archive.close()
            raise ValueError('Небезопасный путь или зашифрованный архив')
        if member.file_size > MAX_FILE or member.file_size > max(member.compress_size, 1) * 200:
            archive.close()
            raise ValueError('Недопустимая степень сжатия')
    return archive


def read_import(name, data, *, telegram_topics=None, telegram_default_kind=''):
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError('Размер файла: 1 байт – 12 МБ')
    extension = name.rsplit('.', 1)[-1].casefold()
    if extension == 'zip':
        from azella.studio.library_archive import read_archive
        native=read_archive(data)
        if native is not None:return native
        from azella.studio.telegram_import import read_telegram_archive
        return read_telegram_archive(data, topics=telegram_topics, default_kind=telegram_default_kind)
    if extension == 'json':
        rows = json.loads(data.decode('utf-8-sig'))
        if isinstance(rows, dict) and 'messages' in rows:
            from azella.studio.telegram_import import read_telegram_export
            return read_telegram_export(rows, topics=telegram_topics, default_kind=telegram_default_kind)
        if isinstance(rows, dict) and 'chats' in rows:
            raise ValueError('Экспорт Telegram содержит несколько чатов. Экспортируй одну нужную группу в JSON')
    elif extension == 'csv':
        body = data.decode('utf-8-sig')
        try:
            dialect = csv.Sniffer().sniff(body[:4096], delimiters=',;\t')
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(body), dialect=dialect)
        rows = []
        for row in reader:
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise ValueError('Не более 2000 строк за один импорт')
    elif extension == 'xlsx':
        with checked_zip(data):
            pass
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook.active
            values = sheet.iter_rows(values_only=True)
            first = next(values, None)
            if first is None:
                raise ValueError('Таблица пуста')
            headers = [str(v or '') for v in first]
            if len(headers) > 100 or len(set(headers)) != len(headers):
                raise ValueError('Некорректные заголовки колонок')
            rows = []
            for row in values:
                if any(v is not None for v in row):
                    rows.append(dict(zip(headers, (v if isinstance(v, (str, int, float, bool)) or v is None else str(v) for v in row))))
                if len(rows) > MAX_ROWS:
                    raise ValueError('Не более 2000 строк за один импорт')
        finally:
            workbook.close()
    else:
        raise ValueError('Поддерживаются XLSX, CSV и JSON')
    if not isinstance(rows, list) or len(rows) > MAX_ROWS or any(not isinstance(r, dict) for r in rows):
        raise ValueError('Ожидается массив до 2000 объектов')
    return rows


def mapped_import_row(row,mapping,aliases):
    """Retain explicit/custom columns as attributes instead of silently discarding them."""
    value={};destinations=set()
    system={'id','identity','revision','legacy_id','created_at','updated_at','archived','editorial_state','cover_media_id','primary_media_id','publication_template','lifecycle','review_revision','reviewed_by','trashed_at','trash_previous_archived'}
    base={'kind','category','title','description','tags','sources','attributes'}
    for column,content in row.items():
        target=mapping.get(column,aliases.get(normalized(column),column))
        if not target or target in system:continue
        if not isinstance(target,str):raise ValueError('Имя поля должно быть текстом')
        canonical=target if target in base else target.removeprefix('attributes.')
        if canonical in destinations:raise ValueError('Поле указано двумя колонками: '+canonical)
        destinations.add(canonical);value[target]=content
    attributes=value.get('attributes',{})
    if isinstance(attributes,str):attributes=json.loads(attributes or '{}')
    if not isinstance(attributes,dict):raise ValueError('Характеристики должны быть JSON-объектом')
    attributes=dict(attributes)
    numeric={'year','runtime_minutes','seasons','episodes','preparation_minutes','servings'}
    lists={'genres','equipment','dietary','natural_features','terrain','activities','amenities'}
    for key in list(value):
        if key in base:continue
        field=key.removeprefix('attributes.')
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,63}',field):raise ValueError('Сопоставь колонку «'+str(key)[:80]+'» с полем карточки или пропусти её')
        content=value.pop(key)
        if content in (None,''):continue
        if isinstance(content,str):
            if content.startswith(('[','{')):content=json.loads(content)
            elif field in numeric and re.fullmatch(r'[0-9]+',content.strip()):content=int(content.strip())
            elif field in lists:content=strings(content)
        if field in attributes and attributes[field] not in (None,'',[],{}) and attributes[field]!=content:raise ValueError('Конфликт двух значений характеристики: '+field)
        attributes[field]=content
    value['attributes']=attributes
    return value


def preview(rows, mapping, existing, *, preserve_duplicates=False):
    if not isinstance(mapping, dict) or len(mapping) > 100:
        raise ValueError('Некорректное сопоставление колонок')
    targets = [v for v in mapping.values() if v]
    if any(not isinstance(v,str) for v in targets) or len(set(targets)) != len(targets):
        raise ValueError('Каждая колонка должна иметь своё поле назначения')
    aliases = {'название':'title','тип':'kind','категория':'kind','описание':'description',
               'теги':'tags','характеристики':'attributes','источники':'sources'}
    report, seen = [], set(existing)
    for number, row in enumerate(rows, 2):
        try:
            value = mapped_import_row(row,mapping,aliases)
            item = validate_item(value)
            duplicate = item['identity'] in seen
            seen.add(item['identity'])
            if preserve_duplicates and (duplicate or item['kind']=='recipe'):
                item=separate_entry(item)
            report.append(dict(row=number, status='duplicate' if duplicate and not preserve_duplicates else 'ready', item=item,
                               possible_duplicate=bool(duplicate and item['kind']!='recipe')))
        except (ValueError, TypeError, KeyError) as exc:
            report.append(dict(row=number, status='error', error=str(exc)[:300]))
    return report
