"""Log exception type and SQLite identifiers without SQL, paths or user text."""
import sqlite3


def safe_error(exc):
    name=type(exc).__name__
    if isinstance(exc,sqlite3.Error):
        code=getattr(exc,'sqlite_errorcode',None)
        identifier=getattr(exc,'sqlite_errorname',None)
        if isinstance(code,int):name+=' code='+str(code)
        if isinstance(identifier,str) and identifier.startswith('SQLITE_') and identifier.replace('_','').isalnum():
            name+=' name='+identifier
    return name
