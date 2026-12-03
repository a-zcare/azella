"""Studio tests: no real Telegram/Meta calls, no production database."""
import io
import json
import os
from pathlib import Path
import uuid
import zipfile

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from azella.studio.auth import password_hash, verify
from azella.studio.domain import read_import, preview, validate_item
from azella.studio.media import unpack
from azella.studio.publications import deliver, publish_one, Retryable, Uncertain, Rejected
from azella.studio.recommendations import recommend


def test_password_and_import_safety():
    hashed = password_hash('correct horse battery')
    assert verify('correct horse battery', hashed)
    assert not verify('wrong password here', hashed)
    rows = read_import('data.csv', 'Название;Тип;Теги\nТест;movie;Драма\nТест;movie;ДРАМА\n;movie;'.encode())
    report = preview(rows, {'Название': 'title', 'Тип': 'kind', 'Теги': 'tags'}, set())
    assert [r['status'] for r in report] == ['ready', 'duplicate', 'error']
    assert report[0]['item']['tags'] == ['драма']
    assert preview(rows, {}, set())[0]['item']['title'] == 'Тест'
    with pytest.raises(ValueError):
        validate_item({'kind': 'place', 'title': 'Invalid', 'attributes': {'coordinates': {'lat': 91, 'lon': 0}}})


def test_xlsx_json_archives_and_images():
    Workbook = pytest.importorskip('openpyxl').Workbook
    from PIL import Image
    workbook = Workbook(); sheet = workbook.active
    sheet.append(['kind', 'title', 'attributes']); sheet.append(['recipe', 'Chicken', '{"equipment":["аэрогриль"]}'])
    output = io.BytesIO(); workbook.save(output)
    rows = read_import('data.xlsx', output.getvalue())
    assert preview(rows, {}, set())[0]['item']['attributes']['equipment'] == ['аэрогриль']
    assert read_import('data.json', b'[{"kind":"anime","title":"A"}]')[0]['kind'] == 'anime'
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('../escape.txt', 'no')
    with pytest.raises(ValueError):
        unpack('images.zip', archive.getvalue())
    output = io.BytesIO(); Image.new('RGB', (16,16), 'red').save(output, 'PNG')
    assets = unpack('photo.png', output.getvalue())
    assert assets[0][0] == 'photo.webp' and assets[0][2] == 'image/webp'
    with pytest.raises(ValueError):
        unpack('script.svg', b'<svg onload="alert(1)"/>')


def test_recommendations_preserve_filters_and_do_not_invent():
    class Library:
        def items(self, **kwargs):
            self.filters = kwargs
            return []
    library = Library()
    result = recommend(library, 'Найди домик у моря рядом с лесом')
    assert library.filters['attributes']['natural_features'] == ['море', 'лес']
    assert 'нет записей' in result['text']
    recommend(library, 'Покажи рецепт курицы для аэрогриля')
    assert library.filters['attributes']['equipment'] == ['аэрогриль']
    assert library.filters['query'] == 'куриц'
    recommend(library, 'Посоветуй случайный фильм ужасов')
    assert library.filters['constraints']['genre'] == 'ужас'


@pytest.mark.asyncio
async def test_official_telegram_adapter(monkeypatch):
    monkeypatch.setenv('BOT_TOKEN', 'fake-test-token')
    monkeypatch.setenv('STUDIO_TELEGRAM_DESTINATIONS', '-100123')
    post = dict(channel='telegram', destination='-100123', body='hello', thread_id=7)
    calls = []
    async def success(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 19}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(success)) as client:
        assert await deliver(post, client) == '19'
    assert calls[0]['message_thread_id'] == 7
    for status, error in [(429, Retryable), (503, Uncertain), (403, Rejected)]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status, json={'parameters': {'retry_after': 20}}))) as client:
            with pytest.raises(error):
                await deliver(post, client)
    with pytest.raises(Rejected):
        await deliver(post | {'destination': '-999'})


@pytest.mark.asyncio
async def test_uncertain_delivery_not_retried():
    class Queue:
        row = {'id': 1, 'attempts': 1}
        result = None
        def claim(self):
            row, self.row = self.row, None
            return row
        def finish(self, ident, status, *args, **kwargs):
            self.result = status
    async def timeout(row):
        raise Uncertain()
    queue = Queue()
    assert await publish_one(queue, timeout)
    assert queue.result == 'uncertain'
    assert not await publish_one(queue, timeout)


