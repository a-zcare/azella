"""Local, opt-in kitchen helpers. All SQLite work runs outside the event loop."""
import asyncio
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
import unicodedata
from zoneinfo import ZoneInfo

from azella_core.catalog_storage import reading, transaction

DDL = """
CREATE TABLE IF NOT EXISTS kitchen_pantry (
 user_id INTEGER NOT NULL, name TEXT NOT NULL, unit TEXT NOT NULL,
 amount TEXT NOT NULL, expires TEXT, PRIMARY KEY(user_id,name,unit));
CREATE TABLE IF NOT EXISTS kitchen_shopping (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL,
 unit TEXT NOT NULL, amount TEXT NOT NULL, checked INTEGER NOT NULL DEFAULT 0,
 UNIQUE(user_id,name,unit));
CREATE INDEX IF NOT EXISTS kitchen_shopping_user ON kitchen_shopping(user_id,id);
CREATE TABLE IF NOT EXISTS kitchen_actions (
 user_id INTEGER NOT NULL, request_key TEXT NOT NULL, PRIMARY KEY(user_id,request_key));
"""
CATEGORIES = {'movie', 'series', 'book', 'recipe', 'place'}


def folded(value):
    value = unicodedata.normalize('NFKC', str(value)).casefold().replace('ё', 'е').strip()
    if not value or len(value) > 120:
        raise ValueError('Invalid ingredient or interest')
    return ' '.join(value.split())


def quantity(amount, unit):
    unit = folded(unit) if str(unit).strip() else ''
    if len(unit) > 24:
        raise ValueError('Invalid unit')
    try:
        amount = Decimal(str(amount))
    except InvalidOperation as exc:
        raise ValueError('Invalid amount') from exc
    if not amount.is_finite() or not -6 <= amount.as_tuple().exponent <= 6 or amount <= 0 or amount > 1000000:
        raise ValueError('Invalid amount')
    aliases = {'kg': ('g', 1000), 'кг': ('g', 1000), 'g': ('g', 1), 'г': ('g', 1),
               'l': ('ml', 1000), 'л': ('ml', 1000), 'ml': ('ml', 1), 'мл': ('ml', 1)}
    unit, multiplier = aliases.get(unit, (unit, 1))
    return amount * multiplier, unit


def category(name):
    groups = [('vegetables', ('carrot', 'potato', 'onion', 'морков', 'карто', 'лук', 'томат')),
              ('meat', ('chicken', 'beef', 'pork', 'куриц', 'говяд', 'свинин')),
              ('fish', ('fish', 'salmon', 'рыб', 'лосос')),
              ('dairy', ('milk', 'cheese', 'butter', 'молок', 'сыр', 'масло')),
              ('grains', ('rice', 'oat', 'рис', 'круп', 'греч')),
              ('spices', ('salt', 'pepper', 'соль', 'перец'))]
    return next((label for label, words in groups if any(w in name for w in words)), 'other')


