import asyncio
import json
from pathlib import Path
import sqlite3

import pytest

from azella.diagnostics_rc import diagnose, inspect_database
from azella.demo import run_demo


def test_diagnostics_redacts_configuration_and_no_missing_db_creation(tmp_path):
    missing = tmp_path / 'private-name.sqlite'
    env = {'BOT_TOKEN': '123456:synthetic_DO_NOT_LEAK_123456789', 'OWNER_ID': '123456789',
           'TARGET_CHAT_ID': '-100987654321', 'GEMINI_API_KEY': 'SECRET_API_KEY',
           'AI_PROVIDER': 'gemini', 'GEMINI_MODEL': 'private-model-name', 'DATABASE_PATH': str(missing)}
    result = diagnose(env, root=tmp_path)
    serialized = json.dumps(result)
    for value in env.values():
        if value != 'gemini':
            assert value not in serialized
    assert result['live_telegram'] == result['live_ai'] == 'NOT_TESTED'
    assert result['checks']['explicit_owner'] == 'CONFIGURED_NOT_VERIFIED'
    assert result['checks']['sqlite'] == 'MISSING'
    assert not missing.exists()
    assert list(tmp_path.iterdir()) == []


def test_diagnostics_owner_never_inferred_from_admins(tmp_path):
    result = diagnose({'ADMIN_IDS': '12345', 'AI_PROVIDER': 'none'}, root=tmp_path)
    assert result['checks']['explicit_owner'] == 'MISSING_OR_INVALID'
    assert result['checks']['ai_provider'] == 'DISABLED_LOCAL_FALLBACK'


def test_sqlite_inspection_read_only_and_wal_refusal(tmp_path):
    path = tmp_path / 'test.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE private_data(secret TEXT)')
        db.execute("INSERT INTO private_data VALUES ('never-expose-private-data')")
    before = path.read_bytes()
    listing = sorted(tmp_path.iterdir())
    assert inspect_database(path) == 'PASS_OFFLINE_SNAPSHOT'
    assert path.read_bytes() == before and sorted(tmp_path.iterdir()) == listing
    Path(str(path)+'-wal').write_bytes(b'synthetic')
    assert inspect_database(path) == 'BLOCKED_WAL_REQUIRES_CONSISTENT_BACKUP'


def test_diagnostics_invalid_db_and_endpoint_sanitized(tmp_path):
    bad = tmp_path / 'bad.sqlite'
    bad.write_bytes(b'not a database secret')
    result = diagnose({'AI_PROVIDER': 'ollama', 'OLLAMA_MODEL': 'model',
        'OLLAMA_BASE_URL': 'http://user:SECRET@remote.invalid'}, database=bad, root=tmp_path)
    assert result['checks']['sqlite'] == 'FAIL'
    assert result['checks']['ai_provider'] == 'INCOMPLETE_OR_INVALID'
    assert 'SECRET' not in json.dumps(result)


@pytest.mark.parametrize('language', ['ru', 'lv', 'en'])
def test_demo_is_synthetic_isolated_and_never_uses_config(monkeypatch, tmp_path, language):
    production = tmp_path / 'production.sqlite'
    production.write_bytes(b'PRIVATE_DATA_DO_NOT_TOUCH')
    monkeypatch.setenv('DATABASE_PATH', str(production))
    monkeypatch.setenv('BOT_TOKEN', 'SECRET_BOT_TOKEN')
    monkeypatch.setenv('GEMINI_API_KEY', 'SECRET_GEMINI_KEY')
    monkeypatch.chdir(tmp_path)
    result = asyncio.run(run_demo(language))
    assert production.read_bytes() == b'PRIVATE_DATA_DO_NOT_TOUCH'
    assert list(tmp_path.iterdir()) == [production]
    assert len(result['cards']) == 4 and result['search_count'] == 1
    assert len([button for row in result['menu'] for button in row]) == 11
    assert '🗂 Заметки и задачи' in [button for row in result['menu'] for button in row]
    serialized = json.dumps(result)
    for secret in ('PRIVATE_DATA_DO_NOT_TOUCH', 'SECRET_BOT_TOKEN', 'SECRET_GEMINI_KEY', str(production)):
        assert secret not in serialized
    assert result['real_telegram_actions'] == 'FORBIDDEN'
    assert result['document'].startswith('Synthetic document')


def test_demo_rejects_arbitrary_language():
    with pytest.raises(ValueError):
        asyncio.run(run_demo('invalid'))
