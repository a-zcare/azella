"""Reversible media relationships; bytes are retained for versions and receipts."""
from azella.studio.content_tools import snapshot
import json


def change(repo,actor,ident,data):
    if data.get('operation') not in ('primary','detach'):raise ValueError('Выбери обложку или отключение фото')
    if data.get('confirm') is not True:raise ValueError('Подтверди изменение изображения')
    with repo.connection() as db:
        item=snapshot(db,int(ident),lock=True)
        if item['revision']!=data.get('revision'):raise ValueError('Карточка изменилась')
        media=int(data['media_id'])
        if not db.execute("SELECT 1 FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND im.media_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp')",(item['id'],media)).fetchone():raise ValueError('Фото не связано с этой карточкой')
        db.execute('INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,%s)',(item['id'],item['revision'],json.dumps(item,default=str),actor))
        if data['operation']=='primary':
            db.execute("UPDATE studio_items SET primary_media_id=%s,revision=revision+1,lifecycle='draft',review_revision=NULL,reviewed_by=NULL WHERE id=%s",(media,item['id']))
        else:
            db.execute('DELETE FROM studio_item_media WHERE item_id=%s AND media_id=%s',(item['id'],media))
            db.execute("UPDATE studio_items SET primary_media_id=CASE WHEN primary_media_id=%s THEN NULL ELSE primary_media_id END,revision=revision+1,lifecycle='draft',review_revision=NULL,reviewed_by=NULL WHERE id=%s",(media,item['id']))
        repo.audit(db,actor,'item_media_'+data['operation'],{'item_id':item['id'],'media_id':media})
    return {'ok':True}


def attach_discovered(repo,actor,ident,revision,asset):
    """Attach reviewed managed bytes with CAS/history, retaining the old primary."""
    from azella.studio.content_tools import write_snapshot
    with repo.connection() as db:
        original=snapshot(db,int(ident),lock=True)
        if original['revision']!=revision or original['archived']:raise ValueError('Record changed; search or review again')
        prior=db.execute('SELECT m.id FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.digest=%s',(int(ident),asset['digest'])).fetchone()
        if prior:return {'id':prior['id'],'revision':original['revision'],'duplicate':True}
        if db.execute("SELECT count(*) AS n FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp')",(int(ident),)).fetchone()['n']>=5:raise ValueError('At most five images; existing photos are preserved')
        write_snapshot(repo,db,original,dict(original,editorial_state='draft'),actor,exact_state=True)
        row=db.execute('''INSERT INTO studio_media(digest,filename,mime,size,source_url,license,attribution,item_id)
         VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(digest) DO UPDATE SET digest=excluded.digest RETURNING id''',
         (asset['digest'],asset['filename'],asset['mime'],asset['size'],asset['source_url'],asset['license'],asset['attribution'],int(ident))).fetchone()
        db.execute('INSERT INTO studio_item_media(item_id,media_id) VALUES(%s,%s) ON CONFLICT DO NOTHING',(int(ident),row['id']))
        db.execute('UPDATE studio_items SET primary_media_id=coalesce(primary_media_id,%s) WHERE id=%s',(row['id'],int(ident)))
        repo.audit(db,actor,'media.discovered_attached',{'item_id':int(ident),'media_id':row['id']})
        return {'id':row['id'],'revision':original['revision']+1,'duplicate':False}