def bounded(value, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError('Invalid range')
    return value


class Kitchen:
    def __init__(self, path):
        self.path = path

    async def _call(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def pantry_set(self, user, name, amount, unit, expires=None):
        name = folded(name)
        amount, unit = quantity(amount, unit)
        if expires is not None:
            expires = date.fromisoformat(expires).isoformat()
        def write():
            with transaction(self.path) as db:
                exists = db.execute('SELECT 1 FROM kitchen_pantry WHERE user_id=? AND name=? AND unit=?', (user,name,unit)).fetchone()
                if not exists and db.execute('SELECT count(*) FROM kitchen_pantry WHERE user_id=?', (user,)).fetchone()[0] >= 200:
                    raise ValueError('Pantry limit reached')
                db.execute('INSERT INTO kitchen_pantry VALUES (?,?,?,?,?) ON CONFLICT(user_id,name,unit) DO UPDATE SET amount=excluded.amount,expires=excluded.expires', (user,name,unit,str(amount),expires))
        await self._call(write)

    async def pantry_list(self, user):
        def read():
            with reading(self.path) as db:
                return [dict(r) for r in db.execute('SELECT name,unit,amount,expires FROM kitchen_pantry WHERE user_id=? ORDER BY name LIMIT 200', (user,))]
        return await self._call(read)

    async def pantry_remove(self, user, name, unit):
        _, unit = quantity(1, unit)
        await self._delete('DELETE FROM kitchen_pantry WHERE user_id=? AND name=? AND unit=?', (user,folded(name),unit))

    async def _delete(self, sql, args):
        def write():
            with transaction(self.path) as db:
                return db.execute(sql, args).rowcount
        return await self._call(write)

    async def pantry_expire(self, user, today=None):
        today = date.fromisoformat(today).isoformat() if today else datetime.now(ZoneInfo('Europe/Riga')).date().isoformat()
        return await self._delete('DELETE FROM kitchen_pantry WHERE user_id=? AND expires IS NOT NULL AND expires<?', (user,today))

    async def pantry_clear(self, user):
        return await self._delete('DELETE FROM kitchen_pantry WHERE user_id=?', (user,))

    def _ingredients(self, db, ids, servings):
        bounded(servings, 1, 200)
        if not ids or len(ids) > 20:
            raise ValueError('Choose 1..20 recipes')
        result = {}
        for ident in ids:
            row = db.execute("SELECT payload FROM items WHERE id=? AND category='recipe'", (int(ident),)).fetchone()
            if not row:
                raise ValueError('Recipe not found')
            payload = json.loads(row[0])
            if not isinstance(payload,dict) or not payload.get('ingredients'):
                raise ValueError('Recipe has no structured ingredients')
            base = bounded(payload.get('servings', 1), 1, 1000)
            for ingredient in payload.get('ingredients', []):
                name = folded(ingredient['name'])
                raw = ingredient.get('amount', '')
                if raw in ('', None):
                    unit = ingredient.get('unit', '')
                    if unit not in ('', 'to taste'):
                        raise ValueError('Missing measured quantity')
                    amount = None
                else:
                    amount, unit = quantity(raw, ingredient['unit'])
                key = (name, unit)
                old = result.get(key, Decimal(0))
                result[key] = None if amount is None or old is None else old + amount * Decimal(servings) / Decimal(base)
        return result

    async def shopping_add(self, user, recipe_ids, servings, request_key):
        request_key = str(request_key)
        if not request_key or len(request_key) > 120:
            raise ValueError('Invalid action key')
        def write():
            with transaction(self.path) as db:
                if db.execute('SELECT 1 FROM kitchen_actions WHERE user_id=? AND request_key=?', (user,request_key)).fetchone():
                    return False
                ingredients = self._ingredients(db, recipe_ids, servings)
                for (name, unit), amount in ingredients.items():
                    row = db.execute('SELECT id,amount FROM kitchen_shopping WHERE user_id=? AND name=? AND unit=?', (user,name,unit)).fetchone()
                    if row:
                        db.execute('UPDATE kitchen_shopping SET amount=?,checked=0 WHERE id=?', ('' if amount is None or row['amount']=='' else str(Decimal(row['amount'])+amount),row['id']))
                    else:
                        if db.execute('SELECT count(*) FROM kitchen_shopping WHERE user_id=?', (user,)).fetchone()[0] >= 200:
                            raise ValueError('Shopping limit reached')
                        db.execute('INSERT INTO kitchen_shopping(user_id,name,unit,amount) VALUES (?,?,?,?)', (user,name,unit,'' if amount is None else str(amount)))
                if db.execute('SELECT count(*) FROM kitchen_actions WHERE user_id=?', (user,)).fetchone()[0] >= 10000:
                    raise ValueError('Action history limit reached')
                db.execute('INSERT INTO kitchen_actions VALUES (?,?)', (user,request_key))
                return True
        return await self._call(write)

    async def shopping_list(self, user, offset=0, limit=20):
        bounded(offset, 0, 100000)
        bounded(limit, 1, 20)
        def read():
            with reading(self.path) as db:
                rows = []
                for row in db.execute('SELECT * FROM kitchen_shopping WHERE user_id=? ORDER BY name,id LIMIT ? OFFSET ?', (user,limit,offset)):
                    own = db.execute('SELECT amount FROM kitchen_pantry WHERE user_id=? AND name=? AND unit=? AND (expires IS NULL OR expires>=?)', (user,row['name'],row['unit'],datetime.now(ZoneInfo('Europe/Riga')).date().isoformat())).fetchone()
                    item = dict(row)
                    item['needed'] = '' if row['amount']=='' else str(max(Decimal(0),Decimal(row['amount'])-(Decimal(own[0]) if own else 0)))
                    item['category'] = category(row['name'])
                    rows.append(item)
                return rows
        return await self._call(read)

    async def shopping_check(self, user, ident, checked=True):
        if not isinstance(checked, bool):
            raise ValueError('Invalid checked state')
        return await self._delete('UPDATE kitchen_shopping SET checked=? WHERE user_id=? AND id=?', (int(checked),user,ident))

    async def shopping_remove(self, user, ident):
        return await self._delete('DELETE FROM kitchen_shopping WHERE user_id=? AND id=?', (user,ident))

    async def shopping_clear(self, user):
        # Keep replay keys: an old callback must never recreate a cleared list.
        return await self._delete('DELETE FROM kitchen_shopping WHERE user_id=?', (user,))

    async def shopping_clear_checked(self, user):
        return await self._delete('DELETE FROM kitchen_shopping WHERE user_id=? AND checked=1', (user,))

    async def missing(self, user, recipe_id, servings=1):
        def read():
            with reading(self.path) as db:
                result = []
                for (name, unit), amount in self._ingredients(db,[recipe_id],servings).items():
                    own = db.execute('SELECT amount FROM kitchen_pantry WHERE user_id=? AND name=? AND unit=? AND (expires IS NULL OR expires>=?)', (user,name,unit,datetime.now(ZoneInfo('Europe/Riga')).date().isoformat())).fetchone()
                    needed = None if amount is None else max(Decimal(0), amount-(Decimal(own[0]) if own else 0))
                    if needed is None or needed:
                        result.append({'name':name,'unit':unit,'amount':'' if needed is None else str(needed)})
                return result
        return await self._call(read)

    async def preferences_get(self, user):
        def read():
            with reading(self.path) as db:
                row = db.execute('SELECT enabled,preferences FROM user_preferences WHERE user_id=?', (user,)).fetchone()
                return {'enabled':bool(row[0]),'preferences':json.loads(row[1])} if row else {'enabled':False,'preferences':{}}
        return await self._call(read)

    async def preferences_set(self, user, category, interests):
        if category not in CATEGORIES or not isinstance(interests, list) or len(interests)>30:
            raise ValueError('Invalid preferences')
        interests = list(dict.fromkeys(folded(x) for x in interests))
        def write():
            with transaction(self.path) as db:
                row = db.execute('SELECT preferences FROM user_preferences WHERE user_id=?',(user,)).fetchone()
                payload = json.loads(row[0]) if row else {}
                payload[category] = interests
                encoded = json.dumps(payload,ensure_ascii=False)
                if len(encoded.encode())>4096:
                    raise ValueError('Preferences too large')
                db.execute('INSERT INTO user_preferences(user_id,enabled,preferences) VALUES (?,1,?) ON CONFLICT(user_id) DO UPDATE SET enabled=1,preferences=excluded.preferences',(user,encoded))
        await self._call(write)

    async def preferences_delete(self, user):
        return await self._delete('DELETE FROM user_preferences WHERE user_id=?',(user,))

    async def recommend(self, user, category, limit=10):
        if category not in CATEGORIES:
            raise ValueError('Invalid category')
        bounded(limit,1,20)
        prefs = await self.preferences_get(user)
        if not prefs['enabled']:
            return []
        interests = prefs['preferences'].get(category,[])
        def read():
            with reading(self.path) as db:
                candidates=[]
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                ratings = 'community_ratings' in tables
                reviews = 'item_reviews' in tables
                favorites={r[0] for r in db.execute('SELECT item_id FROM favorites WHERE user_id=?',(user,))}
                scores={r[0]:r[1] for r in db.execute('SELECT item_id,score FROM community_ratings WHERE user_id=?',(user,))} if ratings else {}
                # Reviews are individually unique per user/item and only moderated
                # approvals influence recommendations. Pending text is never read.
                approved={r[0]:r[1] for r in db.execute(
                    "SELECT item_id,score FROM item_reviews WHERE user_id=? AND status='approved'", (user,)
                )} if reviews else {}
                community_reviews={}
                if reviews:
                    for review in db.execute("SELECT item_id,COUNT(*) n,AVG(score) average FROM item_reviews WHERE status='approved' GROUP BY item_id HAVING COUNT(*)>=2"):
                        # Require at least two distinct reviewers and cap the
                        # community signal so one review cannot dominate ranking.
                        confidence=min(review['n'],5)/5
                        community_reviews[review['item_id']]=(review['average'],confidence)
                for row in db.execute('SELECT id,title,payload FROM items WHERE category=? ORDER BY id LIMIT 5000',(category,)):
                    payload=json.loads(row['payload'])
                    tags = payload.get('tags', [])
                    ingredients = payload.get('ingredients', [])
                    hay=folded(' '.join([str(row['title']), *(str(tag) for tag in tags),
                                         *(str(item.get('name', '')) for item in ingredients if isinstance(item, dict))]))
                    matched = [term for term in interests
                               if re.search(r'(?<!\w)'+re.escape(term)+r'(?!\w)', hay)]
                    liked = row['id'] in favorites
                    legacy_rating = scores.get(row['id'])
                    review_score = approved.get(row['id'])
                    community_score = community_reviews.get(row['id'])
                    score=len(matched) + 2*liked
                    if legacy_rating is not None:
                        score += 3 * max(0, min(10, float(legacy_rating))) / 10
                    if review_score is not None:
                        score += 3 * max(0, min(5, float(review_score))) / 5
                    if community_score is not None:
                        score += max(-1.0,min(1.0,(float(community_score[0])-3.0)*0.5*community_score[1]))
                    if score:
                        reasons=[]
                        if matched: reasons.append('matches your selected interests: '+', '.join(matched[:3]))
                        if liked: reasons.append('you favorited this item')
                        if legacy_rating is not None or review_score is not None:
                            reasons.append('based on your rating or approved review')
                        if community_score is not None:
                            reasons.append('community rating from at least two approved reviews')
                        candidates.append({'id':row['id'],'title':row['title'],'score':score,
                                           'explanation':'; '.join(reasons)})
                return sorted(candidates,key=lambda x:(-x['score'],x['id']))[:limit]
        return await self._call(read)

    async def meal_plan(self, user, days=1, people=1, max_minutes=120, excluded=(), meals=('breakfast','lunch','dinner'), budget=None, favorite_products=()):
        if days not in (1,3,7):
            raise ValueError('Choose 1, 3 or 7 days')
        bounded(people,1,20)
        bounded(max_minutes,1,1440)
        if not meals or len(meals)>3 or any(m not in ('breakfast','lunch','dinner') for m in meals):
            raise ValueError('Invalid meals')
        favorite_products={folded(x) for x in favorite_products}
        if len(favorite_products)>100:
            raise ValueError('Too many favorite products')
        excluded={folded(x) for x in excluded}
        if len(excluded)>100:
            raise ValueError('Too many exclusions')
        if budget is not None:
            budget,_=quantity(budget,'currency')
        def read():
            with reading(self.path) as db:
                recipes=[]
                for row in db.execute("SELECT id,title,payload FROM items WHERE category='recipe' ORDER BY id LIMIT 5000"):
                    p=json.loads(row['payload'])
                    if p.get('preparation_minutes',p.get('minutes',1441))>max_minutes or any(folded(i['name']) in excluded for i in p.get('ingredients',[])):
                        continue
                    recipes.append((dict(row),p))
                recipes.sort(key=lambda entry:(-sum(folded(i['name']) in favorite_products for i in entry[1].get('ingredients',[])),entry[0]['id']))
                plan=[]
                for day in range(1,days+1):
                    for meal in dict.fromkeys(meals):
                        choices=[(r,p) for r,p in recipes if p.get('meal')==meal]
                        choice=choices[(day-1)%len(choices)] if choices else None
                        plan.append({'day':day,'meal':meal,'people':people,'recipe_id':choice[0]['id'] if choice else None,'title':choice[0]['title'] if choice else 'No matching catalog recipe'})
                return {'days':plan,'budget':str(budget) if budget is not None else None,'cost_verified':False,'unknown_cost':True,'notice':'Local catalog suggestions; prices are unverified. This is not a medical diet.'}
        return await self._call(read)

    async def forget(self, user):
        """Erase only this user's opt-in data; never touch catalog entries."""
        def write():
            with transaction(self.path) as db:
                for table in ('kitchen_pantry', 'kitchen_shopping', 'kitchen_actions', 'user_preferences'):
                    db.execute(f'DELETE FROM {table} WHERE user_id=?', (user,))
        await self._call(write)
