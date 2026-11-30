"""Opt-in shared search totals; no terms, identities, private selectors or raw events."""
import os
from datetime import datetime,timezone,timedelta
from azella.studio.domain import TYPES


def search(repo,category=''):
    if os.getenv('AZELLA_METRICS_ENABLED','false')!='true':return
    category=category if category in TYPES else 'all'
    day=datetime.now(timezone.utc).date()
    key='usage:search:'+day.isoformat()+':'+category
    with repo.connection() as db:
        db.execute("SET LOCAL statement_timeout='500ms'")
        db.execute("""INSERT INTO studio_operational_state(key,value) VALUES(%s,'{"count":1}'::jsonb)
            ON CONFLICT(key) DO UPDATE SET value=jsonb_build_object('count',(studio_operational_state.value->>'count')::bigint+1),updated_at=now()""",(key,))
        db.execute("DELETE FROM studio_operational_state WHERE key IN(SELECT key FROM studio_operational_state WHERE key LIKE 'usage:search:%%' AND key<%s LIMIT 50)",('usage:search:'+(day-timedelta(days=30)).isoformat(),))
