import json
import pytest
from azella_core.catalog import normalize
from azella_core.core import card
from azella.recipes import parse_recipe_text, missing_ingredients, find_by_ingredients
from azella_core.search import SearchIndex
from azella.storage import Storage
from azella.recipe_ui import render_recipe


def recipe(**kwargs):
    return dict(title='Суп', ingredients=[{'name':'Морковь','amount':'0.5','unit':'kg'},
        {'name':'Ūdens','amount':'1','unit':'l'}],servings=2,preparation_minutes=30,
        steps='Нарезать и варить.',tags=['Суп'],**kwargs)


def test_recipe_validation_preserves_sources_and_media():
    data=normalize('recipe',recipe(file_id='synthetic-file',source='https://example.org/soup',
                                  source_chat_id=-100,custom={'keep':True}))
    assert data['ingredients'][0]['amount']=='500'
    assert data['ingredients'][0]['unit']=='g'
    assert data['ingredients'][1]['amount']=='1000'
    assert data['ingredients'][1]['unit']=='ml'
    assert data['source_chat_id']==-100 and data['custom']=={'keep':True}
    assert data['file_id']=='synthetic-file'
    assert normalize('recipe',data)==data
    rendered=card('recipe',data)
    assert 'Морковь 500 г' in rendered and 'Порции: 2' in rendered
    assert '#Рецепты' in rendered and 'https://example.org/soup' in rendered
    assert '<a href' not in rendered


@pytest.mark.parametrize('field,value',[
    ('ingredients',[]),('ingredients',[{'name':'Salt','amount':'NaN','unit':'g'}]),
    ('ingredients',[{'name':'Salt','amount':'1e-99999999','unit':'g'}]),
    ('ingredients',[{'name':'Salt','amount':'-1','unit':'g'}]),
    ('ingredients',[{'name':'Salt','amount':'1','unit':'cup'}]),
    ('ingredients',[{'name':'Salt','amount':'','unit':'g'}]),
    ('servings',True),('servings',0),('servings',1.5),('preparation_minutes',-1),
    ('steps',[]),('tags',[{}])])
def test_invalid_recipes(field,value):
    data=recipe();data[field]=value
    with pytest.raises(ValueError): normalize('recipe',data)


def test_parser_unicode_ingredient_matching_and_no_assumptions():
    data=parse_recipe_text('Суп\nингредиент: Морковь | 500 | г\ningredient: Ūdens | 1 | l\nпорции: 2\nвремя: 30\nшаги: Варить\nисточник: example.org\nтеги: быстро, суп')
    assert data['servings']==2 and data['preparation_minutes']==30
    assert missing_ingredients(data,['UDENS'])==['Морковь']
    assert missing_ingredients(data,[])==['Морковь','Ūdens']
    rows=[{'id':1,'category':'recipe','title':data['title'],'payload':json.dumps(data)}]
    assert find_by_ingredients(rows,['морковь'])[0]['missing_ingredients']==['Ūdens']
    assert not find_by_ingredients(rows,[])
    assert not find_by_ingredients(rows,['морковь'],max_missing=0)
    assert not find_by_ingredients(rows,['морковь'],limit=0)


def test_fractional_ingredient_quantities_are_normalized_and_scaled():
    payload=recipe()
    payload['ingredients']=[{'name':'oil','amount':'1/2','unit':'tbsp'},
                            {'name':'milk','amount':'1½','unit':'ml'}]
    data=normalize('recipe',payload)
    assert [entry['amount'] for entry in data['ingredients']]==['0.5','1.5']


def test_missing_import_metadata_stays_unknown_through_normalization_and_cards():
    draft={'title':'Synthetic imported recipe','category':'recipe',
           'ingredients':[{'name':'Rice','amount':'100','unit':'g'}]}
    data=normalize('recipe',draft)
    assert data['servings']==1 and data['servings_known'] is False
    assert data['preparation_minutes']==0 and data['preparation_minutes_known'] is False
    assert normalize('recipe',data)==data
    assert 'Порции:' not in card('recipe',data)
    assert 'Минут:' not in card('recipe',data)
    row={'title':data['title'],'payload':json.dumps(data,ensure_ascii=False)}
    rendered='\n'.join(render_recipe(row,'ru'))
    assert 'Порции:' not in rendered
    assert 'Время приготовления:' not in rendered


def test_unknown_recipe_category_is_preserved_for_manual_classification():
    data=normalize('recipe',recipe(meal='holiday-special'))
    assert data['meal']=='holiday-special'
    assert data['ingredients'][0]['name']=='Морковь'


async def test_storage_recipe_existing_catalog_favorites_and_duplicates(tmp_path):
    store=Storage(tmp_path/'catalog.db');await store.connect()
    try:
        old=await store.add('movie',{'title':'Existing','file_id':'preserved-photo','source':'original'})
        ident=await store.add('recipe',recipe())
        assert (await store.search(query='udens',categories={'recipe'}))[0]['id']==ident
        assert (await store.search(query='МОРКОВЬ'))[0]['id']==ident
        assert not await store.is_duplicate('recipe',dict(recipe(),title=' суп '))
        copy=await store.add('recipe',dict(recipe(),title='СУП'))
        assert copy!=ident
        await store.favorite(123,ident)
        assert (await store.list_user('favorites',123))[0]['id']==ident
        assert (await store.random(123,'recipe'))['id'] in (ident,copy)
        assert {x['id'] for x in await store.recipes_by_ingredients(['udens'])}=={ident,copy}
        assert not await store.recipes_by_ingredients(['unknown'])
        assert json.loads((await store.get(old))['payload'])['file_id']=='preserved-photo'
        await store.bind_topic('recipe',777)
        assert (await store.topic_bindings())[777]=='recipe'
    finally: await store.close()


