"""Per-update workspace selection. Never switch process globals across tasks.

The original group's database is preserved. Additional groups get independent
catalogs, moderation queues, favorites, schedules and cleanup ledgers.
"""
import asyncio
from contextvars import ContextVar
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
from azella import workspace_config as config

CURRENT = ContextVar('azella_group_workspace',default=None)


def database(root,scope,primary=0):
    config.scope_id(scope)
    if not scope or scope==primary:return str(root)
    return str(Path(root).resolve().parent/(Path(root).name+'.groups')/(str(-scope)+'.sqlite3'))


def groups(root,primary=0):
    rows=config.records(root,'group')
    if primary and not any(r['scope']==primary for r in rows):
        topics={}
        if Path(root).is_file():
            from azella_core.catalog_storage import reading
            with reading(root) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_bindings'").fetchone():topics={r['category']:r['thread_id'] for r in db.execute('SELECT * FROM topic_bindings')}
        if not topics:
            import os
            topics={kind:int(os.environ[key]) for kind,key in [('media','TOPIC_MOVIE'),('book','TOPIC_BOOK'),('place','TOPIC_PLACE')] if os.getenv(key,'').isdigit() and int(os.environ[key])>0}
        settings={}
        if Path(root).is_file():
            from azella_core.catalog_storage import reading
            with reading(root) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone():settings={key:row[0]=='true' for key in config.GROUP_SETTINGS if (row:=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone())}
        rows.append(dict(kind='group',scope=primary,ident='main',revision=0,document=dict(title='Основная группа',active=True,timezone='Europe/Riga',topics=topics,settings=settings)))
    return rows


def allowed(root,scope,primary=0):
    return any(r['scope']==scope and r['document']['active'] for r in groups(root,primary))


class ScopedStorage:
    def __init__(self,root):self.root=root
    def __getattr__(self,name):
        value=CURRENT.get()
        return getattr(value['store'] if value else self.root,name)


class CleanupProxy:
    def __init__(self,root):self.root=root
    def __getattr__(self,name):
        value=CURRENT.get()
        return getattr(value['cleanup'] if value else self.root,name)


class Workspaces:
    def __init__(self,root,primary):
        self.root,self.primary=root,primary
        self.opened={};self.lock=asyncio.Lock()

    async def get(self,scope):
        from azella.storage import Storage
        from azella.cleanup import CleanupManager
        from azella import modules
        rows=await asyncio.to_thread(groups,self.root.path,self.primary)
        row=next((r for r in rows if r['scope']==scope and r['document']['active']),None)
        if not row:raise ValueError('Группа не подключена или приостановлена')
        if scope==self.primary:return None
        async with self.lock:
            if scope not in self.opened:
                path=database(self.root.path,scope,self.primary);Path(path).parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                if Path(path).is_symlink() or Path(path).parent.is_symlink():raise ValueError('База группы не должна быть символической ссылкой')
                # Only a configured group can cause an empty database to be created.
                with sqlite3.connect(path):pass
                Path(path).chmod(0o600)
                modules.register_database(path,self.root.path,scope)
                store=Storage(path)
                await store.connect();await store.init_v7()
                async def topics():
                    doc=(await asyncio.to_thread(config.record,self.root.path,'group',scope))['document']
                    return {t:k for k,t in doc.get('topics',{}).items()}
                self.opened[scope]=dict(store=store,chat=scope,topics={},cleanup=CleanupManager(store,scope,topics),revision=-1)
            value=self.opened[scope]
            if value['revision']!=row['revision']:
                def configure():
                    from azella_core.catalog_storage import transaction
                    with transaction(value['store'].path) as db:
                        settings=row['document'].get('settings',{})
                        db.executemany('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',[(key,'true' if settings.get(key,False) else 'false') for key in config.GROUP_SETTINGS])
                        db.execute('DELETE FROM topic_bindings')
                        db.executemany('INSERT INTO topic_bindings(category,thread_id) VALUES(?,?)',row['document'].get('topics',{}).items())
                await asyncio.to_thread(configure)
                value['topics']={t:k for k,t in row['document'].get('topics',{}).items()}
                value['revision']=row['revision']
            return value

    @asynccontextmanager
    async def activate(self,scope):
        value=await self.get(scope);token=CURRENT.set(value)
        try:yield value
        finally:CURRENT.reset(token)

    async def close(self):
        tasks=[v['cleanup_task'] for v in self.opened.values() if 'cleanup_task' in v]
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        for value in self.opened.values():await value['store'].close()
        self.opened.clear()


class WorkspaceMiddleware:
    def __init__(self,app):self.app=app
    async def __call__(self,handler,event,data):
        message=getattr(event,'message',None) if type(event).__name__=='CallbackQuery' else event
        chat=getattr(message,'chat',None)
        if not chat or chat.type=='private':return await handler(event,data)
        app=self.app
        root=getattr(app.store,'root',app.store)
        if not await asyncio.to_thread(allowed,root.path,chat.id,app.TARGET_CHAT_ID):return None
        registry=getattr(app,'group_workspaces',None)
        if chat.id==app.TARGET_CHAT_ID or registry is None:return await handler(event,data)
        # Avatar changes affect the whole bot, not one workspace.
        text=getattr(message,'text','') or ''
        if text.split(' ',1)[0].split('@')[0].lstrip('/').startswith('avatar'):
            return await message.answer('Аватар всего бота настраивается владельцем в личном чате.')
        async with registry.activate(chat.id):return await handler(event,data)
