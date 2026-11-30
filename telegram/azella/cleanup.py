"""Explicit outgoing classification and conservative daily message cleanup."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, time, timezone
import logging
import secrets
import uuid
from zoneinfo import ZoneInfo

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import Message
from azella import cleanup_storage as ledger
from azella_core.catalog_storage import is_busy_error, sqlite_error_label

RIGA = ZoneInfo('Europe/Riga')
TTL = {'temporary_response':24,'random_result':24,'search_result':24,
       'moderation_notice':24,'command_confirmation':12,'diagnostic_message':12,'menu':24}
DEFAULTS = {'cleanup_enabled':'false','cleanup_dry_run':'true','cleanup_batch_size':'20',
            'cleanup_max_messages':'100','cleanup_max_attempts':'3','cleanup_delay_seconds':'1'}
DEFAULTS.update({'cleanup_ttl_'+kind:str(hours) for kind,hours in TTL.items()})


def utc():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def next_run(now):
    local=now.astimezone(RIGA)
    target=datetime.combine(local.date(),time(4,30),RIGA)
    if target<=local:
        target=datetime.combine(local.date()+timedelta(days=1),time(4,30),RIGA)
    return target


@dataclass(frozen=True)
class Policy:
    message_type:str='protected'
    submission_id:int|None=None
    change_id:int|None=None


POLICY=ContextVar('azella_message_policy',default=Policy())


async def classified(awaitable, message_type='protected', *, submission_id=None, change_id=None):
    if message_type not in ledger.TEMPORARY|{'protected','permanent_catalog'}:
        raise ValueError('Unknown message classification')
    token=POLICY.set(Policy(message_type,submission_id,change_id))
    try:
        return await awaitable
    finally:
        POLICY.reset(token)


def moderation_links(markup):
    submissions,changes=set(),set()
    unknown=False
    if markup and not hasattr(markup,'inline_keyboard'):
        return submissions,changes,True
    if markup:
        for row in markup.inline_keyboard:
            for button in row:
                data=button.callback_data or ''
                parts=data.split(':')
                try:
                    if parts[0]=='mod': submissions.add(int(parts[2]))
                    elif parts[0]=='edit_submission': submissions.add(int(parts[1]))
                    elif parts[0]=='catalog_change': changes.add(int(parts[2]))
                    elif parts[0] not in {'random','fav','done','skip','menu','help','ui','av','v1'}: unknown=True
                except (ValueError,IndexError): unknown=True
    return submissions,changes,unknown


class TrackingMiddleware(BaseRequestMiddleware):
    def __init__(self,manager): self.manager=manager
    async def __call__(self,make_request,bot,method):
        if type(method).__name__=='PinChatMessage':
            await self.manager.protect(method.chat_id,method.message_id,'pinned_by_bot')
        try:
            result=await make_request(bot,method)
        except Exception:
            if type(method).__name__=='GetUpdates':
                await self.manager.gap()
            raise
        if isinstance(result,Message):
            try:
                await self.manager.record(bot,result,POLICY.get())
            except Exception as exc:
                logging.warning('Cleanup registration failed: %s',type(exc).__name__)
        return result


class CleanupManager:
    def __init__(self,store,chat_id,topics):
        self.store,self.chat_id,self.topics=store,chat_id,topics
        self.epoch=uuid.uuid4().hex
        self.lock=asyncio.Lock()

    async def settings(self):
        return {key:await self.store.setting(key,value) for key,value in DEFAULTS.items()}

    async def configure(self,key,value):
        if key not in DEFAULTS or key in {'cleanup_enabled','cleanup_dry_run'} or not value.isdecimal():
            raise ValueError('Use /cleanup_on or /cleanup_off for deletion mode')
        bounds=(1,47) if key.startswith('cleanup_ttl_') else {'cleanup_batch_size':(1,30),'cleanup_max_messages':(1,100),'cleanup_max_attempts':(1,5),'cleanup_delay_seconds':(1,10)}[key]
        if not bounds[0]<=int(value)<=bounds[1]: raise ValueError('Invalid cleanup setting')
        await self.store.set_setting(key,value)

    async def mode(self,enabled,actor_id):
        def update():
            from azella_core.catalog_storage import transaction
            with transaction(self.store.path) as db:
                for key,value in [('cleanup_enabled',str(enabled).lower()),('cleanup_dry_run',str(not enabled).lower())]:
                    db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,value))
                ledger.audit(db,'cleanup_mode',{'enabled':enabled,'actor_id':actor_id})
        await asyncio.to_thread(update)

    async def protect(self,chat_id,message_id,reason):
        if chat_id==self.chat_id:
            await asyncio.to_thread(ledger.protect,self.store.path,chat_id,message_id,reason)

    async def latest_menu(self,chat_id,topic_id=None):
        return await asyncio.to_thread(ledger.latest_menu,self.store.path,chat_id,topic_id)

    async def gap(self):
        self.epoch=uuid.uuid4().hex
        await asyncio.to_thread(ledger.visibility_gap,self.store.path,self.chat_id,self.epoch)

    async def record(self,bot,message,policy):
        kind=policy.message_type
        topics=await self.topics()
        owned=bool(message.from_user and message.from_user.is_bot and message.from_user.id==bot.id)
        group_scope=(message.chat.id==self.chat_id and message.message_thread_id in topics and message.chat.type=='supergroup')
        # Private menus are retained only as edit targets. Cleanup candidates
        # are always queried from the configured group, never from DMs.
        private_menu=(kind=='menu' and message.chat.type=='private' and message.message_thread_id is None)
        safe_scope=group_scope or private_menu
        subs,changes,unknown=moderation_links(message.reply_markup)
        sid=policy.submission_id or (next(iter(subs)) if len(subs)==1 else None)
        cid=policy.change_id or (next(iter(changes)) if len(changes)==1 else None)
        if unknown or len(subs)>1 or len(changes)>1 or not owned or not safe_scope:
            kind='protected'
        now=utc()
        created=message.date.astimezone(timezone.utc)
        settings=await self.settings()
        seconds=int(settings['cleanup_ttl_'+kind])*3600 if kind in TTL else None
        row=dict(chat_id=message.chat.id,message_id=message.message_id,topic_id=message.message_thread_id,
                 message_type=kind,created_at=stamp(created),expires_at=stamp(created+timedelta(seconds=seconds)) if seconds else None,
                 status='pending' if kind in TTL else 'protected',bot_id=bot.id,epoch=self.epoch,
                 submission_id=sid,change_id=cid,retention_seconds=seconds)
        await asyncio.to_thread(ledger.register,self.store.path,row)

    async def preview(self,bot,ids=None):
        me=await bot.get_me()
        topics=set(await self.topics())
        cfg=await self.settings()
        return await asyncio.to_thread(ledger.candidates,self.store.path,self.chat_id,me.id,topics,stamp(utc()),int(cfg['cleanup_max_messages']),ids)

    async def prepare_confirmation(self,bot,actor_id,*,manual=False):
        rows=await self.preview(bot)
        token=secrets.token_urlsafe(18)
        await asyncio.to_thread(ledger.confirmation,self.store.path,token,actor_id,self.chat_id,stamp(utc()+timedelta(minutes=5)),[r['id'] for r in rows],manual=manual)
        return token,rows

    async def confirm(self,bot,token,actor_id,*,manual=False):
        ids=await asyncio.to_thread(ledger.consume_confirmation,self.store.path,token,actor_id,self.chat_id,stamp(utc()),manual=manual)
        if ids is None: return {'status':'invalid_confirmation','deleted':0,'errors':0,'candidates':0}
        return await self.clean(bot,trigger='manual_once' if manual else 'manual',ids=ids,manual=manual)

    async def clean(self,bot,*,trigger='manual',ids=None,manual=False):
        # One-off deletion requires an actor-bound, consumed snapshot.
        if manual and ids is None:
            raise ValueError('Manual cleanup requires confirmed message IDs')
        from azella.modules import enabled
        if not await asyncio.to_thread(enabled,'cleanup',self.store.path,self.chat_id):return {'status':'module_disabled','deleted':0,'errors':0,'skipped':0,'candidates':0}
        report={'status':'busy','deleted':0,'errors':0,'skipped':0,'candidates':0}
        if self.lock.locked(): return report
        async with self.lock:
            now=utc()
            acquired=await asyncio.to_thread(ledger.acquire,self.store.path,self.chat_id,self.epoch,stamp(now),stamp(now+timedelta(minutes=5)))
            if not acquired: return report
            owner=self.epoch
            run_id=None
            try:
                cfg=await self.settings()
                dry=not manual and (cfg['cleanup_enabled']!='true' or cfg['cleanup_dry_run']!='false')
                run_id=await asyncio.to_thread(ledger.start_run,self.store.path,self.chat_id,str(now.astimezone(RIGA).date()),trigger,stamp(now),dry)
                if run_id is None: return dict(report,status='already_run')
                rows=await self.preview(bot,ids)
                report['candidates']=len(rows)
                report['status']='dry_run' if dry else 'completed'
                if dry: return report
                me=await bot.get_me()
                member=await bot.get_chat_member(self.chat_id,me.id)
                if member.status not in ('creator','administrator') or (member.status=='administrator' and not getattr(member,'can_delete_messages',False)):
                    report.update(status='permission_denied',errors=1); return report
                cooldown=await self.store.setting('cleanup_cooldown_until','')
                if cooldown and cooldown>stamp(utc()):
                    report['status']='cooldown'; return report
                for start in range(0,len(rows),int(cfg['cleanup_batch_size'])):
                    for row in rows[start:start+int(cfg['cleanup_batch_size'])]:
                        current_cfg=await self.settings()
                        if not manual and (current_cfg['cleanup_enabled']!='true' or current_cfg['cleanup_dry_run']!='false'):
                            report['status']='disabled'; return report
                        now=utc()
                        if now-datetime.fromisoformat(row['created_at']).replace(tzinfo=timezone.utc)>=timedelta(hours=47,minutes=50):
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'expired',stamp(now),'age_limit'); report['skipped']+=1; continue
                        if row['attempt_count']>=int(cfg['cleanup_max_attempts']):
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'failed',stamp(now),'attempt_limit'); report['skipped']+=1; continue
                        if self.epoch!=owner or not await asyncio.to_thread(ledger.acquire,self.store.path,self.chat_id,owner,stamp(now),stamp(now+timedelta(minutes=5))):
                            report['status']='lease_lost'; return report
                        chat=await bot.get_chat(self.chat_id)
                        pinned=getattr(chat,'pinned_message',None)
                        if pinned: await self.protect(self.chat_id,pinned.message_id,'pinned')
                        topics=set(await self.topics())
                        claimed=await asyncio.to_thread(ledger.claim,self.store.path,row['id'],self.chat_id,me.id,topics)
                        if not claimed: report['skipped']+=1; continue
                        try:
                            ok=await bot.delete_message(self.chat_id,row['message_id'])
                            if ok is not True: raise RuntimeError('Deletion not confirmed')
                        except TelegramRetryAfter as exc:
                            until=stamp(utc()+timedelta(seconds=exc.retry_after+1))
                            await self.store.set_setting('cleanup_cooldown_until',until)
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'pending',stamp(utc()),'retry_after',until)
                            report['errors']+=1;report['status']='cooldown';return report
                        except (TelegramBadRequest,TelegramForbiddenError) as exc:
                            code='telegram_rejected'
                            if 'not found' in exc.message.lower(): code='already_missing'
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'failed',stamp(utc()),code)
                            report['errors']+=1
                        except Exception as exc:
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'uncertain',stamp(utc()),type(exc).__name__)
                            report['errors']+=1
                        else:
                            await asyncio.to_thread(ledger.finish,self.store.path,row['id'],'deleted',stamp(utc()))
                            report['deleted']+=1
                        await asyncio.sleep(int(cfg['cleanup_delay_seconds']))
                return report
            except Exception as exc:
                report['errors']+=1
                report['status']='busy' if is_busy_error(exc) else 'failed'
                # Do not persist the original exception text: it may contain
                # private request data.  A failed audit write must not kill the
                # cleanup worker either.
                logging.warning('Cleanup iteration failed (%s)',sqlite_error_label(exc))
                try:
                    await self.store.audit('cleanup_error',None,{'error':sqlite_error_label(exc)})
                except Exception as audit_exc:
                    logging.warning('Cleanup error audit failed (%s)',type(audit_exc).__name__)
                return report
            finally:
                if run_id is not None:
                    try:
                        await asyncio.to_thread(ledger.finish_run,self.store.path,run_id,stamp(utc()),report)
                    except Exception as exc:
                        report['errors']+=1
                        if is_busy_error(exc): report['status']='busy'
                        logging.warning('Cleanup run status could not be persisted (%s)',sqlite_error_label(exc))
                try:
                    await asyncio.to_thread(ledger.release,self.store.path,self.chat_id,owner)
                except Exception as exc:
                    logging.warning('Cleanup lease release failed (%s)',sqlite_error_label(exc))

    async def clean_with_retries(self,bot,*,trigger='automatic',attempts=3):
        """Retry only DB-busy cleanup passes; uncertain Telegram deletes stay claimed."""
        for attempt in range(attempts):
            try:
                result=await self.clean(bot,trigger=trigger)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result={'status':'busy' if is_busy_error(exc) else 'failed',
                        'deleted':0,'errors':1,'candidates':0}
                logging.warning('Cleanup worker recovered from (%s)',sqlite_error_label(exc))
            if result.get('status')!='busy' or attempt+1>=attempts:
                return result
            await asyncio.sleep(0.5 * (2 ** attempt))
        return result

    async def run(self,bot):
        while True:
            try:
                await self.gap()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning('Cleanup visibility check failed (%s)',sqlite_error_label(exc))
            now=utc()
            local=now.astimezone(RIGA)
            if local.time()>=time(4,30):
                await self.clean_with_retries(bot,trigger='automatic')
            target=next_run(now).astimezone(timezone.utc)
            while (remaining:=(target-utc()).total_seconds())>0:
                await asyncio.sleep(min(remaining,60))

    async def status(self):
        result=await asyncio.to_thread(ledger.status,self.store.path,self.chat_id)
        return dict(result,settings=await self.settings(),next_run=next_run(utc()).isoformat())
