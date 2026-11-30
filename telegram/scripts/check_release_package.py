"""Verify distributable runtime data without importing or running workers."""
from pathlib import Path
import sys
import json
import zipfile


def check(filename):
    expected={str(p) for base in ('azella/studio/static','azella/studio/migrations') for p in Path(base).glob('*') if p.is_file()}
    with zipfile.ZipFile(filename) as wheel:
        names=set(wheel.namelist())
        missing=(expected | {'azella/seed_catalog.json'}) - names
        unsafe=[n for n in names if n.endswith(('.sqlite','.db','.pem','.key')) or n.endswith('/.env')]
        avatar_names={Path(p).name for p in json.loads(Path('assets/avatars/manifest.json').read_text())['assets'].values()}|{'manifest.json'}
        absent_avatars=[name for name in avatar_names if not any(n.endswith('/share/azella/assets/avatars/'+name) for n in names)]
        if absent_avatars:raise ValueError('Package missing seasonal avatar assets: '+repr(sorted(absent_avatars)))
        if missing or unsafe:raise ValueError('Package missing runtime data or includes private files: '+repr(sorted(missing)+unsafe))
        if wheel.testzip():raise ValueError('Corrupt wheel')
    print('Package runtime data verified:',len(expected),'files')


if __name__=='__main__':
    if len(sys.argv)!=2:raise SystemExit('Usage: check_release_package.py dist/package.whl')
    check(sys.argv[1])
