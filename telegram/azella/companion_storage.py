"""Consent-based preferences and restart-safe private input, scoped by actor/chat."""
import json
import time
from azella_core.catalog_storage import transaction

DDL = '''
CREATE TABLE IF NOT EXISTS companion_preferences (
 user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, language TEXT NOT NULL DEFAULT 'ru',
 ai_language TEXT NOT NULL DEFAULT 'ru', sarcasm INTEGER NOT NULL DEFAULT 1,
 flirt INTEGER NOT NULL DEFAULT 0, memory_enabled INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(user_id,chat_id));
CREATE TABLE IF NOT EXISTS companion_memory (
 user_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,
 expires_at REAL NOT NULL,PRIMARY KEY(user_id,chat_id,key));
CREATE TABLE IF NOT EXISTS companion_input (
 user_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,kind TEXT NOT NULL,
 expires_at REAL NOT NULL,PRIMARY KEY(user_id,chat_id));
'''


def private(user: int, chat: int):
    if type(user) is not int or user <= 0 or chat != user:
        raise ValueError('Private chat required')


class CompanionStore:
    def __init__(self, path):
        self.path = path

    def preferences(self, user, chat):
        private(user, chat)
        with transaction(self.path) as db:
            db.execute('INSERT OR IGNORE INTO companion_preferences(user_id,chat_id) VALUES(?,?)',(user,chat))
            result=dict(db.execute('SELECT * FROM companion_preferences WHERE user_id=? AND chat_id=?',(user,chat)).fetchone())
            result['language']=result['ai_language']='ru'
            return result

    def configure(self, user, chat, key, value):
        private(user,chat)
        if key in ('language','ai_language'):
            if value != 'ru': raise ValueError('Интерфейс Azella доступен только на русском языке')
        elif key in ('sarcasm','flirt','memory_enabled'):
            if type(value) is not int or value not in (0,1): raise ValueError('Invalid switch')
        else: raise ValueError('Invalid preference')
        self.preferences(user,chat)
        with transaction(self.path) as db:
            db.execute(f'UPDATE companion_preferences SET {key}=? WHERE user_id=? AND chat_id=?',(value,user,chat))
            if key=='memory_enabled' and value==0:
                db.execute('DELETE FROM companion_memory WHERE user_id=? AND chat_id=?',(user,chat))

    def remember(self, user, chat, key, value):
        private(user,chat)
        if key not in ('interests','food_preferences') or not isinstance(value,str) or not 1<=len(value)<=500:
            raise ValueError('Invalid memory')
        with transaction(self.path) as db:
            row=db.execute('SELECT memory_enabled FROM companion_preferences WHERE user_id=? AND chat_id=?',(user,chat)).fetchone()
            if not row or not row[0]: raise PermissionError('Memory requires consent')
            db.execute('INSERT INTO companion_memory VALUES(?,?,?,?,?) ON CONFLICT(user_id,chat_id,key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at', (user,chat,key,value,time.time()+90*86400))

    def memories(self,user,chat):
        private(user,chat)
        with transaction(self.path) as db:
            db.execute('DELETE FROM companion_memory WHERE expires_at<=?',(time.time(),))
            return [dict(r) for r in db.execute('SELECT key,value,expires_at FROM companion_memory WHERE user_id=? AND chat_id=? ORDER BY key',(user,chat))]

    def forget(self,user,chat):
        private(user,chat)
        with transaction(self.path) as db:
            for table in ('companion_memory','companion_input','companion_preferences'):
                db.execute(f'DELETE FROM {table} WHERE user_id=? AND chat_id=?',(user,chat))

    def set_input(self,user,chat,kind):
        private(user,chat)
        if kind not in ('search','safety','interests','food_preferences'):raise ValueError('Invalid input')
        with transaction(self.path) as db:
            db.execute('INSERT INTO companion_input VALUES(?,?,?,?) ON CONFLICT(user_id,chat_id) DO UPDATE SET kind=excluded.kind,expires_at=excluded.expires_at',(user,chat,kind,time.time()+3600))

    def input(self,user,chat,clear=False):
        private(user,chat)
        with transaction(self.path) as db:
            db.execute('DELETE FROM companion_input WHERE expires_at<=?',(time.time(),))
            row=db.execute('SELECT kind FROM companion_input WHERE user_id=? AND chat_id=?',(user,chat)).fetchone()
            if clear:db.execute('DELETE FROM companion_input WHERE user_id=? AND chat_id=?',(user,chat))
            return row[0] if row else None

    def purge(self):
        with transaction(self.path) as db:
            now=time.time()
            db.execute('DELETE FROM companion_memory WHERE expires_at<=?',(now,))
            db.execute('DELETE FROM companion_input WHERE expires_at<=?',(now,))
            db.execute('DELETE FROM feature_actions WHERE expires<=?',(now,))

    def export(self,user,chat):
        return json.dumps({'preferences':self.preferences(user,chat),'memory':self.memories(user,chat)},ensure_ascii=False,indent=2)
