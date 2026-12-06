import json
import os
import sqlite3
import sys
import tarfile
import time
import tomllib
from pathlib import Path

import pytest

from azella_cli import registry
from azella_cli.__main__ import main
from azella_cli.backup import BackupError, create_backup, restore_backup, verify_backup
from azella_cli.state import State, default_config, dump_toml, validate, write_config

SOURCE = Path(__file__).resolve().parents[2]


def test_every_profile_resolves_without_cycles():
    for name, profile in registry.PROFILES.items():
        mods = registry.resolve(list(profile.modules))
        assert mods[0] == 'cli' and len(set(mods)) == len(mods), name
        for m in mods:
            assert set(registry.MODULES[m].depends) <= set(mods), (name, m)
        for target in registry.packages_for(mods):
            assert (SOURCE / target.split('[')[0] / 'pyproject.toml').exists(), target
    for role in registry.ROLES.values():
        registry.resolve(list(role))


def test_heavy_modules_are_opt_in_and_unknown_rejected():
    for name in ('minimal', 'automation', 'home-server', 'full'):
        mods = registry.resolve(list(registry.PROFILES[name].modules))
        assert not {'ollama', 'ocr', 'n8n'} & set(mods), name
    assert 'telegram' not in registry.resolve(['discord'])
    with pytest.raises(registry.ResolveError):
        registry.resolve(['telegrm'])
    assert registry.resolve(['ocr'])[-1] == 'ocr' and 'knowledge' in registry.resolve(['ocr'])


def test_packages_merge_extras():
    pk = registry.packages_for(registry.resolve(['telegram', 'studio']))
    tg = next(p for p in pk if p.startswith('telegram'))
    assert tg == 'telegram[documents,gemini,studio]'


def test_config_round_trip_and_validation(tmp_path):
    cfg = default_config('home-server', registry.resolve(list(registry.PROFILES['home-server'].modules)), 'Europe/Riga')
    text = dump_toml(cfg)
    assert tomllib.loads(text) == cfg
    path = write_config(tmp_path, cfg)
    assert write_config(tmp_path, {'x': 1}) == path and tomllib.loads(path.read_text()) == cfg  # never overwritten silently
    state = State(profile='home-server', modules=cfg['modules']['enabled'], mode='native', source=str(SOURCE))
    (tmp_path / '.env').write_text('BOT_TOKEN=\n')
    os.chmod(tmp_path / '.env', 0o644)
    problems = validate(tmp_path, state)
    errors = [m for lvl, m in problems if lvl == 'error']
    assert any('BOT_TOKEN' in m for m in errors) and any('OWNER_ID' in m for m in errors)
    assert any('permissions' in m.lower() or '600' in m for lvl, m in problems if lvl != 'ok')
    (tmp_path / '.env').write_text('BOT_TOKEN=123456789:AAtest-not-a-real-token-xxxxxxxxxxxxx\nOWNER_ID=5\nGEMINI_API_KEY=x\n')
    os.chmod(tmp_path / '.env', 0o600)
    assert [m for lvl, m in validate(tmp_path, state) if lvl == 'error'] == []


def _make_home(tmp_path) -> Path:
    home = tmp_path / 'home'
    (home / 'data').mkdir(parents=True)
    (home / 'config').mkdir()
    db = sqlite3.connect(home / 'data' / 'automation.db')
    db.execute('CREATE TABLE t(x)')
    db.execute("INSERT INTO t VALUES ('precious')")
    db.commit()
    db.close()
    (home / 'config' / 'azella.toml').write_text('[instance]\nname = "x"\n')
    (home / '.env').write_text('BOT_TOKEN=secret-token\n')
    (home / 'config' / 'master.key').write_text('k' * 44)
    return home


