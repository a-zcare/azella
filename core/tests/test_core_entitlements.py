"""Cross-store subscription limits with synthetic local identities only."""
import sqlite3
import pytest
from azella_core.api import ai,policies
from azella.platform_access import AccessEngine
from test_multiplatform_core import principal,enable_ai


def billing(tmp_path,monkeypatch):
    path=tmp_path/'billing.sqlite';sqlite3.connect(path).close()
    monkeypatch.setattr('azella.modules.database',lambda:path)
    e=AccessEngine(path,123);e.initialize();return e


@pytest.mark.parametrize('period',['daily','monthly'])
def test_guild_ai_allowance_is_shared_across_users(repo,principal,tmp_path,monkeypatch,period):
    enable_ai(repo);e=billing(tmp_path,monkeypatch)
    plan=e.create_plan(123,'Guild aggregate',{'quotas':{'ai_'+period:1}})
    e.grant(123,'discord_guild','123',plan_id=plan)
    ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'first'})
    ai.finish(repo,principal,'first','success',12)
    with repo.connection() as db:db.execute("INSERT INTO azella_ai_grants(platform,user_id,scope,enabled,daily_requests,daily_tokens) VALUES('discord','43','123',true,3,20000)")
    with pytest.raises(BlockingIOError,match='Subscription quota'):
        ai.reserve(repo,principal,{'user_id':'43','guild_id':'123','request_id':'second'})
    assert repo.query('SELECT count(*) AS n FROM azella_ai_requests')[0]['n']==1


def test_member_quota_cannot_be_bypassed_by_guild_pool(repo,principal,tmp_path,monkeypatch):
    enable_ai(repo);e=billing(tmp_path,monkeypatch)
    plan=e.create_plan(123,'Member capped',{'quotas':{'ai_daily':50},'member_quotas':{'tokens_daily':10000}})
    e.grant(123,'discord_guild','123',plan_id=plan)
    ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'first'})
    ai.finish(repo,principal,'first','success',2000)
    with pytest.raises(BlockingIOError,match='Member subscription quota'):
        ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'second'})


def test_member_cap_requires_fresh_count_and_revocation_blocks_prepared_use(repo,principal,tmp_path,monkeypatch):
    enable_ai(repo);e=billing(tmp_path,monkeypatch)
    plan=e.create_plan(123,'Verified count',{'member_limit':10})
    ident=e.grant(123,'discord_guild','123',plan_id=plan)
    data={'user_id':'42','guild_id':'123','request_id':'prepared'}
    with pytest.raises(PermissionError,match='member count'):ai.prepare(repo,principal,data)
    with repo.connection() as db:db.execute("UPDATE azella_guilds SET member_count=5,members_observed_at=now()")
    prepared=ai.prepare(repo,principal,data)
    e.subscription_action(123,ident,'suspend')
    with pytest.raises(PermissionError,match='inactive'):ai.start(repo,principal,{**data,**prepared})
