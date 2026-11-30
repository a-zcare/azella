"""Owner release checks and bounded shared-catalog aggregates. Never sends or repairs."""
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing


def require_owner(user):
    from azella.platform_access import AccessEngine
    from azella import modules
    owner = AccessEngine(modules.database()).owner_id
    if not owner or user.get('role') != 'admin' or user.get('telegram_id') != owner:
        raise PermissionError('Linked owner account required')


def readiness(repo):
    from azella.studio.preflight import memory_report
    from azella.catalog_publishing import routing_readiness
    checks = []
    def add(key, status, explanation, repair, evidence='local'):
        checks.append(dict(key=key,status=status,explanation=explanation,repair=repair,evidence=evidence))
    add('owner_identity','PASS','This endpoint requires the currently linked owner and admin role.','Manage identity through the existing secure owner recovery procedure.')
    origin=os.getenv('STUDIO_PUBLIC_ORIGIN','')
    secure=os.getenv('STUDIO_COOKIE_SECURE','false').lower()=='true'
    add('studio_transport','PASS' if origin.startswith('https://') and secure else 'WARNING',
        'HTTPS origin and secure session cookie configuration checked locally only.',
        'Use HTTPS with secure cookies, or a private SSH tunnel; verify proxy and session behavior.')
    add('telegram_credentials','PASS' if os.getenv('BOT_TOKEN') else 'BLOCKED',
        'Only credential availability is checked; identity and permissions are not probed.',
        'Configure BOT_TOKEN through the secure service environment.')
    add('private_access','PASS' if os.getenv('AZELLA_PRIVATE_ACCESS','false').lower()=='true' else 'WARNING',
        'Private access configuration is not an audit of every allowlist entry.',
        'Review the existing Access dashboard and owner/group grants.')
    try:
        with repo.connection() as db:
            db.execute('SET TRANSACTION READ ONLY')
            db.execute("SET LOCAL statement_timeout='2000ms'")
            versions={int(r['version']) for r in db.execute('SELECT version FROM studio_migrations')}
        expected={int(p.name.split('_')[0]) for p in (Path(__file__).parent/'migrations').glob('*.sql')}
        missing=sorted(expected-versions)
        add('postgres_migrations','BLOCKED' if missing else 'PASS',
            'Missing migration versions: '+','.join(map(str,missing)) if missing else 'PostgreSQL is reachable; all packaged migration versions are present.',
            'Rehearse migrations on an authorized isolated copy before deployment.')
    except Exception:
        add('postgres_migrations','BLOCKED','PostgreSQL/schema check unavailable.','Check connectivity and migration prerequisites securely.')
    path=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            # A bounded connection probe, not an unbounded integrity scan.
            db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
        add('sqlite','PASS','SQLite opened read-only; full integrity remains a separate copy audit.','Run the coordinated-copy acceptance procedure.')
    except (sqlite3.Error,OSError):
        add('sqlite','BLOCKED','SQLite could not be opened read-only.','Connect the existing bot database; this check never creates it.')
    media=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))
    add('media_storage','PASS' if media.is_dir() and os.access(media,os.R_OK|os.W_OK) else 'BLOCKED',
        'Directory access only; referenced image content and rights require record validation.',
        'Configure managed media directory ownership and run the publication audit.')
    disk=shutil.disk_usage(media if media.is_dir() else '.')
    add('disk','WARNING' if disk.free<max(256*1024**2,disk.total*.05) else 'PASS',
        str(disk.free//1024**2)+' MiB free.','Free space using reviewed retention procedures; never delete catalog media blindly.')
    memory=memory_report()
    add('memory','WARNING' if memory['available_mb'] is None or memory['available_mb']<128 else 'PASS',
        'Available MiB: '+str(memory['available_mb'])+'; effective limit MiB: '+str(memory['effective_limit_mb']),
        'Keep jobs bounded and avoid concurrent heavy imports or image processing.')
    add('backup_configuration','PASS' if os.getenv('STUDIO_BACKUP_ENABLED','false')=='true' else 'WARNING',
        'Configuration only; backup freshness and recovery are separate checks.',
        'Review backup freshness in Operations and verify a coordinated isolated restore.')
    try:
        routing=routing_readiness(repo)
        add('category_topics','PASS' if routing['distinct_configuration_ready'] else 'BLOCKED',
            'Stored mapping configuration only; individual live topic existence is unverified.',
            'Configure actual category topic IDs in Publishing; do not use general chat.')
    except Exception:
        routing=None
        add('category_topics','BLOCKED','Routing configuration unavailable.','Check schema and existing topic bindings.')
    try:
        queue=repo.query('SELECT status,count(*) AS count FROM studio_catalog_outbox GROUP BY status')
        risky=sum(r['count'] for r in queue if r['status'] in ('failed','uncertain','sending'))
        add('queue_review','WARNING' if risky else 'PASS',str(risky)+' failed, uncertain or in-flight jobs; no jobs were changed.',
            'Review receipts and reconcile uncertain delivery; never blindly retry.')
        state=repo.query("SELECT key,value,updated_at FROM studio_operational_state WHERE key IN ('backup','worker_catalog-publishing')")
        backup=next((r for r in state if r['key']=='backup'),None)
        fresh=backup and backup['value'].get('verified') and backup['value'].get('status')=='ok' and (datetime.now(timezone.utc)-backup['updated_at']).total_seconds()<90000
        add('backup_freshness','PASS' if fresh else 'WARNING','Verified recent backup marker present.' if fresh else 'No verified backup marker from the last 25 hours.',
            'Check compatible PostgreSQL tools, coordinated media capture and isolated restore; a marker is not recovery proof.')
    except Exception:
        add('queue_review','BLOCKED','Queue/operational state unavailable.','Check schema and Operations without enabling workers.')
    add('external_acceptance','BLOCKED','Real backup restore, forum topics, bot permissions and live samples have not been verified by this local check.',
        'Complete OWNER_PUBLICATION_ACCEPTANCE.md; live samples require separate owner approval.','external')
    return dict(checked_at=datetime.now(timezone.utc).isoformat(),checks=checks,routing=routing,
        summary={s:sum(c['status']==s for c in checks) for s in ('PASS','WARNING','BLOCKED')},
        sending=False,production_approval=False)


def analytics(repo, days=30):
    """Aggregates shared Studio data only, with DB time/row budgets and no payloads."""
    if isinstance(days,bool) or str(days) not in ('7','30','90'):raise ValueError('Range must be 7, 30 or 90 days')
    days=int(days)
    with repo.connection() as db:
        db.execute('SET TRANSACTION READ ONLY')
        db.execute("SET LOCAL statement_timeout='2000ms'")
        categories=db.execute('''SELECT kind,count(*) AS total,
            count(*) FILTER(WHERE lifecycle IN ('approved','published') AND review_revision=revision) AS approved,
            count(*) FILTER(WHERE primary_media_id IS NULL) AS missing_primary
            FROM studio_items WHERE NOT archived AND trashed_at IS NULL GROUP BY kind ORDER BY kind LIMIT 100''').fetchall()
        activity=db.execute('''SELECT created_at::date AS day,count(*) AS count FROM studio_items
            WHERE created_at>=now()-(%s * interval '1 day') AND NOT archived AND trashed_at IS NULL
            GROUP BY created_at::date ORDER BY day LIMIT 91''',(days,)).fetchall()
        queue=db.execute('''SELECT status,count(*) AS count,sum(attempts) AS attempts FROM studio_catalog_outbox
            WHERE created_at>=now()-(%s * interval '1 day') GROUP BY status LIMIT 20''',(days,)).fetchall()
        published=db.execute('''SELECT i.kind,count(*) AS count FROM studio_catalog_publications p
            JOIN studio_items i ON i.id=p.item_id WHERE p.updated_at>=now()-(%s * interval '1 day')
            GROUP BY i.kind ORDER BY i.kind LIMIT 100''',(days,)).fetchall()
        tags=db.execute('''SELECT t.name,count(*) AS count FROM studio_item_tags it
            JOIN studio_tags t ON t.id=it.tag_id JOIN studio_items i ON i.id=it.item_id
            WHERE NOT i.archived AND i.trashed_at IS NULL GROUP BY t.id,t.name ORDER BY count(*) DESC,t.name LIMIT 20''').fetchall()
    with repo.connection() as db:
        db.execute('SET TRANSACTION READ ONLY')
        db.execute("SET LOCAL statement_timeout='2000ms'")
        audit_activity=db.execute("SELECT action,count(*) AS count,count(DISTINCT user_id) AS actors FROM studio_audit WHERE action IN ('item_created','item_updated','batch_applied') AND created_at>=now()-(%s*interval '1 day') GROUP BY action",(days,)) .fetchall()
        search_activity=db.execute("SELECT key,value->>'count' AS count FROM studio_operational_state WHERE key LIKE 'usage:search:%%' AND updated_at>=now()-(%s*interval '1 day') ORDER BY key DESC LIMIT 3000",(min(days,30),)) .fetchall()
        performance=db.execute("SELECT count(*) AS observed,avg(attempt_ms) AS mean_attempt_ms FROM studio_catalog_versions WHERE attempt_ms IS NOT NULL AND created_at>=now()-(%s*interval '1 day')",(days,)) .fetchall()
        throughput=db.execute("SELECT outcome,count(*) AS count FROM studio_catalog_versions WHERE created_at>=now()-(%s*interval '1 day') GROUP BY outcome",(days,)) .fetchall()
    from azella.usage_metrics import summary
    usage=summary(os.getenv('DATABASE_PATH','data/azella.sqlite3'),days)
    return dict(usage=usage,shared_audit_activity=audit_activity,shared_searches=search_activity,attempt_performance=performance,delivery_versions=throughput,days=days,scope='shared Studio catalog only',categories=categories,activity=activity,
        queue=queue,published=published,tags=tags,unavailable=['Usage before opt-in counter collection','Private library contents/activity','Uninstrumented non-publishing worker durations','Exhaustive duplicate counts'],
        caption='Publication counts use latest receipt update time, not first-send throughput.')


def publication_history(repo, *, before=0, status='', category=''):
    """Keyset page of the existing outbox and exact stored delivery plan/receipts."""
    from azella.studio.domain import TYPES
    statuses={'','queued','sending','sent','failed','uncertain','stale','cancelled'}
    if status not in statuses or category and category not in TYPES:raise ValueError('Invalid history filter')
    if isinstance(before,bool):raise ValueError('Invalid cursor')
    before=int(before)
    if before<0 or before>2**63-1:raise ValueError('Invalid cursor')
    clauses=['true'];params=[]
    for clause,value in [('q.id<%s',before),('q.status=%s',status),('i.kind=%s',category)]:
        if value:clauses.append(clause);params.append(value)
    with repo.connection() as db:
        db.execute('SET TRANSACTION READ ONLY');db.execute("SET LOCAL statement_timeout='2000ms'")
        rows=db.execute('''SELECT q.id,q.item_id,i.title,i.kind,q.revision,q.actor_id,q.status,q.attempts,
            q.destination,q.created_at,q.updated_at,q.plan,q.progress,q.inflight,
            p.topic_id,p.revision AS receipt_revision,p.messages
            FROM studio_catalog_outbox q JOIN studio_items i ON i.id=q.item_id
            LEFT JOIN studio_catalog_publications p ON p.item_id=q.item_id WHERE '''+' AND '.join(clauses)+
            ' ORDER BY q.id DESC LIMIT 51',params).fetchall()
    more=len(rows)>50;rows=rows[:50]
    return dict(rows=rows,next_before=rows[-1]['id'] if more else None,
        receipt_note='Receipts are latest known state; job plan/progress are delivery evidence, not a fabricated historical snapshot.',sending=False)


def quality_page(repo, actor, *, after=0, category=''):
    from azella.catalog_publishing import item_preview, duplicate_review_page
    from azella.studio.quality import inspect_item
    from azella.studio.domain import TYPES
    after=int(after)
    if after<0 or after>2**63-1 or category and category not in TYPES:raise ValueError('Invalid quality filter')
    params=[after];where=''
    if category:where=' AND kind=%s';params.append(category)
    rows=repo.query('SELECT id FROM studio_items WHERE id>%s AND NOT archived AND trashed_at IS NULL'+where+' ORDER BY id LIMIT 21',params)
    results=[]
    for row in rows[:20]:
        item=repo.item(row['id'])
        if not item or item.get('trashed_at') or item.get('archived'):continue
        preview=item_preview(repo,actor,row['id'])
        rights=repo.query("SELECT 1 FROM studio_media WHERE id=%s AND (btrim(license)='' OR btrim(attribution)='')",(preview['media_id'],))
        findings=inspect_item(dict(item,has_image=bool(preview['media_id']),missing_media_rights=bool(rights)))
        states=repo.query("SELECT status FROM studio_catalog_outbox WHERE item_id=%s AND status IN ('failed','uncertain','sending') ORDER BY id DESC LIMIT 3",(item['id'],))
        findings.extend(dict(code='publication_'+r['status'],severity='error',field='publication') for r in states)
        issues=[dict(code=code,severity='error',field='publication') for code in preview['blockers']]
        issues+=findings
        results.append(dict(id=item['id'],title=item['title'],category=item['kind'],revision=item['revision'],issues=issues,
            caption_units=preview['caption']['units'],eligible=preview['eligible']))
    # Reuse indexed matching and the same bounded source page. Never compare all pairs.
    duplicates=duplicate_review_page(repo,actor,category=category or None,after_id=after,limit=20)
    return dict(rows=results,duplicates=duplicates,next_after=rows[19]['id'] if len(rows)>20 else None,
        scope='shared',page_size=20,sending=False,complete_duplicate_clearance=False)
