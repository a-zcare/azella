"""Check the exact tracked/new source manifest without printing secret values."""
import pathlib
import re
import subprocess
import sys

ROOT=pathlib.Path(__file__).resolve().parents[1]
files=subprocess.check_output(['git','ls-files','-co','--exclude-standard','-z'],cwd=ROOT).decode().split('\0')
errors=[]
for name in set(filter(None,files)):
    p=pathlib.Path(name)
    if name=='.env' or p.suffix.lower() in ('.db','.sqlite','.sqlite3','.key','.pem','.p12','.pfx','.session') or any(part in ('backups','exports','data') for part in p.parts):
        errors.append(name+': protected runtime file')
        continue
    if p.suffix.lower() in ('.jpg','.jpeg','.png','.webp','.gif'):continue
    try:body=(ROOT/p).read_text(encoding='utf-8')
    except (UnicodeDecodeError,IsADirectoryError):continue
    checks=[r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
            r'\bgh[pousr]_[A-Za-z0-9]{30,}\b',r'\bAIza[A-Za-z0-9_-]{30,}\b',
            r'\b\d{7,12}:[A-Za-z0-9_-]{30,60}\b']
    if any(re.search(pattern,body) for pattern in checks):errors.append(name+': potential credential; inspect locally')
for error in sorted(errors):print(error)
print('Repository source safety: '+('FAIL' if errors else 'PASS'))
sys.exit(bool(errors))
