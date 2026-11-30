import pytest
from azella.storage import Storage

@pytest.mark.asyncio
async def test_edit_duplicates_and_personal_random(tmp_path):
    s=Storage(str(tmp_path/'test.sqlite3'))
    await s.connect()
    try:
        payload={'title':'1917','year':'2019'}
        sid=await s.submit(123,'movie',payload,-100,11,2)
        assert sid
        assert not await s.is_duplicate('movie',payload,exclude_submission_id=sid)
        assert not await s.is_duplicate('movie',payload)
        assert await s.update_submission(sid,123,{'title':'1917','year':'2020'})
        assert not await s.update_submission(sid,999,payload)
        item=await s.add('movie',{'title':'Test','year':'2022'})
        assert (await s.random(1,'movie'))['id']==item
        assert await s.random(1,'movie') is None
        assert (await s.random(2,'movie'))['id']==item
        await s.status(1,item,'done')
        await s.forget_recommendations(1)
        assert await s.random(1,'movie') is None
    finally:
        await s.close()

@pytest.mark.asyncio
async def test_trash_and_audit(tmp_path):
    s=Storage(str(tmp_path/'test.sqlite3'))
    await s.connect()
    try:
        await s.trash_message(-100,10,7,'Original text')
        rows=await s.trash_list()
        assert len(rows)==1
        assert (await s.trash_get(rows[0]['id']))['content']=='Original text'
        await s.audit('test',7,{'ok':True})
        await s.db.execute("UPDATE trash SET expires_at=datetime('now','-1 day')")
        await s.db.commit()
        await s.purge_trash()
        assert await s.trash_list()==[]
    finally:
        await s.close()


async def test_in_memory_storage_compatibility():
    s = Storage(':memory:')
    await s.connect()
    try:
        sid = await s.submit(1, 'book', {'title': 'Memory book', 'author': 'Author'}, -100, 17, 12)
        assert sid and not await s.is_duplicate('book', {'title': 'Memory book', 'author': 'Author'})
        assert (await s.source_target(-100, 17))['submission_id'] == sid
        assert await s.update_submission(sid, 1, {'title': 'Corrected memory book'})
        assert await s.claim_submission(sid)
        assert not await s.claim_submission(sid)
    finally:
        await s.close()
