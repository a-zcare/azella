"""Conservative, deterministic recipe taxonomy. No network or mutations."""
import re
import math

CATEGORIES=('breakfast','lunch','dinner','snack','salad','soup','meat','fish','seafood','dessert','drink','quick','other')
WORDS={
 'breakfast':r'омлет\w*|яичниц\w*|сырник\w*|каша|каши|завтрак\w*|omelette|porridge',
 'snack':r'бутерброд\w*|сэндвич\w*|канапе|закуск\w*|sandwich\w*',
 'salad':r'салат\w*|винегрет\w*|salad\w*',
 'soup':r'суп(?:а|ы|ов|ом|е|чик\w*)?|борщ\w*|солянк\w*|рассольник\w*|soup\w*',
 'meat':r'куриц\w*|курин\w*|говядин\w*|свинин\w*|индейк\w*|баранин\w*|beef|chicken|pork',
 'fish':r'лосос\w*|семг\w*|форел\w*|треск\w*|скумбри\w*|тунец|тунц\w*|рыба|рыбы|рыбн\w*|salmon|cod',
 'seafood':r'кревет\w*|кальмар\w*|миди\w*|осьминог\w*|морепродукт\w*|shrimp\w*',
 'dessert':r'торт\w*|пирожн\w*|печень(?:е|я|ем|ю)|морожен\w*|десерт\w*|cake\w*|cookie\w*',
 'drink':r'смузи|лимонад\w*|коктейл\w*|компот\w*|напит\w*|smoothie\w*',
 'lunch':r'обед\w*|lunch', 'dinner':r'ужин\w*|dinner'}
ALIASES={'завтрак':'breakfast','обед':'lunch','ужин':'dinner','перекус':'snack','салаты':'salad','супы':'soup','мясо':'meat','рыба':'fish','морепродукты':'seafood','десерты':'dessert','напитки':'drink','быстро':'quick','разное':'other'}

def values(value):
    if isinstance(value,str):return re.split(r'[,;\n]',value)
    return value if isinstance(value,list) else []

def declared(payload):
    result=set()
    for key in ('meal','recipe_category','category_tag','categories','tags'):
        for value in values(payload.get(key)):
            if isinstance(value,str):
                value=value.strip().casefold().lstrip('#')
                value=ALIASES.get(value,value)
                if value in CATEGORIES:result.add(value)
    return result

def reliable_quick(p):
    value=p.get('preparation_minutes')
    try:
        n=float(value)
        return not isinstance(value,bool) and p.get('preparation_minutes_known',True) is True and math.isfinite(n) and 0<n<=30
    except (TypeError,ValueError,OverflowError):return False

def _classify_rules(payload,title=None):
    p=payload if isinstance(payload,dict) else {}
    def text(v):return v.casefold().replace('ё','е') if isinstance(v,str) else ''
    title=text(title if title is not None else p.get('title'))
    ingredients=required_ingredients(p)
    title=primary_text(title)
    title=re.sub(r'\b(?:рыбн\w*|fish|устричн\w*|oyster)\s+(?:соус\w*|sauce)\b','',title)
    context=text(p.get('description'))+' '+text(p.get('steps'))
    scores={};evidence={}
    for category,pattern in WORDS.items():
        pattern=r'\b(?:'+pattern+r')\b'
        hits=[]
        if re.search(pattern,title):hits.append(('title',.95))
        if category in ('meat','fish','seafood') and re.search(pattern,ingredients):hits.append(('ingredients',.9))
        if re.search(pattern,context):hits.append(('context',.35))
        # Explicit negations are not ingredient evidence.
        if re.search(r'\b(?:без|вместо|без добавления)\s+(?:'+WORDS[category]+r')\b',title+' '+ingredients):hits=[]
        scores[category]=max((s for _,s in hits),default=0)
        evidence[category]=[source for source,_ in hits]
    existing=declared(p)
    selected={c for c,s in scores.items() if s>=.85}|(existing-{'quick','other'})
    if reliable_quick(p):selected.add('quick');scores['quick']=1
    if not selected:selected={'other'}
    return dict(categories=[c for c in CATEGORIES if c in selected],scores=scores,evidence=evidence,review=selected=={'other'},version=1)

