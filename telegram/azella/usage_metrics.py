"""Opt-in daily counters; no text, names, raw user IDs or raw group IDs."""
import hashlib
import hmac
import os
from datetime import datetime,timezone,timedelta
from pathlib import Path
from azella_core.catalog_storage import transaction,reading


def record(path,command,user_id,chat_id,*,category=''):
    from azella.bot_commands import CATALOG
    if os.getenv('AZELLA_METRICS_ENABLED','false')!='true':return False
    if not Path(path).is_file():return False
    key=os.getenv('AZELLA_METRICS_KEY','')
    if len(key)<32 or command not in CATALOG:return False
    from azella.studio.domain import TYPES
    category=category if category in TYPES else ''
    digest=lambda v:hmac.new(key.encode(),str(v).encode(),hashlib.sha256).hexdigest()
    actor=digest('user:'+str(user_id));scope=digest('group:'+str(chat_id)) if chat_id<0 else 'personal'
    day=datetime.now(timezone.utc).date();cutoff=(day-timedelta(days=30)).isoformat()
    with transaction(path) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS usage_daily(day TEXT NOT NULL,command TEXT NOT NULL,
            actor TEXT NOT NULL,scope TEXT NOT NULL,category TEXT NOT NULL,count INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(day,command,actor,scope,category))''')
        db.execute('DELETE FROM usage_daily WHERE rowid IN(SELECT rowid FROM usage_daily WHERE day<? LIMIT 200)',(cutoff,))
        db.execute('''INSERT INTO usage_daily(day,command,actor,scope,category) VALUES(?,?,?,?,?)
            ON CONFLICT(day,command,actor,scope,category) DO UPDATE SET count=count+1''',
            (day.isoformat(),command,actor,scope,category))
    return True


def summary(path,days=30):
    if days not in (7,30,90):raise ValueError('Invalid range')
    if not Path(path).is_file():return dict(available=False,reason='Bot database unavailable')
    cutoff=(datetime.now(timezone.utc).date()-timedelta(days=min(days,30)-1)).isoformat()
    with reading(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='usage_daily'").fetchone():return dict(available=False,reason='Opt-in counters have not collected data')
        rows=[dict(r) for r in db.execute('SELECT command,sum(count) AS count FROM usage_daily WHERE day>=? GROUP BY command ORDER BY count DESC LIMIT 100',(cutoff,))]
        active=dict(db.execute("SELECT count(DISTINCT actor) AS users,count(DISTINCT CASE WHEN scope!='personal' THEN scope END) AS groups FROM usage_daily WHERE day>=?",(cutoff,)).fetchone())
    return dict(available=True,commands=rows,active=active,retention_days=30,effective_days=min(days,30),
        semantics='Authorized-path command invocations, not successful operations; no historical backfill')
