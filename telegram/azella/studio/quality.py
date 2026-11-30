"""Local, read-only catalog quality checks; no provider calls or inferred facts."""
from datetime import datetime, timezone
import json
import math
import os
from urllib.parse import urlsplit

from azella.studio.domain import normalized, validate_item

# Recommended completeness is distinct from validity: incomplete drafts stay editable.
TEMPLATES = {
    'movie': ('year', 'director', 'genres', 'runtime_minutes'),
    'series': ('year', 'genres', 'seasons'),
    'anime': ('year', 'studio', 'genres', 'episodes'),
    'recipe': ('ingredients', 'steps', 'equipment', 'preparation_minutes', 'servings'),
    'place': ('coordinates', 'country', 'region', 'natural_features', 'terrain', 'activities', 'amenities', 'distances'),
    'article': ('author', 'published_at', 'url'),
    'book': ('author', 'year'),
}
LABELS = dict(year='Год', director='Режиссёр', genres='Жанры', runtime_minutes='Длительность',
    seasons='Сезоны', studio='Студия', episodes='Эпизоды', ingredients='Ингредиенты', steps='Шаги приготовления',
    equipment='Оборудование', preparation_minutes='Время приготовления', servings='Порции', coordinates='Координаты',
    country='Страна', region='Регион', natural_features='Природа', terrain='Местность', activities='Активности',
    amenities='Удобства', distances='Расстояния', author='Автор', published_at='Дата публикации', url='Ссылка',
    description='Описание', sources='Источники', tags='Теги', media='Фото / обложка',
    best_time='Когда лучше ехать',free='Бесплатно',price='Цена',price_url='Ссылка на цены',map_url='Google Maps',tips='Советы')
LOCK = 1891700140


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip()) or value == [] or value == {}


def safe_url(value):
    if not isinstance(value, str): return False
    try:
        parts = urlsplit(value)
        return parts.scheme == 'https' and bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


def inspect_item(item, fields=None):
    issues = []
    def add(code, field, message, severity='warning'):
        issues.append(dict(code=code, field=field, message=message, severity=severity))
    attrs = item.get('attributes')
    if not isinstance(attrs, dict): attrs = {}
    definition = fields if isinstance(fields,dict) else None
    base = ('description','sources','tags') if not definition else ()
    for key in base:
        if empty(item.get(key)): add('missing', key, 'Не заполнено: ' + LABELS[key])
    if definition:
        from azella.studio.content_tools import field_value
        for field in definition['fields']:
            if empty(field_value(item,field['key'])):
                add('missing',field['key'],('Обязательное поле: ' if field['required'] else 'Не заполнено: ')+field['label'])
        fields = ()
    else:
        fields = TEMPLATES.get(item.get('kind'), fields or ())
    for key in fields:
        if empty(attrs.get(key)): add('missing', key, 'Не заполнено: ' + LABELS.get(key, key))
    if not definition and item.get('kind') in ('movie', 'series', 'anime', 'place', 'recipe', 'book') and not item.get('has_image'):
        add('missing', 'media', 'Нет загруженного изображения')
    try:
        validate_item(item)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        add('invalid', '', 'Ошибка структуры: ' + str(exc)[:200], 'error')
    for key in ('year', 'runtime_minutes', 'seasons', 'episodes', 'preparation_minutes', 'servings'):
        value = attrs.get(key)
        if not empty(value) and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0 or (key != 'preparation_minutes' and value != int(value))):
            add('invalid_number', key, 'Ожидается положительное число: ' + LABELS[key], 'error')
    if not empty(attrs.get('url')) and not safe_url(attrs['url']):
        add('invalid_url', 'url', 'Ссылка должна быть HTTPS URL', 'error')
    sources = item.get('sources')
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, dict) or not safe_url(source.get('url')):
                add('invalid_source', 'sources', 'Некорректный URL источника', 'error'); break
    if item.get('missing_media_rights'):
        add('media_rights', 'media', 'Для вложений не указаны лицензия или атрибуция')
    return issues