# Taxonomy extensions are data, shared by migration and Telegram filtering.
CATEGORIES=CATEGORIES[:-1]+('sauce','side','bakery','other')
WORDS.update({
 'sauce':r'соус\w*|подлив\w*|заправк\w*|песто|аджик\w*|ткемали|бешамель|майонез\w*|хумус|sauce|pesto|hummus',
 'side':r'гарнир\w*|пюре|ризотто|рисотто|risotto|картофель\w*|гречк\w*|гречнев\w*|кускус|булгур\w*|couscous',
 'bakery':r'хлеб\w*|булоч\w*|булк\w*|пирог\w*|пирожк\w*|лепешк\w*|круассан\w*|фокачч\w*|чиабатт\w*|bread|focaccia|croissant\w*',
})
WORDS['breakfast']+=r'|шакшук\w*|shakshuka|панкейк\w*|pancake\w*|блин(?:ы|чики|чик\w*|ов)?|олад\w*|вафл\w*|гранол\w*'
WORDS['dessert']+=r'|тирамису|tiramisu|чизкейк\w*|брауни|brownie\w*|суфле|пудинг\w*|безе|зефир\w*|желе|трюфел\w*|конфет\w*'
WORDS['drink']+=r'|морс\w*|кисел\w*|квас\w*|какао|кофе|латте|чай|чая|tea|coffee|lemonade'
WORDS['meat']+=r'|котлет\w*|тефтел\w*|фрикадел\w*|шашлык\w*|бекон\w*|ветчин\w*|bacon'
WORDS['snack']+=r'|брускетт\w*|bruschetta|тост\w*|гренк\w*|рулетик\w*'
ALIASES.update({'соусы':'sauce','соус':'sauce','гарниры':'side','гарнир':'side','выпечка':'bakery','sauces':'sauce','side dish':'side','baking':'bakery'})

def classify(payload,title=None):
    """Version 2: dish identity, corroborated context and explicit heading guards."""
    p=payload if isinstance(payload,dict) else {}
    def text(v):
        if isinstance(v,list):return ' '.join(text(x) for x in v)
        return v.casefold().replace('ё','е') if isinstance(v,str) else ''
    name=text(title if title is not None else p.get('title')).strip()
    rows=p.get('ingredients',[])
    ingredient_text=' '.join(text(v.get('name')) if isinstance(v,dict) else text(v) for v in rows) if isinstance(rows,list) else text(rows)
    ingredient_text=required_ingredients(p)
    context=text(p.get('description'))+' '+text(p.get('steps'))
    result=_classify_rules(p,title)
    selected=set(result['categories'])-{'other'}
    declared_categories=declared(p)-{'quick','other'}
    heading_name=name.strip(' :🍳📦')
    section_title=heading_name in set(ALIASES)|set(CATEGORIES)|{'рецепты','каталог рецептов','десерт','напиток'} or bool(re.fullmatch(r'(?:[а-яa-z-]+\s+){0,2}(?:кухня|cuisine)',heading_name))
    heading=section_title and not ingredient_text.strip() and not text(p.get('steps')).strip()
    def assign(category,score,reason):
        selected.add(category);result['scores'][category]=score
        result['evidence'].setdefault(category,[]).append(reason)
    def match(pattern,value):return bool(re.search(r'\b(?:'+pattern+r')\b',value))
    # Named international dishes identify a meal, without inventing ingredients.
    if match(r'карбонара|carbonara|ньокки|gnocchi|паста|лазанья|lasagna|плов|paella|паэлья|пельмени|манты|рагу',name):
        for category in ('lunch','dinner'):assign(category,.95,'dish_name')
    if match(r'севиче|ceviche',name):assign('snack',.9,'dish_name')
    # Weak prose becomes actionable only with an independent ingredient family.
    combinations=[('breakfast',r'яйц\w*',r'жар\w*|сковород\w*|запек\w*'),
                  ('bakery',r'мук\w*',r'замес\w*|тест\w*'),
                  ('drink',r'ягод\w*|фрукт\w*',r'процед\w*|напит\w*'),
                  ('sauce',r'(?!)',r'(?!)')]
    for category,ingredient,method in combinations:
        if match(ingredient,ingredient_text) and match(method,context) and match(WORDS[category],context):assign(category,.86,'ingredients+preparation')
    if not standalone_sauce(name):
        selected.discard('sauce')
        result['evidence'].setdefault('sauce',[]).append('not_standalone_sauce')
    if 'seafood' in selected and 'drink' not in declared_categories:selected.discard('drink')
    if 'sauce' in selected:
        for category in ('drink','dessert','side'):
            if category not in declared_categories:selected.discard(category)
    # Generic cutlets can be vegetable; require a meat ingredient or explicit meat title.
    if match(r'котлет\w*|тефтел\w*|фрикадел\w*',name) and not match(r'кур\w*|говя\w*|свин\w*|мяс\w*|индей\w*|beef|pork|chicken',name+' '+ingredient_text):
        if 'meat' not in declared_categories:selected.discard('meat')
    for category,reason in title_combinations(name).items():assign(category,.9,reason)
    if heading:
        selected=set()
        result['evidence']['other']=['section_title_without_recipe_data']
    if not selected:selected={'other'}
    result['suppressed']=[c for c,s in result['scores'].items() if s>=.85 and c not in selected]
    result.update(categories=[c for c in CATEGORIES if c in selected],version=4,review=heading or selected=={'other'},record_type='heading' if heading else 'recipe')
    return result


