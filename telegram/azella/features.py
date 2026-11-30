"""Opt-in community extensions reusing existing catalog IDs and club poll tables."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import hashlib
from pathlib import Path
import secrets
import time
from zoneinfo import ZoneInfo

from azella_core.catalog_storage import transaction, reading

FLAGS = ('recipes','kitchen','shopping','recommendations','mealplan','polls','events',
         'reminders','reviews','achievements','multilingual','ai_metrics','recipe_import','ai_quick','substitutions','stickers')
DDL = '''
CREATE TABLE IF NOT EXISTS group_poll_scope (poll_id INTEGER PRIMARY KEY REFERENCES club_polls(id),chat_id INTEGER NOT NULL,topic_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS group_poll_requests (chat_id INTEGER NOT NULL,request_key TEXT NOT NULL,poll_id INTEGER NOT NULL REFERENCES club_polls(id),fingerprint TEXT NOT NULL,PRIMARY KEY(chat_id,request_key));
CREATE TABLE IF NOT EXISTS social_events (id INTEGER PRIMARY KEY,title TEXT NOT NULL,starts_at TEXT NOT NULL,location TEXT NOT NULL,description TEXT NOT NULL,chat_id INTEGER NOT NULL,topic_id INTEGER NOT NULL,owner_id INTEGER NOT NULL,UNIQUE(chat_id,topic_id,title,starts_at));
CREATE TABLE IF NOT EXISTS event_rsvp (event_id INTEGER NOT NULL REFERENCES social_events(id),user_id INTEGER NOT NULL,answer TEXT NOT NULL CHECK(answer IN ('yes','maybe','no')),reminder INTEGER NOT NULL DEFAULT 0,delivery TEXT NOT NULL DEFAULT 'pending',PRIMARY KEY(event_id,user_id));
CREATE INDEX IF NOT EXISTS events_due ON social_events(starts_at,id);
CREATE TABLE IF NOT EXISTS item_reviews (item_id INTEGER NOT NULL REFERENCES items(id),user_id INTEGER NOT NULL,score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),PRIMARY KEY(item_id,user_id));
CREATE INDEX IF NOT EXISTS reviews_moderation ON item_reviews(status,item_id);
CREATE TABLE IF NOT EXISTS feature_actions (token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,topic_id INTEGER NOT NULL,message_id INTEGER NOT NULL,action TEXT NOT NULL,payload TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS actions_expire ON feature_actions(expires);
CREATE TABLE IF NOT EXISTS feature_metrics (name TEXT PRIMARY KEY,value INTEGER NOT NULL DEFAULT 0);
'''

STRINGS = {
 'ru': {'hub':'🌸 Azella AI · каталог и кухня','disabled':'Эта функция выключена владельцем.','private':'Личные данные доступны только в личном чате.','error':'Проверь формат или права доступа. /azella — помощь.','clarify':'Что ищем: фильм, сериал, книгу, место или рецепт?','empty':'Подходящих записей пока нет.','saved':'Сохранено ✓','stale':'Кнопка устарела или открыта другим пользователем.','cook':'🍳 Что приготовить?','recipes':'🍲 Рецепты','kitchen':'🥕 Моя кухня','watch':'🎬 Что посмотреть?','read':'📚 Что почитать?','visit':'📍 Куда сходить?','surprise':'🎲 Удиви меня','shopping':'🛒 Список покупок','help':'/recipes запрос · /ingredients продукты · /kitchen · /shopping\n/preferences · /recommend категория · /mealplan\n/poll · /event · /rate · /reviews · /badges · /forget_me confirm','plan_note':'План из каталога; не медицинская диета. Цены магазина не проверены.','helpful':'👍 Полезно','unhelpful':'👎 Не помогло'},
 'en': {'hub':'🌸 Azella AI · catalog and kitchen','disabled':'The owner has disabled this feature.','private':'Personal data is available in private chat only.','error':'Check the format or permissions. /azella shows help.','clarify':'Are you looking for a movie, series, book, place or recipe?','empty':'No matching entries yet.','saved':'Saved ✓','stale':'This button expired or belongs to another user.','cook':'🍳 What to cook?','recipes':'🍲 Recipes','kitchen':'🥕 My kitchen','watch':'🎬 What to watch?','read':'📚 What to read?','visit':'📍 Where to go?','surprise':'🎲 Surprise me','shopping':'🛒 Shopping list','help':'/recipes query · /ingredients products · /kitchen · /shopping\n/preferences · /recommend category · /mealplan · /language ru|lv|en\n/poll · /event · /rate · /reviews · /badges · /forget_me confirm','plan_note':'Catalog suggestions; not a medical diet. Store prices are unverified.','helpful':'👍 Helpful','unhelpful':'👎 Not helpful'},
 'lv': {'hub':'🌸 Azella AI · katalogs un virtuve','disabled':'Īpašnieks ir izslēdzis šo funkciju.','private':'Personīgie dati ir pieejami tikai privātā sarakstē.','error':'Pārbaudiet formātu vai piekļuves tiesības. Palīdzība: /azella.','clarify':'Ko meklējam: filmu, seriālu, grāmatu, vietu vai recepti?','empty':'Atbilstošu ierakstu vēl nav.','saved':'Saglabāts ✓','stale':'Poga ir novecojusi vai pieder citam lietotājam.','cook':'🍳 Ko gatavot?','recipes':'🍲 Receptes','kitchen':'🥕 Mana virtuve','watch':'🎬 Ko skatīties?','read':'📚 Ko lasīt?','visit':'📍 Kur doties?','surprise':'🎲 Pārsteidz mani','shopping':'🛒 Iepirkumu saraksts','help':'/recipes vaicājums · /ingredients produkti · /kitchen · /shopping\n/preferences · /recommend kategorija · /mealplan · /language ru|lv|en\n/poll · /event · /rate · /reviews · /badges · /forget_me confirm','plan_note':'Kataloga ieteikumi, nevis medicīniska diēta. Veikalu cenas nav pārbaudītas.','helpful':'👍 Noderīgi','unhelpful':'👎 Nepalīdzēja'},
}


def text(language,key): return STRINGS['ru'][key]


def riga_time(value):
    parsed=datetime.fromisoformat(value)
    zone=ZoneInfo('Europe/Riga')
    if parsed.tzinfo is None:
        first,second=parsed.replace(tzinfo=zone,fold=0),parsed.replace(tzinfo=zone,fold=1)
        first_valid=first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)==parsed
        second_valid=second.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)==parsed
        if not first_valid and not second_valid: raise ValueError('Nonexistent Riga time')
        if first.utcoffset()!=second.utcoffset(): raise ValueError('DST ambiguity; provide an explicit UTC offset')
        parsed=first
    return parsed.astimezone(timezone.utc)


class Features:
    def __init__(self,path): self.path=path
    async def call(self,method,*args,**kwargs):
        return await asyncio.to_thread(getattr(self,'_'+method),*args,**kwargs)

    def _language(self,user,language=None):
        with transaction(self.path) as db:
            if language is not None:
                if language != 'ru': raise ValueError('Интерфейс Azella доступен только на русском языке')
            db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(f'language:{user}','ru'))
            return 'ru'

    def _action(self,user,chat,topic,message,action,payload):
        encoded=json.dumps(payload)
        if not isinstance(action,str) or not 1<=len(action)<=80 or len(encoded)>4096:raise ValueError('Invalid action')
        token=secrets.token_urlsafe(12)
        with transaction(self.path) as db:
            db.execute('DELETE FROM feature_actions WHERE expires<?',(time.time(),))
            if db.execute('SELECT COUNT(*) FROM feature_actions WHERE user_id=?',(user,)).fetchone()[0]>=30: raise ValueError('Too many actions')
            db.execute('INSERT INTO feature_actions VALUES(?,?,?,?,?,?,?,?,0)',(token,user,chat,topic or 0,message,action,encoded,time.time()+900))
        return token

    def _consume(self,token,user,chat,topic,message):
        with transaction(self.path) as db:
            row=db.execute('SELECT * FROM feature_actions WHERE token=? AND user_id=? AND chat_id=? AND topic_id=? AND message_id=? AND expires>? AND used=0',(token,user,chat,topic or 0,message,time.time())).fetchone()
            if not row: return None
            db.execute('UPDATE feature_actions SET used=1 WHERE token=?',(token,))
            return row['action'],json.loads(row['payload'])

    def _poll_create(self,category,title,ids,closes_at,actor,chat,topic,request_key=None):
        if (category not in ('book','movie','series','place','recipe') or not isinstance(ids,(list,tuple))
            or not 2<=len(ids)<=10 or any(type(i)is not int or i<=0 for i in ids)
            or len(set(ids))!=len(ids) or not isinstance(title,str) or not 1<=len(title.strip())<=160
            or type(chat)is not int or chat>=0 or type(topic)is not int or topic<=0):raise ValueError('Invalid poll')
        if request_key is not None and (not isinstance(request_key,str) or not 1<=len(request_key)<=200):raise ValueError('Invalid request key')
        title=title.strip()
        fingerprint=hashlib.sha256(json.dumps([category,title,ids,closes_at,actor,topic],ensure_ascii=False).encode()).hexdigest()
        close=riga_time(closes_at)
        if not datetime.now(timezone.utc)<close<datetime.now(timezone.utc)+timedelta(days=90):raise ValueError('Invalid close time')
        with transaction(self.path) as db:
            if request_key is not None:
                replay=db.execute('SELECT poll_id,fingerprint FROM group_poll_requests WHERE chat_id=? AND request_key=?',(chat,request_key)).fetchone()
                if replay:
                    if replay['fingerprint']!=fingerprint:raise ValueError('Request key conflict')
                    return replay['poll_id']
            if db.execute("SELECT COUNT(*) FROM club_polls WHERE created_by=? AND status='open' AND closes_at>datetime('now')",(actor,)).fetchone()[0]>=20:raise ValueError('Too many open polls')
            rows=db.execute('SELECT id FROM items WHERE category=? AND id IN ('+','.join('?' for _ in ids)+')',(category,*ids)).fetchall()
            if {r[0] for r in rows}!=set(ids):raise ValueError('Wrong poll category')
            # Reuse Community club_* tables and vote uniqueness; only scope is new.
            cur=db.execute('INSERT INTO club_polls(category,title,closes_at,created_by) VALUES(?,?,?,?)',(category,title,close.strftime('%Y-%m-%d %H:%M:%S'),actor))
            ident=cur.lastrowid
            db.executemany('INSERT INTO club_options VALUES(?,?)',[(ident,i) for i in ids])
            db.execute('INSERT INTO group_poll_scope VALUES(?,?,?)',(ident,chat,topic))
            if request_key is not None:db.execute('INSERT INTO group_poll_requests VALUES(?,?,?,?)',(chat,request_key,ident,fingerprint))
            return ident

    def _poll_vote(self,ident,user,item,chat,topic,current_scope=None):
        with transaction(self.path) as db:
            valid=db.execute("SELECT 1 FROM club_polls p JOIN group_poll_scope s ON s.poll_id=p.id JOIN club_options o ON o.poll_id=p.id WHERE p.id=? AND o.item_id=? AND s.chat_id=? AND s.topic_id=? AND p.status='open' AND p.closes_at>datetime('now')",(ident,item,chat,topic)).fetchone()
            if not valid:raise ValueError('Closed/wrong scope poll')
            category=db.execute('SELECT category FROM club_polls WHERE id=?',(ident,)).fetchone()[0]
            if current_scope!=('media' if category in ('movie','series') else category):raise ValueError('Changed topic scope')
            db.execute('INSERT INTO club_votes VALUES(?,?,?) ON CONFLICT(poll_id,user_id) DO UPDATE SET item_id=excluded.item_id',(ident,user,item))

    def _poll_results(self,ident,chat,topic):
        with reading(self.path) as db:
            if not db.execute('SELECT 1 FROM group_poll_scope WHERE poll_id=? AND chat_id=? AND topic_id=?',(ident,chat,topic)).fetchone(): raise ValueError('Wrong scope')
            return [dict(r) for r in db.execute('SELECT o.item_id,i.title,COUNT(v.user_id) votes FROM club_options o JOIN items i ON i.id=o.item_id LEFT JOIN club_votes v ON v.poll_id=o.poll_id AND v.item_id=o.item_id WHERE o.poll_id=? GROUP BY o.item_id ORDER BY votes DESC,o.item_id',(ident,))]

    def _event_create(self,title,when,location,description,user,chat,topic):
        date=riga_time(when)
        if not isinstance(title,str) or not isinstance(location,str) or not isinstance(description,str) or type(chat)is not int or chat>=0 or type(topic)is not int or topic<=0 or not 1<=len(title.strip())<=160 or len(location)>300 or len(description)>1000 or not datetime.now(timezone.utc)<date<datetime.now(timezone.utc)+timedelta(days=365):raise ValueError('Invalid event')
        title=title.strip()
        with transaction(self.path) as db:
            if db.execute("SELECT COUNT(*) FROM social_events WHERE owner_id=? AND starts_at>datetime('now')",(user,)).fetchone()[0]>=50:raise ValueError('Too many upcoming events')
            date=date.strftime('%Y-%m-%d %H:%M:%S')
            db.execute('INSERT OR IGNORE INTO social_events(title,starts_at,location,description,owner_id,chat_id,topic_id) VALUES(?,?,?,?,?,?,?)',(title,date,location,description,user,chat,topic))
            return db.execute('SELECT id FROM social_events WHERE chat_id=? AND topic_id=? AND title=? AND starts_at=?',(chat,topic,title,date)).fetchone()[0]

    def _rsvp(self,ident,user,answer,chat,topic,reminder=None):
        if answer not in ('yes','maybe','no'):raise ValueError('Invalid RSVP')
        with transaction(self.path) as db:
            if not db.execute("SELECT 1 FROM social_events WHERE id=? AND chat_id=? AND topic_id=? AND starts_at>datetime('now')",(ident,chat,topic)).fetchone():raise ValueError('Unknown/past event')
            db.execute('INSERT INTO event_rsvp(event_id,user_id,answer) VALUES(?,?,?) ON CONFLICT(event_id,user_id) DO UPDATE SET answer=excluded.answer',(ident,user,answer))
            if reminder is not None:
                db.execute('UPDATE event_rsvp SET reminder=?,delivery=CASE WHEN delivery IN (\'sent\',\'sending\',\'uncertain\') THEN delivery ELSE \'pending\' END WHERE event_id=? AND user_id=?',(int(bool(reminder)),ident,user))
            if answer=='no':db.execute('UPDATE event_rsvp SET reminder=0 WHERE event_id=? AND user_id=?',(ident,user))
            return {r['answer']:r['n'] for r in db.execute('SELECT answer,COUNT(*) n FROM event_rsvp WHERE event_id=? GROUP BY answer',(ident,))}

    def _review(self,user,item,score,body):
        if type(score)is not int or not 1<=score<=5 or not isinstance(body,str) or len(body)>500:raise ValueError('Invalid review')
        with transaction(self.path) as db:
            if not db.execute('SELECT 1 FROM items WHERE id=?',(item,)).fetchone():raise ValueError('Unknown item')
            db.execute("INSERT INTO item_reviews VALUES(?,?,?,?,'pending') ON CONFLICT(item_id,user_id) DO UPDATE SET score=excluded.score,text=excluded.text,status='pending'",(item,user,score,body))

    def _review_decide(self,item,user,approve):
        with transaction(self.path) as db:
            db.execute("UPDATE item_reviews SET status=? WHERE item_id=? AND user_id=? AND status='pending'",('approved' if approve else 'rejected',item,user))

    def _review_delete(self,item,user):
        with transaction(self.path) as db:db.execute('DELETE FROM item_reviews WHERE item_id=? AND user_id=?',(item,user))

    def _reviews(self,item):
        with reading(self.path) as db:
            average=db.execute("SELECT COUNT(*),AVG(score) FROM item_reviews WHERE item_id=? AND status='approved'",(item,)).fetchone()
            return {'count':average[0],'average':round(average[1],2) if average[1] else None,'reviews':[r[0] for r in db.execute("SELECT text FROM item_reviews WHERE item_id=? AND status='approved' ORDER BY rowid DESC LIMIT 10",(item,))]}

    def _review_queue(self):
        with reading(self.path) as db:return [dict(r) for r in db.execute("SELECT * FROM item_reviews WHERE status='pending' ORDER BY rowid LIMIT 10")]

    def _badges(self,user,enabled=None):
        with transaction(self.path) as db:
            if enabled is not None:db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(f'badges:{user}',str(bool(enabled)).lower()))
            row=db.execute('SELECT value FROM settings WHERE key=?',(f'badges:{user}',)).fetchone()
            if not row or row[0]!='true':return []
            n=db.execute("SELECT COUNT(*) FROM submissions WHERE user_id=? AND status='published'",(user,)).fetchone()[0]
            return ['Contributor'] if n else []

    def _metrics(self):
        with reading(self.path) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            result={'catalog':dict(db.execute('SELECT category,COUNT(*) FROM items GROUP BY category')),
                    'database_bytes':sum(Path(str(self.path)+suffix).stat().st_size for suffix in ('','-wal','-shm') if Path(str(self.path)+suffix).exists()),
                    'errors':dict(db.execute('SELECT name,value FROM feature_metrics'))}
            result['recipes']=result['catalog'].get('recipe',0)
            if 'ai_requests' in tables:
                result['ai']=dict(db.execute('SELECT status,COUNT(*) FROM ai_requests GROUP BY status'))
                usage=db.execute('SELECT COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0) FROM ai_requests').fetchone()
                result['token_usage']={'input':usage[0],'output':usage[1]}
                result['reserved_microusd']=db.execute('SELECT COALESCE(SUM(reserved),0) FROM ai_daily').fetchone()[0] if 'ai_daily' in tables else 0
                result['cost_note']='Conservative reservation using owner-supplied rates; not a provider invoice'
                latest=db.execute('SELECT status FROM ai_requests ORDER BY id DESC LIMIT 1').fetchone()
                result['api_last_result']=latest[0] if latest else 'not_probed'
                result['api_health']='unknown; latest result is historical, no live API probe performed'
            result['reminders']=dict(db.execute('SELECT delivery,COUNT(*) FROM event_rsvp GROUP BY delivery'))
            if 'scheduled_posts' in tables:
                result['scheduled_posts']=dict(db.execute('SELECT enabled,COUNT(*) FROM scheduled_posts GROUP BY enabled'))
            return result

    def _error_count(self):
        with transaction(self.path) as db:db.execute("INSERT INTO feature_metrics VALUES('handler_errors',1) ON CONFLICT(name) DO UPDATE SET value=value+1")

    def _forget(self,user):
        if type(user)is not int or user<=0:raise ValueError('Invalid user')
        with transaction(self.path) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('favorites','recommendations','statuses','item_reviews','event_rsvp','club_votes',
                          'community_ratings','user_preferences','notification_subscriptions','feature_actions',
                          'warnings','flood_events','user_limits','avatar_gallery','navigation_sessions',
                          'kitchen_pantry','kitchen_shopping','kitchen_actions'):
                if table in tables:db.execute('DELETE FROM '+table+' WHERE user_id=?',(user,))
            db.execute('DELETE FROM settings WHERE key IN (?,?)',(f'language:{user}',f'badges:{user}'))
            for table,column,replacement in (('submissions','user_id',0),('audit_log','actor_id',None),
                    ('publication_sources','source_user_id',None),('social_events','owner_id',0),
                    ('trash','actor_id',None),('club_polls','created_by',0),('scheduled_posts','created_by',0),
                    ('catalog_versions','actor_id',None)):
                if table in tables:db.execute('UPDATE '+table+' SET '+column+'=? WHERE '+column+'=?',(replacement,user))
            if 'ai_requests' in tables:
                db.execute('UPDATE ai_requests SET user_id=NULL,feedback=NULL WHERE user_id=?',(user,))


async def reminders(store,bot,topics,chat_id=None):
    """Only explicitly opted-in RSVPs; claim before send, never retry uncertain."""
    if type(chat_id)is not int or chat_id>=0 or not topics:return
    from azella.modules import configuration_path,enabled as module_enabled
    from azella.platform_access import background_allowed
    root_path,_=configuration_path(store.path)
    if not module_enabled('reminders',store.path):return
    def permitted(user):return background_allowed(root_path,'remind',user_id=user,group_id=chat_id)
    def claim():
        with transaction(store.path) as db:
            rows=db.execute("SELECT e.id,e.title,e.chat_id,e.topic_id,r.user_id FROM social_events e JOIN event_rsvp r ON e.id=r.event_id WHERE r.reminder=1 AND r.answer!='no' AND r.delivery='pending' AND e.starts_at>datetime('now') AND e.starts_at<=datetime('now','+1 hour') LIMIT 20").fetchall()
            result=[]
            for row in rows:
                if row['chat_id']!=chat_id or row['topic_id'] not in topics:continue
                db.execute("UPDATE event_rsvp SET delivery='sending' WHERE event_id=? AND user_id=? AND delivery='pending'",(row['id'],row['user_id']))
                result.append(dict(row))
            return result
    if await store.setting('events_enabled','false')!='true' or await store.setting('reminders_enabled','false')!='true':return
    for row in await asyncio.to_thread(claim):
        state='uncertain'
        try:
            # Consent is checked again immediately before dispatch.
            def check_consent():
                with reading(store.path) as db:
                    flags=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('events_enabled','reminders_enabled')"))
                    if flags.get('events_enabled')!='true' or flags.get('reminders_enabled')!='true':return None
                    return db.execute("SELECT reminder FROM event_rsvp WHERE event_id=? AND user_id=? AND answer!='no' AND delivery='sending'",(row['id'],row['user_id'])).fetchone()
            consent=await asyncio.to_thread(check_consent)
            if consent and consent[0] and await asyncio.to_thread(permitted,row['user_id']) and await asyncio.to_thread(module_enabled,'reminders',store.path):
                await bot.send_message(row['user_id'],'⏰ '+row['title'][:160]);state='sent'
            else:state='cancelled'
        except Exception:pass
        def finish():
            with transaction(store.path) as db:db.execute('UPDATE event_rsvp SET delivery=? WHERE event_id=? AND user_id=?',(state,row['id'],row['user_id']))
        await asyncio.to_thread(finish)
