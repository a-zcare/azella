"""Consistent PostgreSQL snapshot backups, immutable media checks and local monitoring."""
import asyncio
from contextlib import closing
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

# Allow newly started workers time to publish their first heartbeat.
_WORKER_STARTED_AT = datetime.now(timezone.utc)
_CPU_LOCK=threading.Lock()
_CPU_SAMPLE=None
_FALLBACK_ALERT_STATE=None


def cpu_percent():
    """Nonblocking Linux CPU delta; first observation is explicitly warming up."""
    global _CPU_SAMPLE
    try:
        fields=Path('/proc/stat').read_text().splitlines()[0].split()
        if fields[0]!='cpu':return None
        ticks=[int(value) for value in fields[1:9]]
        total=sum(ticks);idle=ticks[3]+(ticks[4] if len(ticks)>4 else 0)
        now=time.monotonic()
        with _CPU_LOCK:
            previous=_CPU_SAMPLE
            if previous and now-previous[0]<0.1:return previous[3]
            result=None
            if previous and total>previous[1]:result=round(max(0,min(100,100*(1-(idle-previous[2])/(total-previous[1])))),1)
            _CPU_SAMPLE=(now,total,idle,result)
            return result
    except (OSError,ValueError,IndexError):return None


def file_digest(path):
    digest=hashlib.sha256()
    with open(path,'rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()


def work_paused():
    """Recovery/backups bypass this; all user-facing workers check before claims."""
    from azella.platform_access import enabled,AccessEngine
    if not enabled():return False
    try:
        engine=AccessEngine(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
        return bool(engine.setting('emergency_stop',False) or engine.setting('maintenance',False))
    except Exception:return True


def user_work_allowed(repo,user,action,group=None):
    from azella.platform_access import enabled,background_allowed
    if not enabled():return True
    if work_paused():return False
    try:
        rows=repo.query('SELECT telegram_id FROM studio_users WHERE id=%s AND enabled',(user,))
        telegram=rows[0].get('telegram_id') if rows else None
        if not telegram:return False
        return background_allowed(os.getenv('DATABASE_PATH','data/azella.sqlite3'),action,user_id=telegram,group_id=group)
    except Exception:return False


def pg_environment(dsn):
    from psycopg.conninfo import conninfo_to_dict
    values=conninfo_to_dict(dsn)
    env=dict(os.environ)
    for key,var in (('host','PGHOST'),('port','PGPORT'),('user','PGUSER'),('password','PGPASSWORD'),('dbname','PGDATABASE'),('sslmode','PGSSLMODE'),('options','PGOPTIONS')):
        if key in values:env[var]=values[key]
    return env


def verify_bundle(folder):
    folder=Path(folder).resolve()
    if folder.is_file():
        from azella.backup_crypto import decrypted_bundle
        key=os.getenv('STUDIO_BACKUP_ENCRYPTION_KEY_FILE')
        if not key:raise ValueError('Configure the independent backup key file')
        with decrypted_bundle(folder,key) as temporary:return verify_bundle(temporary)
    if (folder/'manifest.json').is_symlink():raise ValueError('Manifest cannot be a symbolic link')
    manifest=json.loads((folder/'manifest.json').read_text())
    if manifest.get('format')!=1 or 'studio.dump' not in manifest.get('files',{}):
        raise ValueError('Неверный формат резервной копии')
    for name,digest in manifest['files'].items():
        relative=Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Недопустимый путь в копии')
        path=folder/relative
        if path.is_symlink() or not path.resolve().is_relative_to(folder) or any(parent.is_symlink() for parent in path.parents if parent!=folder and parent.is_relative_to(folder)) or not path.is_file() or file_digest(path)!=digest:
            raise ValueError('Контрольная сумма не совпадает: '+name)
    return manifest


def backup_bundle(repo,root,media,database):
    from azella.backup import backup
    root=Path(root);root.mkdir(parents=True,exist_ok=True,mode=0o700)
    staging=Path(tempfile.mkdtemp(prefix='.incomplete-',dir=root));staging.chmod(0o700)
    try:
        with repo.connection() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            db.execute('SELECT pg_advisory_xact_lock(1891700123)')
            snapshot=db.execute('SELECT pg_export_snapshot() AS id').fetchone()['id']
            schema=db.execute('SELECT current_schema() AS schema').fetchone()['schema']
            if not schema or not isinstance(schema,str):raise ValueError('Studio schema is unavailable')
            media_rows=db.execute('SELECT digest FROM studio_media').fetchall()
            completed=subprocess.run(['pg_dump','-Fc','--no-owner','--no-acl','--schema='+chr(34)+schema.replace(chr(34),chr(34)*2)+chr(34),'--snapshot='+snapshot,'-f',str(staging/'studio.dump')],
                env=pg_environment(repo.dsn),capture_output=True,timeout=300)
            if completed.returncode:raise ValueError('pg_dump не создал резервную копию')
            (staging/'media').mkdir(mode=0o700)
            for row in media_rows:
                key=row['digest']
                if len(key)!=64 or any(c not in '0123456789abcdef' for c in key):raise ValueError('Некорректный идентификатор медиа')
                source=Path(media)/key
                if file_digest(source)!=key:raise ValueError('Повреждён медиафайл')
                shutil.copyfile(source,staging/'media'/key)
        if Path(database).is_file():
            from azella.avatars import avatar_lease,avatar_directory,snapshot_avatar_paths
            with avatar_lease(database):
                backup(database,staging/'bot.sqlite3')
                photos=snapshot_avatar_paths(staging/'bot.sqlite3',avatar_directory(database))
                if photos:
                    (staging/'group-avatars').mkdir(mode=0o700)
                    for source in photos.values():shutil.copyfile(source,staging/'group-avatars'/source.name)
        from azella.jobs import queue_path
        if queue_path(database).is_file():backup(queue_path(database),staging/'jobs.sqlite3')
        for namespace in ('groups','users'):
            directory=Path(database).resolve().parent/(Path(database).name+'.'+namespace)
            if directory.exists():
                if directory.is_symlink():raise ValueError('Каталог библиотек не должен быть символической ссылкой')
                for source in sorted(directory.glob('*.sqlite3')):
                    if source.is_symlink() or not source.stem.isascii() or not source.stem.isdecimal() or int(source.stem)<=0:raise ValueError('Некорректный файл базы библиотеки')
                    backup(source,staging/namespace/source.name)
        files={p.relative_to(staging).as_posix():file_digest(p) for p in staging.rglob('*') if p.is_file()}
        manifest={'format':1,'created_at':datetime.now(timezone.utc).isoformat(),'files':files}
        (staging/'manifest.json').write_text(json.dumps(manifest,indent=2));(staging/'manifest.json').chmod(0o600)
        verify_bundle(staging)
        final=root/('studio-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+staging.name[-6:])
        key_file=os.getenv('STUDIO_BACKUP_ENCRYPTION_KEY_FILE')
        if os.getenv('STUDIO_BACKUP_OFFSITE_DIRECTORY') and not key_file:raise ValueError('Offsite copying requires encrypted backups')
        if key_file:
            from azella.backup_crypto import encrypt_bundle, decrypted_bundle
            encrypted=final.with_suffix('.azbackup')
            encrypt_bundle(staging,encrypted,key_file)
            try:
                with decrypted_bundle(encrypted,key_file):pass
            except BaseException:
                encrypted.unlink(missing_ok=True)
                raise
            shutil.rmtree(staging)
            final=encrypted
        else:
            staging.rename(final)
        offsite=os.getenv('STUDIO_BACKUP_OFFSITE_DIRECTORY')
        if offsite:
            # Operator supplies a separately mounted destination. This code cannot
            # prove it is off-server; preflight/recovery instructions require that check.
            remote=Path(offsite)
            if not remote.is_dir():raise ValueError('Offsite backup mount is unavailable')
            if final.is_file():
                target=remote/final.name
                fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'wb') as output,final.open('rb') as source:shutil.copyfileobj(source,output)
                verify_bundle(target)
            else:raise ValueError('Offsite copying requires encrypted backups')
        with repo.connection() as db:
            db.execute("INSERT INTO studio_operational_state(key,value) VALUES('backup',%s::jsonb) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",
                (json.dumps({'status':'ok','name':final.name,'verified':True}),))
        try:
            prune_backups(root, int(os.getenv('STUDIO_BACKUP_KEEP', '7')))
        except Exception as exc:
            import logging
            logging.getLogger('studio').warning('backup_retention_failed %s',type(exc).__name__)
            with repo.connection() as db:
                db.execute("UPDATE studio_operational_state SET value=value || '{\"retention_error\":true}'::jsonb WHERE key='backup'")
        return final
    except BaseException as exc:
        # An encrypted-backup failure must not leave a plaintext database archive.
        # Keep a private, non-sensitive marker so health still reports incompleteness.
        if os.getenv('STUDIO_BACKUP_ENCRYPTION_KEY_FILE'):
            try:
                if staging.exists():shutil.rmtree(staging)
                staging.mkdir(mode=0o700)
                marker=staging/'failure.json'
                fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'w') as output:json.dump({'status':'failed','encryption_required':True,'error_type':type(exc).__name__},output)
            except OSError:
                import logging
                logging.getLogger('studio').error('backup_staging_cleanup_failed')
        # Unencrypted operator mode keeps its private incomplete copy for diagnosis.
        raise


def restore_bundle(folder,dsn,media_destination,sqlite_destination):
    if Path(folder).is_file():
        from azella.backup_crypto import decrypted_bundle
        key=os.getenv('STUDIO_BACKUP_ENCRYPTION_KEY_FILE')
        if not key:raise ValueError('Configure the independent backup key file')
        with decrypted_bundle(folder,key) as temporary:
            return restore_bundle(temporary,dsn,media_destination,sqlite_destination)
    from azella.backup import restore
    import psycopg
    manifest=verify_bundle(folder);folder=Path(folder)
    for name in manifest['files']:
        if name.startswith(('groups/','users/')):
            path=Path(name)
            base=path.name.removesuffix('.json')
            stem=base.removesuffix('.sqlite3')
            if len(path.parts)!=2 or not base.endswith('.sqlite3') or not stem.isascii() or not stem.isdecimal() or int(stem)<=0:raise ValueError('Invalid library snapshot path')
    from azella.backup import readonly,integrity,checksum
    for name in manifest['files']:
        if name.endswith('.sqlite3'):
            if name+'.json' not in manifest['files']:raise ValueError('Missing SQLite snapshot checksum')
            sidecar=json.loads((folder/(name+'.json')).read_text())
            if sidecar.get('sha256')!=checksum(folder/name):raise ValueError('Invalid SQLite snapshot checksum')
            with closing(readonly(folder/name)) as snapshot:integrity(snapshot)
    from azella.avatars import snapshot_avatar_paths
    avatars=snapshot_avatar_paths(folder/'bot.sqlite3',folder/'group-avatars') if 'bot.sqlite3' in manifest['files'] else {}
    expected_avatars={'group-avatars/'+p.name for p in avatars.values()}
    if expected_avatars!={n for n in manifest['files'] if n.startswith('group-avatars/')}:
        raise ValueError('Avatar inventory and backup files differ')
    media_destination=Path(media_destination);sqlite_destination=Path(sqlite_destination)
    avatar_destination=Path(str(sqlite_destination)+'.avatars')
    if avatars and avatar_destination.exists():raise ValueError('Avatar restoration requires a new path')
    groups_destination=sqlite_destination.parent/(sqlite_destination.name+'.groups')
    users_destination=sqlite_destination.parent/(sqlite_destination.name+'.users')
    queue_destination=Path(str(sqlite_destination)+'.jobs.sqlite3')
    if media_destination.exists() or sqlite_destination.exists() or groups_destination.exists() or users_destination.exists() or queue_destination.exists():raise ValueError('Восстановление только в новые пути')
    with psycopg.connect(dsn) as db:
        # --clean below handles the initial empty public schema only after
        # proving no user relations/functions exist. Never restore over data.
        if db.execute("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' UNION ALL SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') LIMIT 1").fetchone():
            raise ValueError('Целевая PostgreSQL-база должна быть пустой')
    result=subprocess.run(['pg_restore','--exit-on-error','--single-transaction','--clean','--if-exists','--no-owner','--no-acl','-d',pg_environment(dsn).get('PGDATABASE',''),str(folder/'studio.dump')],
        env=pg_environment(dsn),capture_output=True,timeout=300)
    if result.returncode:raise ValueError('Восстановление PostgreSQL не выполнено')
    media_destination.mkdir(parents=True,mode=0o700)
    for name in manifest['files']:
        if name.startswith('media/'):
            shutil.copyfile(folder/name,media_destination/Path(name).name)
    if avatars:
        avatar_destination.mkdir(parents=True,mode=0o700)
        for source in avatars.values():shutil.copyfile(source,avatar_destination/source.name)
    if 'bot.sqlite3' in manifest['files']:restore(folder/'bot.sqlite3',sqlite_destination)
    if 'jobs.sqlite3' in manifest['files']:restore(folder/'jobs.sqlite3',queue_destination)
    for name in manifest['files']:
        for namespace,target_directory in (('groups',groups_destination),('users',users_destination)):
            if name.startswith(namespace+'/') and name.endswith('.sqlite3'):
                filename=Path(name).name
                if len(Path(name).parts)!=2 or not filename.removesuffix('.sqlite3').isascii() or not filename.removesuffix('.sqlite3').isdecimal() or int(filename.removesuffix('.sqlite3'))<=0:raise ValueError('Некорректная база библиотеки в копии')
                restore(folder/name,target_directory/filename)
    return {'status':'restored','files':len(manifest['files'])}


def resource_snapshot():
    """Bounded local observations; no probes, sleeps or provider requests."""
    result={'cpu_percent':cpu_percent(),'cpu_count':os.cpu_count(),'load_average':None,'ram_total':None,'ram_available':None,'swap_total':None,'swap_free':None,'process_rss':None}
    try:result['load_average']=list(os.getloadavg())
    except (OSError,AttributeError):pass
    try:
        values={}
        for line in Path('/proc/meminfo').read_text().splitlines():
            key,value=line.split(':',1);values[key]=int(value.strip().split()[0])*1024
        for target,source in (('ram_total','MemTotal'),('ram_available','MemAvailable'),('swap_total','SwapTotal'),('swap_free','SwapFree')):result[target]=values.get(source)
        for line in Path('/proc/self/status').read_text().splitlines():
            if line.startswith('VmRSS:'):result['process_rss']=int(line.split()[1])*1024
    except (OSError,ValueError,IndexError):pass
    return result


def health_report(repo):
    disk=shutil.disk_usage(os.getenv('STUDIO_MEDIA_DIRECTORY','data') if Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data')).exists() else '.')
    queue=repo.query("SELECT status,count(*) AS count FROM studio_posts WHERE status IN ('failed','uncertain') OR(status='sending' AND scheduled_at<now()-interval '10 minutes') GROUP BY status")
    conflicts=repo.query('SELECT count(*) AS count FROM studio_sync_conflicts')[0]['count']
    state=repo.query('SELECT key,value,updated_at FROM studio_operational_state ORDER BY key')
    alerts=[]
    if not Path(os.getenv('DATABASE_PATH','data/azella.sqlite3')).is_file():alerts.append('База Telegram ещё не подключена')
    if disk.free<max(256*1024*1024,disk.total*0.05):alerts.append('На диске осталось мало свободного места')
    if queue:alerts.append('Есть публикации, требующие проверки')
    if conflicts:alerts.append('Есть конфликты каталога')
    for row in state:
        if row['key'] in ('backup','sync','version_retention') and row['value'].get('status')=='error':alerts.append('Ошибка: '+row['key'])
        if row['key']=='backup' and row['value'].get('retention_error'):alerts.append('Не выполнена очистка старых резервных копий')
        if row['key']=='sync' and row['value'].get('invalid_rows'):alerts.append('В каталоге Telegram есть повреждённые записи')
    current = datetime.now(timezone.utc)
    enabled = {'sources':os.getenv('STUDIO_SOURCES_ENABLED','true').lower()=='true','sync':os.getenv('STUDIO_SYNC_ENABLED','true')=='true',
               'enrichment':os.getenv('STUDIO_ENRICHMENT_ENABLED','true').lower()=='true',
               'covers':os.getenv('STUDIO_COVERS_ENABLED','true').lower()=='true',
               'publications':os.getenv('STUDIO_PUBLISHING_ENABLED','false')=='true','private_imports':True,'link-checks':os.getenv('STUDIO_QUALITY_ENABLED','true').lower()=='true','library-audits':os.getenv('STUDIO_QUALITY_ENABLED','true').lower()=='true'}
    from azella.modules import enabled as module_enabled
    enabled={name:active and (module_enabled('imports') if name=='private_imports' else module_enabled('publishing' if name=='publications' else 'quality' if name in ('link-checks','library-audits') else name)) for name,active in enabled.items()}
    by_key = {row['key']: row for row in state}
    workers = []
    for name, active in enabled.items():
        row = by_key.get('worker_' + name)
        age = max(0, int((current-row['updated_at']).total_seconds())) if row else None
        missing_after_startup = age is None and (current-_WORKER_STARTED_AT).total_seconds()>180
        workers.append(dict(name=name,enabled=active,age_seconds=age,starting=bool(active and age is None and not missing_after_startup),stale=bool(active and (missing_after_startup or (age is not None and age>180)))))
        if active and (missing_after_startup or (age is not None and age>180)):
            alerts.append('Нет свежего сигнала обработчика: '+name)
    if os.getenv('STUDIO_BACKUP_ENABLED','false')=='true':
        row=by_key.get('backup')
        if not row or (current-row['updated_at']).total_seconds()>max(1,int(os.getenv('STUDIO_BACKUP_HOURS','24')))*3600+3600:
            alerts.append('Нет свежей резервной копии')
    backup_root=Path(os.getenv('STUDIO_BACKUP_DIRECTORY','data/backups/studio'))
    incomplete=sum(1 for p in backup_root.glob('.incomplete-*') if p.is_dir()) if backup_root.exists() else 0
    if incomplete:alerts.append('Незавершённые резервные копии: '+str(incomplete))
    from azella.jobs import inspect_queue,queue_path
    durable=inspect_queue(queue_path(os.getenv('DATABASE_PATH','data/azella.sqlite3')))
    if durable.get('failed') or durable.get('uncertain'):alerts.append('Есть фоновые задания, требующие проверки')
    from azella.runtime_health import status as bot_status
    bot_runtime=bot_status(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
    if os.getenv('BOT_TOKEN') and bot_runtime['status'] in ('stale','unavailable'):
        alerts.append('Нет свежего сигнала процесса Telegram-бота')
    resources=resource_snapshot()
    if resources['cpu_percent'] is not None and resources['cpu_percent']>=95:alerts.append('Загрузка CPU превышает 95%')
    if resources['ram_total'] and resources['ram_available'] is not None and resources['ram_available']<resources['ram_total']*0.1:alerts.append('Доступно менее 10% оперативной памяти')
    if resources['swap_total'] and resources['swap_free'] is not None and resources['swap_free']<resources['swap_total']*0.1:alerts.append('Свободно менее 10% swap')
    return dict(bot_runtime=bot_runtime,resources=resources,durable_jobs=durable,workers=workers,incomplete_backups=incomplete,backup_keep=int(os.getenv('STUDIO_BACKUP_KEEP','7')),disk_free=disk.free,disk_total=disk.total,queue=queue,conflicts=conflicts,state=state,alerts=alerts)


async def maintenance(repo,database):
    import logging
    while True:
        try:
            await asyncio.to_thread(heartbeat,repo,'maintenance')
            from azella_core.api.conversations import retention as core_retention
            await asyncio.to_thread(core_retention,repo)
            from azella_core.api.policies import renew_subscriptions
            await asyncio.to_thread(renew_subscriptions,database)
            from azella.modules import enabled
            if not await asyncio.to_thread(work_paused) and await asyncio.to_thread(enabled,'publishing',database) and await asyncio.to_thread(enabled,'collections',database):
                await asyncio.to_thread(repo.materialize_series)
            if os.getenv('STUDIO_QUALITY_ENABLED', 'true').lower() == 'true' and await asyncio.to_thread(enabled,'quality',database):
                from azella.studio.quality import scan_library
                try:
                    await asyncio.to_thread(scan_library, repo, scheduled=True)
                except Exception as exc:
                    logging.getLogger('studio').error('quality_scan_failed %s', type(exc).__name__)
            if os.getenv('STUDIO_BACKUP_ENABLED','false')=='true':
                state=await asyncio.to_thread(repo.query,"SELECT updated_at,value FROM studio_operational_state WHERE key='backup'")
                hours=max(1,int(os.getenv('STUDIO_BACKUP_HOURS','24')))
                delay=hours*3600 if state and state[0]['value'].get('status')=='ok' else 3600
                if not state or (datetime.now(timezone.utc)-state[0]['updated_at']).total_seconds()>delay:
                    try:
                        from azella.jobs import JobQueue,queue_path,run_one
                        queue=await asyncio.to_thread(JobQueue,queue_path(database))
                        slot=str(int(datetime.now(timezone.utc).timestamp()//(hours*3600)))
                        await asyncio.to_thread(queue.enqueue,'backup',slot,{},retry_safe=True,max_attempts=3)
                        def perform(job):
                            result=backup_bundle(repo,os.getenv('STUDIO_BACKUP_DIRECTORY','data/backups/studio'),os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'),database)
                            return {'name':result.name,'verified':True}
                        await run_one(queue,{'backup':perform})
                    except Exception:
                        with repo.connection() as db:
                            db.execute("INSERT INTO studio_operational_state(key,value) VALUES('backup','{\"status\":\"error\"}') ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()")
            if Path(database).is_file():
                from azella.studio.universal_api import issues
                from azella.group_workspaces import groups
                await asyncio.to_thread(issues,database,0,repo)
                for group in await asyncio.to_thread(groups,database,int(os.getenv('TARGET_CHAT_ID','0') or 0)):
                    await asyncio.to_thread(issues,database,group['scope'])
            from azella.studio import version_retention
            try:
                retention=await asyncio.to_thread(version_retention.run,repo,database,int(os.getenv('TARGET_CHAT_ID','0') or 0))
                if isinstance(retention,dict) and not retention.get('enabled',True):
                    with repo.connection() as db:
                        db.execute("UPDATE studio_operational_state SET value='{\"status\":\"disabled\"}'::jsonb,updated_at=now() WHERE key='version_retention' AND value->>'status'='error'")
            except Exception as exc:
                logging.getLogger('studio').error('version_retention_failed %s',type(exc).__name__)
                with repo.connection() as db:
                    db.execute("INSERT INTO studio_operational_state(key,value) VALUES('version_retention','{\"status\":\"error\"}') ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()")
            report=await asyncio.to_thread(health_report,repo)
            if os.getenv('STUDIO_OWNER_INBOX_ENABLED','false')=='true':
                from azella.studio.owner_alerts import collect
                await asyncio.to_thread(collect,repo,report)
                from azella.studio.owner_alerts import deliver
                await deliver(repo)
                if os.getenv('STUDIO_TYPED_ALERTS_ENABLED','false')=='true':report['alerts']=[]  # Typed policies replace generic health alerts; quota alerts below remain.
            if os.getenv('STUDIO_ALERTS_ENABLED','false')=='true':
                pending=[]
                from azella.platform_access import AccessEngine,enabled as private_enabled
                if private_enabled():
                    access=AccessEngine(database)
                    pending=await asyncio.to_thread(access.pending_quota_alerts)
                    for warning in pending:
                        report['alerts'].append('Лимит '+warning['metric']+': '+str(warning['threshold'])+'% ('+warning['kind']+' '+str(warning['subject'])+')')
                from azella import ai_accounting
                ai_pending=await asyncio.to_thread(ai_accounting.pending_alerts,database)
                for warning in ai_pending:
                    report['alerts'].append('Бюджет AI '+warning['scope']+': '+str(warning['threshold'])+'% · '+('новый запрос отклонён' if warning['blocked'] else 'порог резервирования'))
                if report['alerts'] and await notify_owner(repo,report['alerts']):
                    if pending:await asyncio.to_thread(access.finish_quota_alerts,[row['id'] for row in pending])
                    if ai_pending:await asyncio.to_thread(ai_accounting.finish_alerts,database,[row['id'] for row in ai_pending])
        except asyncio.CancelledError:raise
        except Exception as exc:
            logging.getLogger('studio').error('maintenance_failed %s',type(exc).__name__)
            if os.getenv('STUDIO_ALERTS_ENABLED','false')=='true':
                try:await notify_owner(repo,['Ошибка системного обслуживания: '+type(exc).__name__])
                except Exception:logging.getLogger('studio').error('maintenance_alert_failed')
        await asyncio.sleep(60)


async def notify_owner(repo,alerts,*,include_admins=False):
    """Best-effort independent channels with per-channel deduplication and retries.

    An external uptime monitor is still needed when this process/VM is down.
    """
    global _FALLBACK_ALERT_STATE
    import httpx
    from urllib.parse import urlsplit
    owner=os.getenv('OWNER_NOTIFICATION_CHAT_ID',os.getenv('OWNER_ID',''))
    token=os.getenv('BOT_TOKEN','')
    webhook=os.getenv('STUDIO_ALERT_WEBHOOK_URL','')
    channels={}
    if owner.lstrip('-').isdigit() and int(owner)!=0 and token:
        channels['telegram']=('https://api.telegram.org/bot'+token+'/sendMessage',{'chat_id':owner,'text':'Azella Studio:\n'+'\n'.join(alerts)})
    extra=os.getenv('STUDIO_ALERT_ADMIN_IDS','').split(',')[:10]
    wanted=[int(v.strip()) for v in extra if v.strip().isascii() and v.strip().isdigit() and int(v.strip())>0]
    if token and wanted and include_admins:
        users=await asyncio.to_thread(repo.query,"SELECT telegram_id FROM studio_users WHERE enabled AND role='admin' AND telegram_id=ANY(%s)",(wanted,))
        for row in users:
            ident=row['telegram_id']
            from azella.platform_access import enabled as private_enabled,AccessEngine
            if private_enabled():
                try:
                    access=AccessEngine(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
                    if not access.authorize(ident,'admin',minimum='Admin',require_password=False).allowed:continue
                except Exception:continue
            if str(ident)==owner:continue
            channels['admin_'+str(ident)]=('https://api.telegram.org/bot'+token+'/sendMessage',{'chat_id':ident,'text':'Azella Studio:\n'+'\n'.join(alerts)})
    if webhook:
        parsed=urlsplit(webhook)
        if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Independent alert channel requires an HTTPS URL without credentials')
        channels['independent']=(webhook,{'service':'Azella','alerts':alerts})
    if not channels:return False
    signature=hashlib.sha256(json.dumps(sorted(alerts),ensure_ascii=False).encode()).hexdigest()
    try:
        rows=await asyncio.to_thread(repo.query,"SELECT value,updated_at FROM studio_operational_state WHERE key='owner_alert'")
        prior=rows[0] if rows else None
    except Exception:
        # The independent channel must still work while PostgreSQL is down.
        # Keep only one bounded, non-secret fallback signature/channel state.
        prior=_FALLBACK_ALERT_STATE
    age=(datetime.now(timezone.utc)-prior['updated_at']).total_seconds() if prior else None
    same=prior and prior['value'].get('signature')==signature
    if same and age<300:return prior['value'].get('status')=='ok'
    sent=prior['value'].get('sent',[]) if same and age<86400 else []
    if all(name in sent for name in channels):return True
    state={'signature':signature,'sent':list(sent),'status':'attempted'}
    def save():
        global _FALLBACK_ALERT_STATE
        try:
            with repo.connection() as db:
                db.execute("INSERT INTO studio_operational_state(key,value) VALUES('owner_alert',%s::jsonb) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(json.dumps(state),))
        except Exception:
            _FALLBACK_ALERT_STATE={'value':dict(state),'updated_at':datetime.now(timezone.utc)}
    # Reserve before network I/O so a failed remote endpoint does not flood retries.
    await asyncio.to_thread(save)
    async with httpx.AsyncClient(timeout=15,trust_env=False,follow_redirects=False) as client:
        for name,(url,payload) in channels.items():
            if name in sent:continue
            try:
                result=await client.post(url,json=payload)
                result.raise_for_status()
                if (name=='telegram' or name.startswith('admin_')) and not result.json().get('ok'):raise ValueError('Telegram rejected notification')
                state['sent'].append(name)
            except Exception:
                # URL and exception text may contain tokens; record only the channel.
                state.setdefault('failed',[]).append(name)
    state['status']='ok' if not state.get('failed') else 'partial'
    await asyncio.to_thread(save)
    return state['status']=='ok'



def heartbeat(repo, name):
    with repo.connection() as db:
        db.execute("INSERT INTO studio_operational_state(key,value) VALUES(%s,'{\"status\":\"ok\"}') ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()", ('worker_' + name,))


def prune_backups(root, keep=7):
    """Remove only older complete, verified bundles after verifying enough newer copies."""
    keep = int(keep)
    if keep == 0: return []
    if not 2 <= keep <= 365: raise ValueError('Хранение копий: 2–365, 0 отключает удаление')
    root = Path(root)
    if not root.exists(): return []
    valid = []
    for folder in root.glob('studio-*'):
        if folder.is_symlink() or not (folder.is_dir() or folder.is_file() and folder.suffix=='.azbackup'): continue
        try:
            manifest = verify_bundle(folder)
            created = datetime.fromisoformat(manifest['created_at'])
            if created.tzinfo is None: continue
            valid.append((created, folder))
        except (OSError, ValueError, KeyError):
            continue  # Never delete incomplete/unverified copies automatically.
    valid.sort(key=lambda entry: (entry[0], entry[1].name), reverse=True)
    removed = []
    for _, folder in valid[keep:]:
        if folder.is_file():folder.unlink()
        else:shutil.rmtree(folder)
        removed.append(folder.name)
    return removed