# Identity evidence excludes pairings, substitutions and optional ingredient rows.
OPTIONAL=r'по желанию|опциональн\w*|необязательн\w*|optional|для подачи|для украшения|для гарнира|или вместо|можно заменить|на выбор|подавать с|подайте с'

def primary_text(value):
    value=value.casefold().replace('ё','е') if isinstance(value,str) else ''
    value=re.sub(r'\([^)]*(?:'+OPTIONAL+r')[^)]*\)','',value)
    value=re.sub(r'\b(?:с|со|with)\s+[^,;]*(?:по желанию|optional)[^,;]*','',value)
    return re.split(r'\b(?:'+OPTIONAL+r')\b',value,maxsplit=1)[0]

def required_ingredients(p):
    rows=p.get('ingredients',[])
    if isinstance(rows,str):rows=rows.splitlines()
    if not isinstance(rows,list):rows=[]
    if not rows and isinstance(p.get('ingredients_text'),str):rows=p['ingredients_text'].splitlines()
    result=[]
    for row in rows:
        if isinstance(row,dict):
            if row.get('optional') is True or row.get('required') is False:continue
            value=' '.join(str(row.get(k,'')) for k in ('name','notes','note','role'))
        elif isinstance(row,str):value=row
        else:continue
        value=value.casefold().replace('ё','е')
        if re.search(OPTIONAL,value):continue
        # Condiments carry no evidence for animal-protein categories.
        if re.search(r'соус\w*|sauce|бульон\w*|stock|приправа\w*',value):continue
        result.append(value)
    return ' '.join(result)

def standalone_sauce(name):
    name=primary_text(name)
    # Sauce after a dish/with/in is a component, never the recipe identity.
    if re.search(r'\b(?:в|под|с|со|with|in)\s+[^,]*\b(?:'+WORDS['sauce']+r')\b',name):return False
    if re.match(r'^(?:соус|sauce)\b',name):return True
    head=re.split(r'\b(?:для|к|из|с|со|with|for)\b',name,maxsplit=1)[0]
    if not re.search(r'\b(?:'+WORDS['sauce']+r')\b',head):return False
    other=r'кур\w*|паста|карбонар\w*|шакшук\w*|лазан\w*|карри|тартар|коктейл\w*|милкшейк\w*|салат\w*|рис|рыба|лосос\w*|котлет\w*'
    # Tartar sauce itself is a sauce; beet/fish tartare is a dish.
    head=re.sub(r'соус\s+тартар','соус',head)
    return not re.search(r'\b(?:'+other+r')\b',head)

