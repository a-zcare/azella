"""Offline owner bootstrap/recovery. Run on trusted host as the service account.

No password or code is accepted on command line or printed, except newly
created one-time recovery codes at explicit bootstrap, for offline safekeeping.
"""
import argparse
import getpass
import os
from pathlib import Path
from dotenv import load_dotenv
from azella.platform_access import AccessEngine


def main():
    load_dotenv(Path.cwd() / '.env')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('bootstrap','recover-studio'))
    parser.add_argument('--username',help='Existing Studio admin account to bind/recover')
    args=parser.parse_args()
    path=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
    if path.is_symlink() or any(p.is_symlink() for p in path.absolute().parents):parser.error('Database symlink rejected')
    path=path.resolve(strict=True)
    owner=int(os.getenv('OWNER_ID','0'))
    if owner<=0:parser.error('Set numeric OWNER_ID locally')
    engine=AccessEngine(path,owner);engine.initialize()
    if args.operation=='bootstrap':
        if engine.setting('emergency_password'):
            parser.error('Already initialized; use existing Owner account or recover-studio')
        password=getpass.getpass('Shared User Password (12–256 characters): ')
        if password!=getpass.getpass('Repeat User Password: '):parser.error('Passwords differ')
        emergency=getpass.getpass('Separate Owner Emergency Password: ')
        if emergency==password:parser.error('Emergency password must be separate')
        if emergency!=getpass.getpass('Repeat Emergency Password: '):parser.error('Passwords differ')
        engine.passwords(owner,password,emergency)
        engine.allow(owner,'user',owner,role='Owner')
        print('One-time recovery codes. Store offline; they will not be shown again:')
        for code in engine.recovery_codes(owner):print(code)
    else:
        if not engine.recover(owner,getpass.getpass('One-time recovery code: ')):parser.error('Invalid or already-used recovery code')
    if args.username:
        from azella.studio.repository import Repository
        from azella.studio.auth import password_hash
        repo=Repository(os.getenv('STUDIO_DATABASE_URL'))
        password=getpass.getpass('New Studio Password: ')
        if password!=getpass.getpass('Repeat Studio Password: '):parser.error('Passwords differ')
        with repo.connection() as db:
            user=db.execute("SELECT id FROM studio_users WHERE username=%s AND role='admin' FOR UPDATE",(args.username,)).fetchone()
            if not user:parser.error('Existing Studio administrator required; create-user first')
            db.execute('UPDATE studio_users SET telegram_id=%s,password=%s,enabled=true WHERE id=%s',(owner,password_hash(password),user['id']))
            db.execute('DELETE FROM studio_sessions WHERE user_id=%s',(user['id'],))
            repo.audit(db,user['id'],'local_owner_recovery')
        print('Studio owner binding recovered. Existing sessions revoked.')


if __name__=='__main__':main()
