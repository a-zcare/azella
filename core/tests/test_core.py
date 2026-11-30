from azella_core.core import card, tags, parse_entry

def test_tags_deduplicated():
    assert tags('place',['Море','море','пляжи']) == '#Места #Море #Пляж'

def test_place_no_duration():
    output=card('place',{'title':'Пляж','country':'Латвия','description':'Прогулка','tags':['Море']})
    assert 'Латвия' in output and 'Время посещения' not in output

def test_escaping():
    assert '&lt;script&gt;' in card('book',{'title':'<script>'})

def test_parse():
    assert parse_entry('Азелла\nАвтор: Тест')['author']=='Тест'
