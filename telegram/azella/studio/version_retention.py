"""Opt-in bounded version pruning. Media and recycle-bin history stay protected."""
import json
import os
from pathlib import Path
from azella_core.catalog_storage import transaction

MAX_ITEMS=50
MAX_ROWS=5000


def settings():
    raw=os.getenv('AZELLA_LIBRARY_VERSION_KEEP','50')
    if not raw.isascii() or not raw.isdecimal() or not 1<=int(raw)<=1000:
        raise ValueError('AZELLA_LIBRARY_VERSION_KEEP must be 1..1000')
    return dict(enabled=os.getenv('AZELLA_VERSION_PRUNE_ENABLED','false').lower()=='true',keep=int(raw),max_items=MAX_ITEMS,max_rows=MAX_ROWS,media_deleted=False,trash_history_preserved=True)


def prune_sqlite(path):
    policy=settings()
    result=dict(deleted=0,items=0,blocked=False)
    if not policy['enabled'] or not Path(path).is_file():return result
    if Path(path).is_symlink() or Path(path).parent.is_symlink():raise ValueError('Unsafe library path')
    with transaction(path) as db:
        tables={r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'catalog_versions','items'}<=tables:return result
        # Unknown references might be part of a still-live restore workflow.
        for name in tables:
            quoted='"'+name.replace('"','""')+'"'
            if any(fk['table']=='catalog_versions' for fk in db.execute('PRAGMA foreign_key_list('+quoted+')')):
                return dict(result,blocked=True)
        db.execute('CREATE INDEX IF NOT EXISTS idx_catalog_versions_retention ON catalog_versions(item_id,id)')
        candidates=db.execute("""SELECT v.item_id FROM catalog_versions v JOIN items i ON i.id=v.item_id
            WHERE json_valid(i.payload) AND json_extract(i.payload,'$._studio_group_trashed_at') IS NULL
            GROUP BY v.item_id HAVING count(*)>? ORDER BY v.item_id LIMIT ?""",(policy['keep'],MAX_ITEMS)).fetchall()
        for item in candidates:
            remaining=MAX_ROWS-result['deleted']
            if not remaining:break
            removed=db.execute('''DELETE FROM catalog_versions WHERE id IN (
                SELECT id FROM catalog_versions WHERE item_id=? AND id NOT IN (
                    SELECT id FROM catalog_versions WHERE item_id=? ORDER BY id DESC LIMIT ?)
                ORDER BY id LIMIT ?)''',(item['item_id'],item['item_id'],policy['keep'],remaining)).rowcount
            result['deleted']+=removed;result['items']+=bool(removed)
        if result['deleted'] and 'audit_log' in tables:
            db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,NULL,?)',('version_retention',json.dumps(dict(result,keep=policy['keep']))))
    return result


def prune_global(repo):
    policy=settings();result=dict(deleted=0,items=0,blocked=False)
    if not policy['enabled']:return result
    with repo.connection() as db:
        # Retain everything if an extension adds an unknown version foreign key.
        if db.execute("SELECT 1 FROM pg_constraint WHERE contype='f' AND confrelid='studio_item_versions'::regclass LIMIT 1").fetchone():
            return dict(result,blocked=True)
        rows=db.execute('''SELECT v.item_id FROM studio_item_versions v JOIN studio_items i ON i.id=v.item_id
            WHERE i.trashed_at IS NULL GROUP BY v.item_id HAVING count(*)>%s ORDER BY v.item_id LIMIT %s''',(policy['keep'],MAX_ITEMS)).fetchall()
        for item in rows:
            if result['deleted']>=MAX_ROWS:break
            current=db.execute('SELECT id FROM studio_items WHERE id=%s AND trashed_at IS NULL FOR UPDATE',(item['item_id'],)).fetchone()
            if not current:continue
            count=db.execute('''DELETE FROM studio_item_versions WHERE id IN (
                SELECT id FROM studio_item_versions WHERE item_id=%s AND id NOT IN (
                    SELECT id FROM studio_item_versions WHERE item_id=%s ORDER BY revision DESC,id DESC LIMIT %s)
                ORDER BY revision,id LIMIT %s)''',(item['item_id'],item['item_id'],policy['keep'],MAX_ROWS-result['deleted'])).rowcount
            result['deleted']+=count;result['items']+=bool(count)
        if result['deleted']:repo.audit(db,None,'version_retention',dict(result,keep=policy['keep']))
    return result


def run(repo,root,primary=0):
    """One library per maintenance tick; persistent round robin avoids starvation."""
    policy=settings()
    if not policy['enabled']:return dict(enabled=False,deleted=0)
    from azella.group_workspaces import groups,database
    paths={str(Path(root).absolute())}
    if Path(root).is_file():
        for group in groups(root,primary):
            if group['document'].get('active'):paths.add(str(Path(database(root,group['scope'],primary)).absolute()))
    targets=['global']+sorted(paths)
    with repo.connection() as db:
        # Persist rotation without holding PostgreSQL locks over SQLite writers.
        row=db.execute("SELECT value FROM studio_operational_state WHERE key='version_retention'").fetchone()
        previous=row['value'].get('target') if row else None
    index=(targets.index(previous)+1)%len(targets) if previous in targets else 0
    target=targets[index]
    result=prune_global(repo) if target=='global' else prune_sqlite(target)
    with repo.connection() as db:
        db.execute("INSERT INTO studio_operational_state(key,value) VALUES('version_retention',%s::jsonb) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(json.dumps(dict(result,target=target,keep=policy['keep'])),))
    return dict(result,enabled=True)
