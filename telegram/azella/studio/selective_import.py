"""Category filtering and repeatable, previewed import policies."""
from azella.studio.domain import validate_item


def categories(repo,values):
    if values is None:return None
    if not isinstance(values,list) or not 1<=len(values)<=100 or any(not isinstance(v,str) for v in values):raise ValueError('Выбери от одного до 100 типов записей')
    result=list(dict.fromkeys('article' if v in ('miscellaneous','misc') else v for v in values))
    known={r['name'] for r in repo.query('SELECT name FROM studio_types')}
    if set(result)-known:raise ValueError('Неизвестные типы записей')
    return result


def configure_report(repo,report,selected=None,mode='skip'):
    if mode not in ('skip','merge','update','create'):raise ValueError('Режим: skip, merge, update или create')
    selected=categories(repo,selected)
    existing={r['identity']:r for r in repo.query('SELECT id,identity,revision,archived,trashed_at FROM studio_items')}
    deleted={r['identity'] for r in repo.query('SELECT identity FROM studio_deleted_identities')}
    seen=set()
    for entry in report:
        if entry['status']=='error':continue
        item=entry['item'];identity=item['identity']
        if selected is not None and item['kind'] not in selected:entry['status']='excluded';continue
        if identity in deleted:entry['status']='deleted';continue
        target=existing.get(identity)
        if entry.get('existing_id'):
            target=next((r for r in existing.values() if r['id']==entry['existing_id']),target)
        if target and (target['archived'] or target['trashed_at'] is not None):entry['status']='deleted';continue
        if identity in seen:entry['status']='duplicate';continue
        seen.add(identity)
        if target:
            if mode in ('merge','update'):
                entry.update(status='update',existing_id=target['id'],revision=target['revision'],import_mode=mode)
            elif mode=='skip':entry['status']='duplicate'
            else:entry.update(status='ready',duplicate_mode='create')
        else:entry['status']='ready'
    return report
