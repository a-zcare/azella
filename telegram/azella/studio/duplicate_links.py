"""Transactional, reversible relationship preservation for an explicit admin merge."""
from azella.studio.accounts import allows


def require_admin(db,actor):
    user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled',(actor,)).fetchone()
    if not user or user['role']!='admin' or not allows(user,'library'):raise PermissionError('Administrator required to reconcile shared references')


def state(db,ids):
    return dict(refs=[dict(r) for r in db.execute("SELECT collection_id,library_key,record_id,position,pinned FROM studio_collection_refs WHERE library_key='global' AND record_id=ANY(%s) ORDER BY collection_id,record_id",(ids,))],media=[dict(r) for r in db.execute('SELECT item_id,media_id FROM studio_item_media WHERE item_id=ANY(%s) ORDER BY item_id,media_id',(ids,))],
       collections=[dict(r) for r in db.execute('SELECT collection_id,item_id,position,pinned FROM studio_collection_items WHERE item_id=ANY(%s) ORDER BY collection_id,item_id',(ids,))],
       primary=[dict(r) for r in db.execute('SELECT id,primary_media_id FROM studio_items WHERE id=ANY(%s) ORDER BY id',(ids,))])


def prepare(db,actor,target,source):
    require_admin(db,actor);ids=sorted([target,source]);before=state(db,ids)
    after=dict(refs=[dict(r) for r in before['refs']],media=[dict(r) for r in before['media']],collections=[dict(r) for r in before['collections']],primary=[dict(r) for r in before['primary']])
    existing={r['media_id'] for r in before['media'] if r['item_id']==target}
    for row in before['media']:
        if row['item_id']==source and row['media_id'] not in existing:after['media'].append(dict(item_id=target,media_id=row['media_id']));existing.add(row['media_id'])
    image_ids={r['id'] for r in db.execute("SELECT id FROM studio_media WHERE id=ANY(%s) AND mime IN ('image/jpeg','image/png','image/webp')",(sorted(existing),))}
    if len(image_ids)>5:raise ValueError('Merge would exceed five images; explicitly review images first. Originals remain intact.')
    known={r['collection_id'] for r in before['collections'] if r['item_id']==target}
    for row in before['collections']:
        if row['item_id']==source and row['collection_id'] not in known:after['collections'].append(dict(row,item_id=target));known.add(row['collection_id'])
    known_refs={r['collection_id'] for r in before['refs'] if r['record_id']==target}
    for row in before['refs']:
        if row['record_id']==source and row['collection_id'] not in known_refs:after['refs'].append(dict(row,record_id=target));known_refs.add(row['collection_id'])
    after['refs'].sort(key=lambda r:(r['collection_id'],r['record_id']))
    source_primary=next(r['primary_media_id'] for r in before['primary'] if r['id']==source)
    for row in after['primary']:
        if row['id']==target and row['primary_media_id'] is None:row['primary_media_id']=source_primary or (min(image_ids) if image_ids else None)
    after['media'].sort(key=lambda r:(r['item_id'],r['media_id']));after['collections'].sort(key=lambda r:(r['collection_id'],r['item_id']))
    return dict(type='duplicate_links',ids=ids,before=before,after=after)


def validate(db,actor,context):
    require_admin(db,actor)
    db.execute('LOCK TABLE studio_collection_refs IN SHARE ROW EXCLUSIVE MODE')
    # Item FOR UPDATE locks in the caller also fence FK-based insertions. Lock the
    # relevant collections before comparison to preserve concurrent pin/order edits.
    collections=sorted({r['collection_id'] for r in context['before']['collections']+context['before']['refs']})
    if collections:db.execute('SELECT id FROM studio_collections WHERE id=ANY(%s) ORDER BY id FOR UPDATE',(collections,)).fetchall()
    if state(db,context['ids'])!=context['before']:raise ValueError('Images or collection references changed; review the merge again')


def apply(db,context):
    desired=context['after'];ids=context['ids']
    current=state(db,ids)
    wanted_media={(r['item_id'],r['media_id']) for r in desired['media']}
    old_media={(r['item_id'],r['media_id']) for r in current['media']}
    for item,media in sorted(old_media-wanted_media):db.execute('DELETE FROM studio_item_media WHERE item_id=%s AND media_id=%s',(item,media))
    for item,media in sorted(wanted_media-old_media):db.execute('INSERT INTO studio_item_media(item_id,media_id) VALUES(%s,%s)',(item,media))
    wanted={(r['collection_id'],r['item_id']):r for r in desired['collections']}
    present={(r['collection_id'],r['item_id']):r for r in current['collections']}
    changed=set()
    for key in sorted(set(present)-set(wanted)):
        db.execute('DELETE FROM studio_collection_items WHERE collection_id=%s AND item_id=%s',key);changed.add(key[0])
    for key,row in wanted.items():
        if present.get(key)==row:continue
        db.execute('INSERT INTO studio_collection_items(collection_id,item_id,position,pinned) VALUES(%s,%s,%s,%s) ON CONFLICT(collection_id,item_id) DO UPDATE SET position=excluded.position,pinned=excluded.pinned',(row['collection_id'],row['item_id'],row['position'],row['pinned']));changed.add(key[0])
    wanted_refs={(r['collection_id'],r['record_id']):r for r in desired['refs']}
    old_refs={(r['collection_id'],r['record_id']):r for r in current['refs']}
    for key in sorted(set(old_refs)-set(wanted_refs)):
        db.execute("DELETE FROM studio_collection_refs WHERE collection_id=%s AND library_key='global' AND record_id=%s",key);changed.add(key[0])
    for key,row in wanted_refs.items():
        if old_refs.get(key)==row:continue
        db.execute("INSERT INTO studio_collection_refs(collection_id,library_key,record_id,position,pinned) VALUES(%s,'global',%s,%s,%s) ON CONFLICT(collection_id,library_key,record_id) DO UPDATE SET position=excluded.position,pinned=excluded.pinned",(row['collection_id'],row['record_id'],row['position'],row['pinned']));changed.add(key[0])
    if changed:db.execute('UPDATE studio_collections SET revision=revision+1,updated_at=now() WHERE id=ANY(%s)',(sorted(changed),))
    for row in desired['primary']:db.execute('UPDATE studio_items SET primary_media_id=%s WHERE id=%s',(row['primary_media_id'],row['id']))