WORDS['dessert']+=r'|пончик\w*|донат\w*|donut\w*|doughnut\w*|кекс\w*|маффин\w*|muffin\w*|панна[ -]?котт\w*|panna cotta|крем[ -]брюле'
WORDS['bakery']+=r'|пончик\w*|донат\w*|donut\w*|doughnut\w*|кекс\w*|маффин\w*|muffin\w*|mug cake|сосиск\w* в тесте|сосиск\w* в слоен\w* тесте'
WORDS['breakfast']+=r'|драник\w*|дранник\w*|hash browns|скрэмбл|скрембл'
WORDS['snack']+=r'|начос|nachos|тартар|буррат\w*|burrata|сосиск\w* в тесте|сосиск\w* в слоен\w* тесте'
WORDS['meat']+=r'|прошутто|prosciutto|сосиск\w*'
WORDS['drink']+=r'|милкшейк\w*|milkshake\w*|раф|матча|маття|капучино|каппучино|эспрессо|мохито|mojito|айран|ласси|lassi'

# Additional dish families and aliases for taxonomy v4.
WORDS['drink']+=r'|глинтвейн\w*|mulled wine|hot toddy|бомбардино|bombardino|сидр\w*|пунш\w*|сбитен\w*|эгг[ -]?ног|eggnog|горяч\w* (?:маслян\w* ром|шоколад\w*|молок\w*)'
WORDS['dessert']+=r'|крамбл\w*|crumble|медовик\w*|наполеон\w*|мусс\w*|mousse|шоколадн\w* колбаск\w*'
WORDS['bakery']+=r'|слойк\w*|багет\w*|конвертик\w* из лаваша|\w+ в слоен\w* тесте'
WORDS['breakfast']+=r'|овсянк\w*|менемен|menemen|яйца маяк|яйца чылбыр|яйца чилбыр|cilbir'
WORDS['meat']+=r'|свин\w*|утиная|утиную|утиной|утка|утки|duck'
WORDS['snack']+=r'|сырн\w* (?:палочк\w*|шарик\w*)|саганаки|saganaki|халуми|халлуми|halloumi|камамбер\w*|фета|фетой|аранчини|arancini|хрустящ\w* нут'
WORDS['side']+=r'|аджапсандал\w*|батат\w*|фаршированн\w* шампиньон\w*|шампиньон\w* в сливках|кукуруз\w* с сыром|баклажан\w* с моцарелл\w*'


def title_combinations(name):
    """Compound identities: both terms must belong to the recipe title, not prose."""
    name=primary_text(name)
    found={}
    if standalone_sauce(name):return found
    def hit(pattern):return bool(re.search(r'\b(?:'+pattern+r')\b',name))
    if hit(r'яблок\w*|груш\w*|апельсин\w*|банан\w*|клубник\w*|ананас\w*') and hit(r'карамел\w*|мед\w*|крем\w*|маскарпоне|шоколад\w*|запеченн\w*'):
        # A fruit pairing must not turn a cheese/duck/main dish into dessert.
        if not hit(r'утк\w*|утин\w*|сыр\w*|бри|буррат\w*|фет\w*|камамбер\w*|халуми|батат\w*|багет\w*|овсянк\w*|салат\w*'):found['dessert']='fruit_sweet_identity'
    if hit(r'рис|бибимбап|bibimbap|лапш\w*|равиоли|ravioli|буррито|burrito'):
        found.update(lunch='main_dish_identity',dinner='main_dish_identity')
    if hit(r'рис') and not hit(r'буррито|burrito'):found['side']='rice_dish_identity'
    if hit(r'багет\w*|конвертик\w* из лаваша'):found['snack']='bread_snack_identity'
    if hit(r'яйца') and hit(r'маяк|чылбыр|чилбыр|турецк\w*|корейск\w*'):found['breakfast']='egg_dish_identity'
    return found
