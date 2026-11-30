"""Draft revisions, collection digests and recurring editorial queues."""
from datetime import datetime,timedelta,timezone
import hashlib
import json
from azella.studio.domain import text


class Editorial:
    def edit_post(self,ident,data,user):
        with self.connection() as db:
            row=db.execute('SELECT * FROM studio_posts WHERE id=%s FOR UPDATE',(ident,)).fetchone()
            if not row or row['status'] not in ('draft','approved') or row['revision']!=int(data['revision']):
                raise ValueError('Черновик изменился или уже отправляется')
            body=text(data['body'],1000 if row['media_id'] else 4000)
            if len(body.encode('utf-16-le'))//2>(1000 if row['media_id'] else 4000):raise ValueError('Текст превышает лимит с учётом эмодзи')
            db.execute('INSERT INTO studio_post_versions(post_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,%s)',(ident,row['revision'],json.dumps(row,default=str),user))
            from azella.studio.publications import post_key
            album=[r['media_id'] for r in db.execute('SELECT media_id FROM studio_post_media WHERE post_id=%s ORDER BY position',(ident,))]
            key=post_key(row['channel'],row['destination'],row['thread_id'],row['media_id'],body,album)
            # Any change invalidates approval, even when it previously was approved.
            db.execute("UPDATE studio_posts SET body=%s,dedupe=%s,status='draft',approved_by=NULL,revision=revision+1 WHERE id=%s",(body,key,ident))
            self.audit(db,user,'draft_updated',{'id':ident})

    def series(self,user):
        return self.query('SELECT * FROM studio_series WHERE user_id=%s ORDER BY id',(user,))

    def create_series(self,user,data):
        schedule=data.get('schedule')
        if schedule is not None:
            from azella.studio.schedules import validate_schedule,next_weekly
            schedule=validate_schedule(schedule)
            date=next_weekly(schedule,datetime.now(timezone.utc));interval=7
        else:
            interval=int(data['interval_days']);date=datetime.fromisoformat(data['next_at'])
        if not 1<=interval<=365 or date.tzinfo is None or date<datetime.now(timezone.utc):
            raise ValueError('Укажи будущую дату с часовым поясом и интервал 1–365 дней')
        template=dict(data['template']) if isinstance(data.get('template'),dict) else None
        if not isinstance(template,dict) or template.get('channel') not in ('telegram','facebook'):
            raise ValueError('Некорректный шаблон')
        if schedule is not None:template['schedule']=schedule
        else:template.pop('schedule',None)
        from azella.studio.publications import allowed_destination
        if not allowed_destination(template):raise ValueError('Адресат не разрешён')
        if not template.get('collection_id'):
            body=text(template.get('body'),4000)
            if len(body.encode('utf-16-le'))//2>4000:raise ValueError('Текст рубрики слишком длинный')
        with self.connection() as db:
            if template.get('collection_id') and not db.execute('SELECT 1 FROM studio_collections WHERE id=%s AND user_id=%s',(int(template['collection_id']),user)).fetchone():
                raise ValueError('Коллекция недоступна')
            row=db.execute('INSERT INTO studio_series(user_id,name,template,interval_days,next_at) VALUES(%s,%s,%s::jsonb,%s,%s) RETURNING id',
                (user,text(data['name'],100),json.dumps(template),interval,date)).fetchone()
            self.audit(db,user,'series_created',{'id':row['id']})
            return row['id']

    def toggle_series(self,user,ident,enabled):
        if type(enabled)is not bool:raise ValueError('Некорректный статус')
        with self.connection() as db:
            if not db.execute('UPDATE studio_series SET enabled=%s WHERE id=%s AND user_id=%s RETURNING id',(enabled,ident,user)).fetchone():
                raise ValueError('Рубрика недоступна')

    def materialize_series(self):
        from azella.studio.recommendations import render
        with self.connection() as db:
            rows=db.execute('SELECT s.* FROM studio_series s JOIN studio_users u ON u.id=s.user_id WHERE s.enabled AND s.next_at<=now() AND u.enabled FOR UPDATE OF s SKIP LOCKED LIMIT 20').fetchall()
            count=0
            for series in rows:
                if db.execute('SELECT 1 FROM studio_series_occurrences WHERE series_id=%s AND due_at=%s',(series['id'],series['next_at'])).fetchone():continue
                template=series['template'];item_id=None
                body=template.get('body','')
                if template.get('collection_id'):
                    item=db.execute('''SELECT i.* FROM studio_items i JOIN studio_collection_items ci ON ci.item_id=i.id
                        WHERE ci.collection_id=%s AND NOT i.archived AND NOT EXISTS(SELECT 1 FROM studio_series_occurrences o
                        JOIN studio_posts p ON p.id=o.post_id WHERE o.series_id=%s AND p.item_id=i.id) ORDER BY i.id LIMIT 1''',(int(template['collection_id']),series['id'])).fetchone()
                    if not item:
                        db.execute('UPDATE studio_series SET enabled=false WHERE id=%s',(series['id'],))
                        self.audit(db,series['user_id'],'series_collection_exhausted',{'id':series['id']});continue
                    body=render(item);item_id=item['id']
                key=hashlib.sha256(f"series:{series['id']}:{series['next_at'].isoformat()}".encode()).hexdigest()
                post=db.execute('''INSERT INTO studio_posts(body,channel,destination,thread_id,created_by,dedupe,item_id)
                    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(dedupe) DO UPDATE SET dedupe=excluded.dedupe RETURNING id''',
                    (text(body,4000),template['channel'],template['destination'],template.get('thread_id'),series['user_id'],key,item_id)).fetchone()
                db.execute('INSERT INTO studio_series_occurrences VALUES(%s,%s,%s)',(series['id'],series['next_at'],post['id']))
                # Skip missed intervals instead of flooding the queue after downtime.
                next_at=series['next_at'];now=datetime.now(timezone.utc)
                if template.get('schedule'):
                    from azella.studio.schedules import next_weekly
                    next_at=next_weekly(template['schedule'],now)
                else:
                    while next_at<=now:next_at+=timedelta(days=series['interval_days'])
                db.execute('UPDATE studio_series SET next_at=%s WHERE id=%s',(next_at,series['id']))
                self.audit(db,series['user_id'],'series_draft_created',{'id':series['id'],'post':post['id']});count+=1
            return count

    def digest(self,user,collection_id,reviewed_only=False):
        rows=self.query('''SELECT i.* FROM studio_items i JOIN studio_collection_items ci ON ci.item_id=i.id
            JOIN studio_collections c ON c.id=ci.collection_id WHERE c.id=%s AND c.user_id=%s AND i.trashed_at IS NULL AND NOT i.archived AND (%s OR i.lifecycle IN ('approved','published')) ORDER BY i.id LIMIT 10''',(int(collection_id),user,not reviewed_only))
        if not rows:raise ValueError('Коллекция пуста или недоступна')
        body='\n\n'.join((r['title']+'\n'+r['description'][:200]).strip() for r in rows)
        return body.encode('utf-16-le')[:7800].decode('utf-16-le',errors='ignore')