def scan_library(repo, actor=None, *, scheduled=False):
    """One consistent snapshot, streamed in batches, atomically replaces last report.

    A failed scan rolls back all report writes. Catalog, media and legacy data are never changed.
    """
    with repo.connection() as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        db.execute("SET LOCAL statement_timeout='120s'")
        db.execute('SET LOCAL jit=off')
        if not db.execute('SELECT pg_try_advisory_xact_lock(%s) AS locked', (LOCK,)).fetchone()['locked']:
            return {'status': 'busy'}
        if scheduled:
            previous = db.execute("SELECT updated_at FROM studio_operational_state WHERE key='quality'").fetchone()
            hours = max(1, min(8760, int(os.getenv('STUDIO_QUALITY_HOURS', '24'))))
            if previous and (datetime.now(timezone.utc)-previous['updated_at']).total_seconds() < hours*3600:
                return {'status': 'fresh'}
        from azella.studio.content_tools import default_template
        fields = {r['name']: default_template(r['name'],r['fields']) for r in db.execute('SELECT name,fields FROM studio_types')}
        templates = {r['kind']: r for r in db.execute('SELECT * FROM studio_templates')}
        for kind,template in templates.items():fields[kind]=template['definition']
        db.execute('DELETE FROM studio_quality_results')
        total = affected = errors = warnings = 0
        score_total=missing_covers=missing_descriptions=missing_genres=duplicate_candidates=0
        # Database grouping avoids an unbounded in-process duplicate index; year separates remakes.
        with db.cursor(name='quality_scan') as cursor:
            cursor.execute('''SELECT i.*,
                ARRAY(SELECT t.name FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id WHERE it.item_id=i.id) AS tags,
                EXISTS(SELECT 1 FROM studio_media m WHERE EXISTS(SELECT 1 FROM studio_item_media im WHERE im.item_id=i.id AND im.media_id=m.id) AND m.mime LIKE 'image/%%') AS has_image,
                EXISTS(SELECT 1 FROM studio_media m WHERE EXISTS(SELECT 1 FROM studio_item_media im WHERE im.item_id=i.id AND im.media_id=m.id) AND (btrim(m.license)='' OR btrim(m.attribution)='')) AS missing_media_rights,
                count(*) OVER(PARTITION BY kind,lower(regexp_replace(btrim(title),'\\s+',' ','g')),CASE WHEN kind='book' THEN lower(regexp_replace(btrim(coalesce(attributes->>'author','')),'\\s+',' ','g')) ELSE coalesce(attributes->>'year','') END) AS title_count
                , EXISTS(SELECT 1 FROM studio_items b WHERE i.kind='book' AND b.kind='book' AND b.id<>i.id
                    AND length(btrim(i.title))>=6 AND length(btrim(b.title))>=6
                    AND btrim(coalesce(i.attributes->>'author',''))<>''
                    AND lower(btrim(b.attributes->>'author'))=lower(btrim(i.attributes->>'author'))
                    AND lower(btrim(b.title))<>lower(btrim(i.title))
                    AND (strpos(lower(btrim(b.title)),lower(btrim(i.title)))=1 OR strpos(lower(btrim(i.title)),lower(btrim(b.title)))=1)) AS title_variant
                FROM studio_items i ORDER BY i.id''')
            while True:
                batch = cursor.fetchmany(250)
                if not batch: break
                for item in batch:
                    total += 1
                    issues = inspect_item(item, fields.get(item['kind'], ()))
                    attrs=item['attributes']
                    media=item['kind'] in ('movie','series','anime') and bool(attrs.get('year'))
                    book=item['kind']=='book' and bool(str(attrs.get('author','')).strip())
                    if item['title_count'] > 1 and (media or book):
                        detail='название и автор' if book else 'тип, название и год'
                        issues.append(dict(code='possible_duplicate', field='title', severity='warning', message='Возможный дубликат: совпадают '+detail+'. Обе карточки сохранены; нужна ручная сверка.'))
                    if item.get('title_variant'):
                        issues.append(dict(code='possible_title_variant',field='title',severity='warning',message='У того же автора есть похожее расширенное название. Проверь подзаголовок, том и издание; записи не объединены.'))
                    score=quality_score(item,issues,fields.get(item['kind']))
                    score_total+=score
                    missing_covers+=not item['has_image']
                    missing_descriptions+=empty(item.get('description'))
                    missing_genres+=item['kind'] in ('movie','series','anime','book') and empty(attrs.get('genres'))
                    duplicate_candidates+=any(i['code'] in ('possible_duplicate','possible_title_variant') for i in issues)
                    if issues:
                        affected += 1
                        errors += sum(i['severity'] == 'error' for i in issues)
                        warnings += sum(i['severity'] == 'warning' for i in issues)
                        db.execute('INSERT INTO studio_quality_results(item_id,title,kind,revision,archived,issues,template_revision,score) VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s,%s)',
                            (item['id'],item['title'],item['kind'],item['revision'],item['archived'],json.dumps(issues,ensure_ascii=False),templates.get(item['kind'],{}).get('revision',0),score))
        summary = dict(status='ok', total=total, affected=affected, errors=errors, warnings=warnings,
                       checked_at=datetime.now(timezone.utc).isoformat(), includes_archived=True,complete=total-affected,incomplete=affected,average_score=round(score_total/max(1,total)),missing_covers=missing_covers,missing_descriptions=missing_descriptions,missing_genres=missing_genres,possible_duplicates=duplicate_candidates)
        db.execute("INSERT INTO studio_operational_state(key,value) VALUES('quality',%s::jsonb) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()", (json.dumps(summary),))
        repo.audit(db, actor, 'library_quality_checked', summary)
        return summary


def report(repo, offset=0, limit=50):
    offset = max(0, int(offset)); limit = max(1, min(100, int(limit)))
    with repo.connection() as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        state = db.execute("SELECT value FROM studio_operational_state WHERE key='quality'").fetchone()
        rows = db.execute('''SELECT q.*,(i.revision!=q.revision OR coalesce(t.revision,0)!=q.template_revision) AS stale FROM studio_quality_results q
            JOIN studio_items i ON i.id=q.item_id LEFT JOIN studio_templates t ON t.kind=i.kind ORDER BY q.item_id LIMIT %s OFFSET %s''', (limit, offset)).fetchall()
        total = db.execute('SELECT count(*) AS n FROM studio_quality_results').fetchone()['n']
        return dict(summary=state['value'] if state else None, rows=rows, offset=offset, total=total, limit=limit)



def quality_score(item,issues=None,fields=None):
    """A transparent completeness score, distinct from factual verification."""
    issues=inspect_item(item,fields) if issues is None else issues
    expected=max(1,len(fields.get('fields',[])) if isinstance(fields,dict) else len(TEMPLATES.get(item.get('kind'),()))+4)
    missing=sum(i['code']=='missing' for i in issues)
    errors=sum(i['severity']=='error' for i in issues)
    other=sum(i['severity']=='warning' and i['code']!='missing' for i in issues)
    return max(0,min(100,round(100-60*min(1,missing/expected)-25*errors-5*other)))