def test_thousands_index_bounded_unicode_search():
    data=normalize('recipe',recipe())
    rows=[dict(id=i,category='recipe',title=f'Soup {i}',payload=json.dumps(data)) for i in range(3000)]
    index=SearchIndex(rows)
    assert len(index.find('udens',categories={'recipe'},limit=7))==7
    assert len(index.find('',limit=99999))==1000
    assert len(find_by_ingredients(rows,['морковь'],limit=99999))==100
    assert len(find_by_ingredients(rows,['морковь'],limit=150,max_limit=1000))==150


async def test_uncategorized_recipes_keep_their_legacy_metadata(tmp_path):
    from azella.recipe_ui import catalog

    store = Storage(tmp_path / 'recipes.sqlite')
    await store.connect()
    try:
        known = await store.add('recipe', dict(recipe(), title='Categorized', tags=['#Супы']))
        unknown = await store.add('recipe', dict(recipe(), title='Uncategorized', tags=['seasonal']))
        await store.add('recipe', dict(recipe(), title='Archived', tags=[], _studio_archived=True))

        rows, total = catalog(store.path, 42, mode='other')
        assert total == 1
        assert [row['id'] for row in rows] == [unknown]
        assert json.loads(rows[0]['payload'])['tags'] == ['seasonal']
        assert [row['id'] for row in catalog(store.path, 42, mode='soup')[0]] == [known]
    finally:
        await store.close()


async def test_recipe_taxonomy_filters_use_saved_tags_and_known_time(tmp_path):
    from azella.recipe_ui import catalog

    store = Storage(tmp_path / 'recipes.sqlite')
    await store.connect()
    try:
        sauce = await store.add('recipe', dict(recipe(), title='Homemade pesto', tags=['#Соус']))
        side = await store.add('recipe', dict(recipe(), title='Mashed peas', tags=['Piedevas']))
        bakery = await store.add('recipe', dict(recipe(), title='Flatbread', tags=['Bakery']))
        quick = await store.add('recipe', dict(recipe(), title='Short prep', preparation_minutes=12))
        unknown_time = await store.add(
            'recipe', dict(recipe(), title='Unknown prep', preparation_minutes=12, preparation_minutes_known=False)
        )

        def ids(mode):
            return {row['id'] for row in catalog(store.path, 42, mode)[0]}

        assert ids('sauce') == {sauce}
        assert ids('side') == {side}
        assert ids('bakery') == {bakery}
        assert not ids('other').intersection({sauce, side, bakery})
        assert quick in ids('quick')
        assert unknown_time not in ids('quick')
    finally:
        await store.close()


async def test_recipe_listing_preserves_filters_on_previous_page(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from azella import recipe_ui

    app = SimpleNamespace(store=SimpleNamespace(path='unused'))
    message = object()
    send = AsyncMock()
    monkeypatch.setattr(recipe_ui, 'catalog', lambda *_args: ([], 32))
    monkeypatch.setattr(recipe_ui, 'send', send)

    await recipe_ui.listing(app, message, 42, {'mode': 'search', 'query': 'soup', 'offset': 8})

    buttons = send.await_args.args[-1]
    assert buttons[0] == [
        ('← Назад', 'list', {'mode': 'search', 'query': 'soup', 'offset': 0, 'lang': 'ru'})
    ]


def test_recipe_sources_are_private_in_the_detail_card():
    source = 'https://t.me/example_public_catalog/12'
    data = recipe(source=source, source_url=source, url=source, notes='Keep this note.')
    rendered = '\n'.join(render_recipe({'title': data['title'], 'payload': data}))
    assert source not in rendered
    assert 'Keep this note.' in rendered
    assert data['source'] == source


@pytest.mark.parametrize('source', [
    'https://t.me/c/100001/13',
    'https://telegram.me/JOINCHAT/fixture',
    'https://telegram.dog/%2Bfixture',
    'tg://join?invite=fixture',
    'https://name:fixture@example.org/soup',
])
def test_recipe_caption_keeps_public_attribution_without_internal_links(source):
    from azella.telegram_caption import build

    public_url = 'https://example.org/soup'
    item = {
        'kind': 'recipe',
        'title': 'Synthetic soup',
        'attributes': recipe(source=source, source_url=public_url),
        'sources': [{'url': source, 'attribution': 'Example contributor'}],
    }
    result = build(item, attributions=['Photo by Example contributor'])
    assert result['valid']
    assert result['mandatory_sources'] == [
        'Example contributor', public_url, 'Photo by Example contributor',
    ]
    assert source not in result['caption']
    assert item['attributes']['source'] == source


def test_deterministic_recipe_taxonomy_uses_dish_identity():
    from azella.recipe_categories import classify

    soup = {'ingredients': [{'name': 'Carrot'}, {'name': 'Chicken', 'optional': True}]}
    assert classify(soup, 'Carrot soup')['categories'] == ['soup']
    sauce = classify({'ingredients': [{'name': 'Garlic'}]}, 'Garlic sauce')
    assert sauce['categories'] == ['sauce']
    assert classify({}, 'Unknown preparation')['review']