def test_backup_restore_and_integrity(tmp_path):
    home = _make_home(tmp_path)
    plain = create_backup(home, tmp_path / 'b')
    with tarfile.open(plain) as tar:
        names = tar.getnames()
    assert not any(n.endswith('.env') or n.endswith('master.key') for n in names)  # secrets only in encrypted backups
    manifest = verify_backup(plain)
    assert 'home/data/automation.db' in manifest['files']
    db = sqlite3.connect(home / 'data' / 'automation.db')
    db.execute("DELETE FROM t")
    db.commit()
    db.close()
    result = restore_backup(plain, home, safety_dir=tmp_path / 'safety')
    assert result['restored_files'] == 2 and list((tmp_path / 'safety').iterdir())
    assert sqlite3.connect(home / 'data' / 'automation.db').execute('SELECT x FROM t').fetchall() == [('precious',)]
    assert (home / '.env').read_text() == 'BOT_TOKEN=secret-token\n'  # untouched by a plain restore
    corrupted = tmp_path / 'corrupt.tar.gz'
    data = bytearray(plain.read_bytes())
    data[len(data) // 2] ^= 0xFF
    corrupted.write_bytes(bytes(data))
    with pytest.raises(BackupError):
        verify_backup(corrupted)


def test_encrypted_backup_includes_secrets(tmp_path):
    pytest.importorskip('cryptography')
    home = _make_home(tmp_path)
    enc = create_backup(home, tmp_path / 'b', passphrase='correct horse battery')
    assert b'secret-token' not in enc.read_bytes()
    with pytest.raises(BackupError):
        verify_backup(enc, 'wrong passphrase')
    manifest = verify_backup(enc, 'correct horse battery')
    assert 'home/.env' in manifest['files'] and 'home/config/master.key' in manifest['files']
    (home / '.env').write_text('changed')
    restore_backup(enc, home, passphrase='correct horse battery', safety_dir=tmp_path / 's')
    assert (home / '.env').read_text() == 'BOT_TOKEN=secret-token\n'


def test_backup_retention(tmp_path):
    home = _make_home(tmp_path)
    out = tmp_path / 'b'
    for _ in range(3):
        create_backup(home, out, keep=2)
        time.sleep(1.05)
    assert len([p for p in out.iterdir() if not p.name.endswith('.sha256')]) == 2


def test_setup_dry_run_and_check_only(tmp_path, capsys):
    home = tmp_path / 'az'
    rc = main(['--home', str(home), 'setup', '--profile', 'telegram', '--yes', '--dry-run', '--offline', '--source', str(SOURCE), '--force'])
    out = capsys.readouterr().out
    assert rc == 0 and 'modules: cli, core, telegram' in out and 'pip install' in out
    assert not (home / 'state.json').exists()
    rc = main(['--home', str(home), 'setup', '--profile', 'automation', '--yes', '--check-only', '--offline', '--source', str(SOURCE), '--force'])
    out = capsys.readouterr().out
    assert rc == 0 and 'Python' in out and 'Memory' in out and 'disk' in out.lower()
    with pytest.raises(SystemExit):
        main(['--home', str(home), 'setup', '--profile', 'nope', '--yes'])


def test_modules_list_and_config_validate(tmp_path, capsys):
    home = tmp_path / 'az'
    home.mkdir()
    State(profile='discord', modules=registry.resolve(['discord']), mode='native', source=str(SOURCE)).save(home)
    write_config(home, default_config('discord', registry.resolve(['discord'])))
    (home / '.env').write_text('DISCORD_BOT_TOKEN=x\n')
    os.chmod(home / '.env', 0o600)
    assert main(['--home', str(home), 'modules', 'list']) == 0
    out = capsys.readouterr().out
    assert 'discord' in out and 'ollama' in out
    assert main(['--home', str(home), 'config', 'validate']) == 0
    assert main(['--home', str(home), 'modules', 'enable', 'voice', '--dry-run']) == 0
    assert 'automation' in capsys.readouterr().out


def test_process_manager_start_stop(tmp_path):
    """Native mode without systemd: PID files, log files, graceful stop."""
    from azella_cli.services import Manager
    home = tmp_path / 'az'
    bin_dir = home / 'venv' / 'bin'
    bin_dir.mkdir(parents=True)
    (bin_dir / 'python').symlink_to(sys.executable)
    (home / 'logs').mkdir()
    (home / 'run').mkdir()
    (home / '.env').write_text('')
    state = State(profile='discord', modules=['cli', 'core', 'discord'], mode='native', source=str(SOURCE), service_manager='process')
    mgr = Manager(home, state)
    script = bin_dir / 'azella-discord'
    script.write_text(f'#!{sys.executable}\nimport time, signal, sys\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\nprint("up", flush=True)\ntime.sleep(60)\n')
    script.chmod(0o755)
    assert mgr.start() == 0
    deadline = time.time() + 5
    while time.time() < deadline and 'up' not in (home / 'logs' / 'discord.log').read_text():
        time.sleep(0.1)
    assert mgr.status()[0]['state'].startswith('running')
    assert mgr.start() == 0  # idempotent, no second process
    assert mgr.stop() == 0
    assert mgr.status()[0]['state'] == 'stopped'


@pytest.mark.skipif(not os.getenv('AZELLA_TEST_REAL_INSTALL'), reason='set AZELLA_TEST_REAL_INSTALL=1 to create a real venv')
@pytest.mark.parametrize('profile', ['minimal', 'discord', 'automation'])
def test_real_native_install(tmp_path, profile):
    home = tmp_path / profile
    rc = main(['--home', str(home), 'setup', '--profile', profile, '--yes', '--offline', '--no-systemd', '--source', str(SOURCE), '--force'])
    assert rc == 0
    state = json.loads((home / 'state.json').read_text())
    assert state['profile'] == profile
    py = home / 'venv' / 'bin' / 'python'
    import subprocess
    mods = {'minimal': 'azella_core', 'discord': 'azella_discord', 'automation': 'azella_automation'}[profile]
    assert subprocess.run([str(py), '-c', f'import {mods}, azella_cli'], check=False).returncode == 0
    if profile == 'automation':
        assert (home / 'config' / 'owner-token.txt').stat().st_mode & 0o777 == 0o600
    if profile == 'minimal':
        assert subprocess.run([str(py), '-c', 'import azella_automation'], check=False).returncode != 0


def _git(repo, *args):
    import subprocess
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def test_update_rollback_and_safety(tmp_path, monkeypatch, capsys):
    """Scenario 9: update an existing installation, roll back when install fails, explicit rollback."""
    import azella_cli.setup as setup_mod
    repo = tmp_path / 'src'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    (repo / 'VERSION').write_text('1\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'v1')
    v1 = _git(repo, 'rev-parse', 'HEAD')
    (repo / 'VERSION').write_text('2\n')
    _git(repo, 'commit', '-qam', 'v2')
    v2 = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'switch', '-q', '--detach', v1)
    home = tmp_path / 'az'
    home.mkdir()
    (home / 'data').mkdir()
    (home / 'data' / 'keep.txt').write_text('user data')
    State(profile='minimal', modules=['cli', 'core'], mode='native', source=str(repo), service_manager='process', commit=v1).save(home)
    calls = []
    monkeypatch.setattr(setup_mod, 'install_packages', lambda h, s, m, dry: calls.append(_git(repo, 'rev-parse', 'HEAD')) or 0)
    monkeypatch.setattr('subprocess.run', _no_fetch(__import__('subprocess').run))

    assert main(['--home', str(home), 'update', '--ref', v2, '--check']) == 0
    assert 'v2' in capsys.readouterr().out and State.load(home).commit == v1
    assert main(['--home', str(home), 'update', '--ref', v2]) == 0
    st = State.load(home)
    assert st.commit == v2 and st.previous_commit == v1 and calls == [v2]
    assert list((home / 'backups').glob('azella-backup-*.tar.gz')) and (home / 'data' / 'keep.txt').read_text() == 'user data'

    assert main(['--home', str(home), 'update', '--rollback']) == 0
    assert State.load(home).commit == v1 and _git(repo, 'rev-parse', 'HEAD') == v1

    monkeypatch.setattr(setup_mod, 'install_packages', lambda h, s, m, dry: 0 if _git(repo, 'rev-parse', 'HEAD') == v1 else 1)
    assert main(['--home', str(home), 'update', '--ref', v2]) == 1   # broken release → code rolled back
    assert State.load(home).commit == v1 and _git(repo, 'rev-parse', 'HEAD') == v1

    (repo / 'VERSION').write_text('local edit\n')
    with pytest.raises(SystemExit, match='local changes'):
        main(['--home', str(home), 'update', '--ref', v2])


def _no_fetch(real_run):
    """The test repository has no remote: make "git fetch" a no-op."""
    def run(cmd, *a, **kw):
        if isinstance(cmd, list) and 'fetch' in cmd:
            import subprocess
            return subprocess.CompletedProcess(cmd, 0, '', '')
        return real_run(cmd, *a, **kw)
    return run