@pytest.mark.asyncio
async def test_ai_reuses_existing_controls_and_enrichment_needs_review(monkeypatch):
    from azella.studio.ai import rewrite, enrichment
    with pytest.raises(ValueError, match='Подтверди'):
        await rewrite({}, False)
    monkeypatch.setenv('AI_PROVIDER', 'none')
    with pytest.raises(ValueError, match='выключен'):
        await rewrite({}, True)
    from azella_core.catalog import Enrichment
    async def external(kind, payload):
        return Enrichment(payload | {'external_id':'tmdb:movie:123','genres':'Drama'}, True, 'TMDB', {})
    monkeypatch.setattr('azella_core.catalog.safe_enrich',external)
    original=dict(kind='movie',title='Film',description='Original',attributes={},sources=[],tags=[])
    result=await enrichment(original)
    assert result['candidate']['sources'][0]['url']=='https://www.themoviedb.org/movie/123'
    assert result['candidate']['attributes']['genres']=='Drama'
    assert original['attributes']=={} and original['sources']==[]


@pytest.fixture
def repo():
    dsn = os.getenv('STUDIO_TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('Set STUDIO_TEST_DATABASE_URL to a disposable PostgreSQL database')
    import psycopg
    from psycopg.conninfo import make_conninfo
    from psycopg import sql
    from azella.studio.repository import Repository
    schema = 'test_studio_' + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    repository = Repository(make_conninfo(dsn, options=f'-c search_path={schema}'))
    repository.migrate()
    try:
        yield repository
    finally:
        with psycopg.connect(dsn, autocommit=True) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def test_pg_library_import_filters_and_queue(repo, tmp_path):
    repo.migrate()  # additive migration must be repeatable
    user = repo.create_user('admin', 'correct horse battery')
    item = dict(kind='place', title='Coast house', tags=['Море', 'МОРЕ'],
                attributes={'natural_features': ['море', 'лес'], 'terrain': ['домик']})
    ident = repo.put(item, user)
    assert repo.put(item, user) != ident
    assert len(repo.items(tags=['море'], attributes={'natural_features': ['море','лес']})) == 2
    assert len(repo.items(tags=[''])) == 2
    assert repo.items(attributes={'natural_features': ['горы']}) == []
    parent = repo.category('Root', None, user); child = repo.category('Child', parent, user)
    repo.categorize(ident, child, user)
    assert repo.items(category=parent)[0]['id'] == ident
    revision = repo.item(ident)['revision']
    repo.update(ident, item | {'description':'Updated'}, revision, user)
    assert repo.item(ident)['description'] == 'Updated'
    with pytest.raises(ValueError):
        repo.update(ident, item, revision, user)
    rows = [{'kind':'movie','title':'New movie'}]
    job = repo.save_preview(rows, preview(rows, {}, repo.identities()), user)
    assert repo.commit_import(job, user) == 1
    with pytest.raises(ValueError):
        repo.commit_import(job, user)
    post = repo.post(dict(item_id=None,body='Stored facts',destination='-100',channel='telegram'), user)
    assert repo.post(dict(item_id=None,body='Stored facts',destination='-100',channel='telegram'), user) is None
    repo.transition(post, 'approve', user)
    from datetime import datetime, timedelta, timezone
    repo.transition(post, 'schedule', user, (datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat())
    with repo.connection() as db:
        db.execute("UPDATE studio_posts SET scheduled_at=now()-interval '1 minute' WHERE id=%s", (post,))
    assert repo.claim()['id'] == post
    assert repo.claim() is None
    repo.finish(post, 'uncertain', error='test_uncertain')
    assert repo.claim() is None
    repo.reconcile(post, user, 'confirmed-19')
    assert repo.query('SELECT status,remote_id FROM studio_posts WHERE id=%s', (post,))[0] == {'status':'sent','remote_id':'confirmed-19'}


@pytest.mark.asyncio
async def test_pg_legacy_import_preserves_sqlite(repo, tmp_path):
    from azella.storage import Storage
    from azella.studio.__main__ import import_legacy
    from azella.backup import restore
    source = tmp_path/'bot.sqlite3'
    store = Storage(source)
    await store.connect()
    item = await store.add('movie', {'title':'Existing movie','director':'Original director'})
    await store.favorite(123, item)
    await store.close()
    original = source.read_bytes()
    report = import_legacy(repo, source, tmp_path/'backups')
    assert report['source_rows'] == 1 and report['inserted'] == 1
    assert source.read_bytes() == original
    assert repo.items()[0]['legacy_id'] == item
    assert repo.items()[0]['attributes']['director'] == 'Original director'
    assert import_legacy(repo, source, tmp_path/'backups')['inserted'] == 0
    restored = tmp_path/'restored.sqlite3'
    restore(report['snapshot'], restored)
    store = Storage(restored); await store.connect()
    assert len(await store.list_user('favorites', 123)) == 1
    await store.close()


@pytest.mark.asyncio
async def test_pg_http_auth_csrf_roles(repo, monkeypatch):
    from azella.studio.server import create_app
    repo.create_user('admin', 'correct horse battery')
    repo.create_user('viewer', 'viewer password here', 'viewer')
    async with TestClient(TestServer(create_app(repo))) as client:
        result = await client.get('/api/items')
        assert result.status == 401
        result = await client.post('/api/login', json={'username':'admin','password':'correct horse battery'})
        assert result.status == 200
        csrf = (await result.json())['csrf']
        assert 'HttpOnly' in result.headers['Set-Cookie'] and 'SameSite=Strict' in result.headers['Set-Cookie']
        assert (await client.post('/api/items',json={'kind':'movie','title':'Test'})).status == 403
        assert (await client.post('/api/items',json={'kind':'movie','title':'Test'},headers={'X-CSRF-Token':csrf})).status == 200
        assert (await client.post('/api/items',json={},headers={'X-CSRF-Token':csrf,'Origin':'https://evil.example'})).status == 403
        assert (await client.get('/api/items')).status == 200
        assert (await client.get('/')).headers['Content-Security-Policy'].startswith("default-src 'self'")
        await client.post('/api/logout',json={},headers={'X-CSRF-Token':csrf})
        result = await client.post('/api/login',json={'username':'viewer','password':'viewer password here'})
        csrf = (await result.json())['csrf']
        assert (await client.post('/api/items',json={'kind':'movie','title':'Forbidden'},headers={'X-CSRF-Token':csrf})).status == 403
        assert (await client.post('/api/ai',json={'question':'Посоветуй случайный фильм'},headers={'X-CSRF-Token':csrf})).status == 200
        assert (await client.post('/api/logout',json={},headers={'X-CSRF-Token':csrf})).status == 200
        assert (await client.get('/api/session')).status == 401


@pytest.mark.asyncio
async def test_sync_keeps_studio_recipe_category_when_telegram_edits_recipe(repo, tmp_path):
    import sqlite3

    from azella.storage import Storage
    from azella.studio.sync import sync_once

    database = tmp_path / 'catalog.sqlite'
    store = Storage(database)
    await store.connect()
    try:
        recipe_id = await store.add('recipe', {
            'title': 'Synthetic carrot soup',
            'ingredients': [{'name': 'Carrot', 'amount': '100', 'unit': 'g'}],
            'steps': 'Simmer.',
            'tags': ['original-tag'],
        })
    finally:
        await store.close()

    assert sync_once(repo, database)['conflicts'] == 0
    studio_item = repo.query("SELECT id FROM studio_items WHERE kind='recipe'")[0]['id']
    with repo.connection() as pg:
        tag_id = pg.execute("INSERT INTO studio_tags(name) VALUES('soup') RETURNING id").fetchone()['id']
        pg.execute('INSERT INTO studio_item_tags VALUES(%s,%s)', (studio_item, tag_id))

    with sqlite3.connect(database) as local:
        payload = json.loads(local.execute('SELECT payload FROM items WHERE id=?', (recipe_id,)).fetchone()[0])
        payload.update(description='Updated from Telegram.', tags=['new-tag'])
        local.execute('UPDATE items SET payload=? WHERE id=?', (json.dumps(payload), recipe_id))

    result = sync_once(repo, database)
    assert result['conflicts'] == 0
    assert repo.item(studio_item)['description'] == 'Updated from Telegram.'
    tags = repo.query(
        'SELECT t.name FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id ORDER BY t.name'
    )
    assert [row['name'] for row in tags] == ['new-tag', 'soup']
    with sqlite3.connect(database) as local:
        payload = json.loads(local.execute('SELECT payload FROM items WHERE id=?', (recipe_id,)).fetchone()[0])
        assert payload['tags'] == ['new-tag', 'soup']


def test_recipe_taxonomy_preview_is_read_only(repo):
    from azella.classify_recipes import preview

    actor = repo.create_user('taxonomy-admin', 'synthetic taxonomy password')
    item = repo.put({
        'kind': 'recipe',
        'title': 'Carrot soup',
        'attributes': {'ingredients': [{'name': 'Carrot', 'amount': '100', 'unit': 'g'}],
                       'steps': 'Simmer until soft.'},
        'tags': ['weekday'],
    }, actor)
    before = repo.item(item)
    first = preview(repo)
    assert first['total'] == 1
    assert first['categories'] == {'soup': 1}
    assert first['records'] == [{
        'id': item, 'categories': ['soup'], 'would_change': True, 'review': False,
    }]
    assert preview(repo) == first
    assert repo.item(item) == before
