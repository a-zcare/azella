"""Read-only deployment diagnostics. Never prints credentials, messages or DSNs."""
import importlib.metadata
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from contextlib import closing


def memory_report():
    result={'total_mb':None,'available_mb':None,'effective_limit_mb':None}
    try:
        result['total_mb']=round(os.sysconf('SC_PAGE_SIZE')*os.sysconf('SC_PHYS_PAGES')/1024**2)
        result['effective_limit_mb']=result['total_mb']
        info=Path('/proc/meminfo').read_text()
        for line in info.splitlines():
            if line.startswith('MemAvailable:'):result['available_mb']=int(line.split()[1])//1024
        cap=Path('/sys/fs/cgroup/memory.max').read_text().strip()
        if cap.isdecimal() and int(cap)>0:
            limit=int(cap)//1024**2
            result['effective_limit_mb']=min(result['total_mb'],limit)
            used=int(Path('/sys/fs/cgroup/memory.current').read_text().strip())//1024**2
            free=max(0,limit-used)
            result['available_mb']=min(result['available_mb'],free) if result['available_mb'] is not None else free
    except (OSError,ValueError,AttributeError):pass
    return result


def report():
    data = Path(os.getenv('DATABASE_PATH', 'data/azella.sqlite3'))
    owner=os.getenv('OWNER_ID','').strip()
    result = {'sqlite_exists': data.is_file(), 'sqlite_integrity': 'not_checked', 'catalog_rows': None,
              'studio_database_configured': bool(os.getenv('STUDIO_DATABASE_URL')),
              'telegram_configured': bool(os.getenv('BOT_TOKEN')),
              'owner_configured': owner.isascii() and owner.isdecimal() and int(owner)>0,
              'tmdb_configured': bool(os.getenv('TMDB_API_KEY')),
              'ai_provider': os.getenv('AI_PROVIDER', 'none'),
              'publishing_enabled': os.getenv('STUDIO_PUBLISHING_ENABLED', 'false') == 'true',
              'backup_enabled': os.getenv('STUDIO_BACKUP_ENABLED', 'false') == 'true',
              'backup_keep': os.getenv('STUDIO_BACKUP_KEEP', '7')}
    try:
        result['commit'] = subprocess.run(['git','rev-parse','HEAD'],capture_output=True,text=True,timeout=5).stdout.strip() or 'unknown'
    except (OSError, subprocess.TimeoutExpired): result['commit']='unknown'
    result['disk_free_gb']=round(shutil.disk_usage(data.parent if data.parent.exists() else '.').free/1024**3,2)
    if data.is_file():
        try:
            with closing(sqlite3.connect(data.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
                result['sqlite_integrity']=db.execute('PRAGMA quick_check').fetchone()[0]
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'items' in tables:result['catalog_rows']=db.execute('SELECT count(*) FROM items').fetchone()[0]
                if 'settings' in tables:
                    for key in ('daily_media_limit','cleanup_enabled','cleanup_dry_run','ai_enabled'):
                        row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
                        result[key]=row[0] if row else 'default'
        except sqlite3.Error: result['sqlite_integrity']='read_error'
    for package in ('aiogram','aiohttp','psycopg','google-genai'):
        try:result[package]=importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:result[package]='not_installed'
    result['memory']=memory_report()
    result['tools']={name:shutil.which(name) is not None for name in ('git','pg_dump','pg_restore','docker','systemctl')}
    result['live_checks']='not_performed'
    issues=[];warnings=[]
    if not result['sqlite_exists']:issues.append('SQLite database is not connected')
    elif result['sqlite_integrity']!='ok':issues.append('SQLite integrity check did not pass')
    if not result['studio_database_configured']:issues.append('Studio database connection is not configured')
    for name in ('aiogram','aiohttp','psycopg'):
        if result[name]=='not_installed':issues.append('Required package is missing: '+name)
    if not result['telegram_configured']:issues.append('Telegram bot token is not configured locally')
    if not result['tools']['pg_dump'] or not result['tools']['pg_restore']:
        warnings.append('Backup/restore requires compatible PostgreSQL client tools')
    if not result['backup_enabled']:warnings.append('Automatic backups are disabled')
    if not result['tmdb_configured']:warnings.append('TMDB lookup is not configured')
    if not result['owner_configured']:warnings.append('Owner-only controls need the numeric OWNER_ID setting')
    origin=os.getenv('STUDIO_PUBLIC_ORIGIN','')
    if origin.startswith('https://') and os.getenv('STUDIO_COOKIE_SECURE','false').lower()!='true':
        issues.append('HTTPS public origin requires secure session cookies')
    if origin.startswith('http://'):
        warnings.append('Public HTTP access needs HTTPS or a private SSH tunnel')
    result['setup_issues']=issues;result['warnings']=warnings
    result['local_status']='setup_required' if issues else 'local_checks_passed'
    return result
