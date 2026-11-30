"""Validated recipe metadata in the existing catalogue; no network or AI calls."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re
import heapq

from azella_core.search import fold

_UNITS = {'г':'g','гр':'g','g':'g','кг':'kg','kg':'kg','мл':'ml','ml':'ml','л':'l','l':'l',
          'шт':'piece','шт.':'piece','pcs':'piece','piece':'piece','ч.л.':'tsp','tsp':'tsp',
          'ст.л.':'tbsp','tbsp':'tbsp','':'','по вкусу':'to taste','to taste':'to taste'}

_FRACTIONS = {'½':Decimal('0.5'),'⅓':Decimal('0.333333'),'⅔':Decimal('0.666667'),
              '¼':Decimal('0.25'),'¾':Decimal('0.75'),'⅕':Decimal('0.2'),
              '⅖':Decimal('0.4'),'⅗':Decimal('0.6'),'⅘':Decimal('0.8'),
              '⅙':Decimal('0.166667'),'⅚':Decimal('0.833333'),'⅛':Decimal('0.125'),
              '⅜':Decimal('0.375'),'⅝':Decimal('0.625'),'⅞':Decimal('0.875')}

DISPLAY_UNITS = {'g':'г','kg':'кг','ml':'мл','l':'л','piece':'шт.',
                 'tsp':'ч. л.','tbsp':'ст. л.','to taste':'по вкусу'}


def display_unit(unit):
    """Translate normalized storage units only at the presentation boundary."""
    value=str(unit or '').strip().casefold()
    return DISPLAY_UNITS.get(value,value)


def display_ingredients_text(value):
    """Render legacy ingredient text without changing the stored source."""
    import re
    text=str(value or '')
    aliases={'kg':'кг','g':'г','ml':'мл','l':'л','piece':'шт.',
             'tsp':'ч. л.','tbsp':'ст. л.'}
    pattern=re.compile(r'(?i)(?<!\w)(kg|g|ml|l|piece|tsp|tbsp)(?!\w)')
    text=pattern.sub(lambda m:aliases[m.group(1).casefold()],text)
    return re.sub(r'(?i)(?<!\w)to taste(?!\w)','по вкусу',text)


def parse_amount(value):
    """Parse common exact recipe quantities such as 1/2, 1 1/2 and ½."""
    raw = str(value).strip().replace(',', '.')
    if raw in _FRACTIONS:
        return _FRACTIONS[raw]
    if re.fullmatch(r'\d+\s+\d+/\d+', raw):
        whole, fraction = raw.split()
        numerator, denominator = fraction.split('/')
        if int(denominator) == 0:
            raise InvalidOperation
        return Decimal(whole) + (Decimal(numerator) / Decimal(denominator)).quantize(Decimal('0.000001'))
    if re.fullmatch(r'\d+/\d+', raw):
        numerator, denominator = raw.split('/')
        if int(denominator) == 0:
            raise InvalidOperation
        return (Decimal(numerator) / Decimal(denominator)).quantize(Decimal('0.000001'))
    if len(raw) == 2 and raw[1] in _FRACTIONS and raw[0].isdigit():
        return Decimal(raw[0]) + _FRACTIONS[raw[1]]
    if len(raw) > 2 and raw[:-1].isdigit() and raw[-1] in _FRACTIONS:
        return Decimal(raw[:-1]) + _FRACTIONS[raw[-1]]
    return Decimal(raw)


def normalize_recipe(payload):
    result = deepcopy(payload)
    ingredients = result.get('ingredients')
    if not isinstance(ingredients, list) or not 1 <= len(ingredients) <= 100:
        raise ValueError('Recipe needs 1–100 structured ingredients')
    normalized = []
    for entry in ingredients:
        if not isinstance(entry, dict):
            raise ValueError('Invalid ingredient')
        name = entry.get('name')
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValueError('Invalid ingredient name')
        unit = entry.get('unit', '')
        if not isinstance(unit, str) or unit.strip().casefold() not in _UNITS:
            raise ValueError('Unsupported ingredient unit')
        unit = _UNITS[unit.strip().casefold()]
        raw = entry.get('amount', '')
        amount = ''
        if raw not in ('', None):
            if isinstance(raw, bool) or len(str(raw)) > 32:
                raise ValueError('Invalid ingredient amount')
            try:
                value = parse_amount(raw)
            except InvalidOperation as exc:
                raise ValueError('Invalid ingredient amount') from exc
            if not value.is_finite() or not -6 <= value.as_tuple().exponent <= 6 or not 0 < value <= 1000000:
                raise ValueError('Invalid ingredient amount')
            if unit in ('kg', 'l'):
                value *= 1000
                unit = {'kg':'g','l':'ml'}[unit]
            amount = format(value.normalize(), 'f')
        elif unit not in ('', 'to taste'):
            raise ValueError('Quantity required for measured ingredient')
        normalized.append(dict(entry, name=name.strip(), amount=amount, unit=unit))
    result['ingredients'] = normalized
    result['ingredients_text'] = '\n'.join(' '.join(x for x in (i['name'], i['amount'], i['unit']) if x) for i in normalized)
    for key, default, maximum in (('servings',1,1000),('preparation_minutes',0,10080)):
        # Keep a stable numeric fallback for older calculations, while carrying
        # whether the source actually supplied the fact. This prevents imported
        # drafts from presenting an invented serving count or cooking time.
        known_key = key + '_known'
        known = result.get(known_key, key in payload)
        if not isinstance(known, bool):
            raise ValueError('Invalid recipe ' + known_key)
        raw = result.get(key, default)
        if isinstance(raw, bool) or not re.fullmatch(r'\d{1,5}', str(raw)):
            raise ValueError('Invalid recipe '+key)
        value = int(raw)
        if not (1 if key == 'servings' else 0) <= value <= maximum:
            raise ValueError('Invalid recipe '+key)
        result[key] = value
        result[known_key] = known
    meal = result.get('meal', '')
    if not isinstance(meal,str) or len(meal)>64:
        raise ValueError('Invalid meal category')
    steps = result.get('steps', '')
    if not isinstance(steps, str) or len(steps) > 12000:
        raise ValueError('Invalid recipe steps')
    result['steps'] = steps.strip()
    tags = result.get('tags', [])
    if isinstance(tags, str):
        tags = re.split(r'[,;\n]', tags)
    if not isinstance(tags, list) or len(tags) > 30 or any(not isinstance(t,str) or len(t)>64 for t in tags):
        raise ValueError('Invalid recipe tags')
    result['tags'] = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
    return result


def parse_recipe_text(text):
    """Title then fields; ingredient: name | amount | unit (repeat as needed)."""
    from azella_core.core import parse_entry
    result = parse_entry(text)
    aliases = {'порции':'servings','servings':'servings','время':'preparation_minutes',
               'minutes':'preparation_minutes','шаги':'steps','steps':'steps','источник':'source',
               'source':'source','приём пищи':'meal','meal':'meal'}
    ingredients = []
    for line in text.splitlines()[1:]:
        if ':' not in line:
            continue
        key, value = (p.strip() for p in line.split(':',1))
        if key.casefold() in ('ингредиент','ingredient'):
            parts = [p.strip() for p in value.split('|')]
            if len(parts) != 3:
                raise ValueError('Ingredient format: name | amount | unit')
            ingredients.append(dict(zip(('name','amount','unit'),parts)))
        elif key.casefold() in aliases:
            result[aliases[key.casefold()]] = value
    result['ingredients'] = ingredients
    return normalize_recipe(result)


def missing_ingredients(recipe, available):
    """Names only: never infer pantry quantities or assume staple ingredients."""
    have = {fold(x).strip() for x in available if isinstance(x,str) and x.strip()}
    return [i['name'] for i in recipe.get('ingredients',[]) if fold(i['name']) not in have]


def find_by_ingredients(rows, available, *, limit=20, max_missing=None, max_limit=100):
    import json
    if type(max_limit) is not int or not 1<=max_limit<=10000:
        raise ValueError('Invalid ingredient search result bound')
    limit = max(0,min(int(limit),max_limit))
    if not limit:
        return []
    have = {fold(x).strip() for x in available if isinstance(x,str) and x.strip()}
    if not have:
        return []
    def candidates():
        for row in rows:
            if row['category'] != 'recipe':
                continue
            data = json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
            names = {fold(i['name']) for i in data.get('ingredients',[])}
            overlap = len(names & have)
            missing = missing_ingredients(data,have)
            if overlap and (max_missing is None or len(missing) <= max_missing):
                yield dict(row,missing_ingredients=missing,matched_ingredients=overlap)
    return heapq.nsmallest(limit, candidates(), key=lambda r:(len(r['missing_ingredients']),-r['matched_ingredients'],r['id']))
