"""Current platform roles and entitlements. External roles can never become owner."""
import os
import re
from azella import modules
from azella.platform_access import AccessEngine

ROLES={'user':0,'moderator':1,'guild_admin':2}

def scope(platform,value):
    if value in (None,'dm'):return 'dm'
    pattern=r'-[1-9][0-9]{0,15}' if platform=='telegram' else r'[1-9][0-9]{0,19}'
    if not isinstance(value,str) or not re.fullmatch(pattern,value):raise ValueError('Invalid platform scope')
    return value

def role(repo,p,data,guild=None):
    user=data.get('user_id');selected=scope(p.platform,data.get('guild_id'))
    rows=repo.query('SELECT *,expires_at IS NULL OR expires_at>now() AS active FROM azella_core_members WHERE platform=%s AND user_id=%s AND scope IN (%s,%s)',(p.platform,user,selected,'*'))
    if rows:
        if any(not r['enabled'] or not r['active'] for r in rows):raise PermissionError('Membership suspended')
        assigned=max((r['role'] for r in rows),key=ROLES.get)
    else:assigned='user'
    ids=data.get('role_ids',[])
    if not isinstance(ids,list) or len(ids)>250 or any(not isinstance(x,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',x) for x in ids):raise ValueError('Invalid role IDs')
    if guild:
        mapped=[guild.get('role_mappings',{}).get(x,'user') for x in ids]
        assigned=max([assigned,*[r for r in mapped if r in ROLES]],key=ROLES.get)
    return assigned

def require_role(repo,p,data,minimum,guild=None):
    result=role(repo,p,data,guild)
    if ROLES[result]<ROLES[minimum]:raise PermissionError('Azella role required')
    return result

def engine():
    e=AccessEngine(modules.database());e.initialize();return e

def subscription(repo,p,data,command='search',required=False):
    """Same plan, grant, expiration and renewal engine; separate subscriber kinds."""
    e=AccessEngine(modules.database());selected=scope(p.platform,data.get('guild_id'))
    if p.platform=='discord':
        kind,subject=('discord_guild',selected) if selected!='dm' else ('discord_user',data['user_id'])
        result=e.external_entitlement(kind,subject,command,required=required)
        if result and result['kind']=='discord_guild' and result['terms'].get('member_limit') is not None:
            observed=repo.query("SELECT member_count,members_observed_at>now()-interval '5 minutes' AS fresh FROM azella_guilds WHERE id=%s",(selected,))
            if not observed or not observed[0]['fresh'] or observed[0]['member_count'] is None or observed[0]['member_count']>result['terms']['member_limit']:raise PermissionError('Verified guild member count exceeds the plan or is unavailable')
        if selected!='dm':
            individual=e.external_entitlement('discord_user',data['user_id'],command,required=False)
            if result:result['individual']=individual
            elif individual:result=individual
        return result
    # Telegram's existing middleware still checks its group/user entitlements.
    return None

def capability(repo,p,user,name):
    rows=repo.query('SELECT * FROM azella_core_capabilities WHERE platform=%s AND user_id=%s AND capability=%s AND enabled',(p.platform,user,name))
    if not rows:raise PermissionError('Explicit capability required')
    return rows[0]


def renew_subscriptions(database):
    from pathlib import Path
    from azella_core.catalog_storage import reading
    if not Path(database).is_file():return
    with reading(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_subscriptions'").fetchone():return
    AccessEngine(database).renew_due_free()
