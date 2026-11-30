"""Price snapshots and conservative AI budgets; estimates are never payments."""
import time
from datetime import datetime, timezone
from azella_core.catalog_storage import transaction, reading

DDL = '''
CREATE TABLE IF NOT EXISTS ai_costs(request_id INTEGER PRIMARY KEY,day TEXT NOT NULL,group_id INTEGER,module TEXT NOT NULL,input_price INTEGER NOT NULL,output_price INTEGER NOT NULL,reserved INTEGER NOT NULL,estimated_microusd INTEGER,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ai_costs_day ON ai_costs(day);
CREATE INDEX IF NOT EXISTS ai_costs_created ON ai_costs(created);
CREATE TABLE IF NOT EXISTS ai_budget_alerts(id INTEGER PRIMARY KEY,scope TEXT NOT NULL,period TEXT NOT NULL,threshold INTEGER NOT NULL,budget INTEGER NOT NULL,reserved INTEGER NOT NULL,proposed INTEGER NOT NULL,blocked INTEGER NOT NULL,created REAL NOT NULL,delivered INTEGER NOT NULL DEFAULT 0,UNIQUE(scope,period,threshold));
'''

def check(db, day, reserve, daily_budget, monthly_budget=0, thresholds=(50,80,100)):
    _schema(db)
    daily=db.execute('SELECT COALESCE(sum(reserved),0) FROM ai_daily WHERE day=?',(day,)).fetchone()[0]
    monthly=db.execute('SELECT COALESCE(sum(reserved),0) FROM ai_daily WHERE day>=? AND day<?',(day[:7]+'-01',day[:7]+'-32')).fetchone()[0]
    blocked=False
    for scope,period,used,budget in [('day',day,daily,daily_budget),('month',day[:7],monthly,monthly_budget)]:
        if budget<=0 and scope=='month':continue
        exhausted=used+reserve>budget
        blocked=blocked or exhausted
        for threshold in sorted(set(thresholds)|{100}):
            if (used+reserve)*100>=budget*threshold:
                db.execute('INSERT OR IGNORE INTO ai_budget_alerts(scope,period,threshold,budget,reserved,proposed,blocked,created) VALUES(?,?,?,?,?,?,?,?)',(scope,period,threshold,budget,used,reserve,int(exhausted),time.time()))
    return blocked

def _schema(db):
    # executescript commits an existing SQLite transaction. Keep admission atomic.
    for sql in DDL.split(';'):
        if sql.strip():db.execute(sql)

def snapshot(db, request_id, day, reserve, input_price, output_price, group_id=None):
    db.execute('INSERT INTO ai_costs(request_id,day,group_id,module,input_price,output_price,reserved,created) VALUES(?,?,?,?,?,?,?,?)',(request_id,day,group_id,'ai',input_price,output_price,reserve,time.time()))

def finish(db, request_id, answer):
    _schema(db)
    if answer is not None:
        db.execute('UPDATE ai_costs SET estimated_microusd=(?*input_price+?*output_price+999999)/1000000 WHERE request_id=?',(answer.input_tokens,answer.output_tokens,request_id))

def report(db,start,end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_costs'").fetchone():return []
    return [dict(r) for r in db.execute('''SELECT c.day,c.module,c.group_id,count(*) AS requests,sum(c.reserved) AS conservative_reserved_microusd,sum(c.estimated_microusd) AS estimated_microusd,sum(CASE WHEN c.estimated_microusd IS NULL THEN 1 ELSE 0 END) AS unknown_cost_requests FROM ai_costs c WHERE c.created>=? AND c.created<? GROUP BY c.day,c.module,c.group_id ORDER BY c.day,c.group_id''',(start,end))]

def pending_alerts(path):
    with transaction(path) as db:
        _schema(db)
        day=datetime.now(timezone.utc).date().isoformat()
        return [dict(r) for r in db.execute('SELECT * FROM ai_budget_alerts WHERE delivered=0 AND ((scope=\'day\' AND period=?) OR (scope=\'month\' AND period=?)) ORDER BY id LIMIT 50',(day,day[:7]))]

def finish_alerts(path,ids):
    with transaction(path) as db:
        _schema(db)
        db.executemany('UPDATE ai_budget_alerts SET delivered=1 WHERE id=?',[(i,) for i in ids])
