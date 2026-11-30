"""Local process liveness; it does not claim Telegram connectivity."""
import asyncio,time
from pathlib import Path
from azella_core.catalog_storage import reading,transaction

def pulse(path,now=None):
    with transaction(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS runtime_heartbeats(name TEXT PRIMARY KEY,updated REAL NOT NULL)')
        db.execute("INSERT INTO runtime_heartbeats VALUES('bot',?) ON CONFLICT(name) DO UPDATE SET updated=excluded.updated",(time.time() if now is None else now,))

def status(path,now=None):
    if not Path(path).is_file():return dict(status='unavailable',age_seconds=None)
    with reading(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_heartbeats'").fetchone():return dict(status='unobserved',age_seconds=None)
        row=db.execute("SELECT updated FROM runtime_heartbeats WHERE name='bot'").fetchone()
    if not row:return dict(status='unobserved',age_seconds=None)
    age=max(0,int((time.time() if now is None else now)-row['updated']))
    return dict(status='ok' if age<=180 else 'stale',age_seconds=age)

async def worker(path):
    import logging
    while True:
        try:await asyncio.to_thread(pulse,path)
        except asyncio.CancelledError:raise
        except Exception:logging.getLogger('azella').warning('runtime_heartbeat_failed')
        await asyncio.sleep(30)
