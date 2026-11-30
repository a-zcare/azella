"""Offline configuration checks must not disclose credentials or call Discord."""
import pytest
from azella_discord.check import load_environment, main


def environment():
    return {'DISCORD_BOT_TOKEN': 'private-token-value',
            'AZELLA_CORE_URL': 'http://127.0.0.1:8080',
            'AZELLA_CORE_KEY_ID': 'discord-v1',
            'AZELLA_CORE_SECRET': 'secret-value'*4}


def test_defaults_and_repr_do_not_disclose_credentials():
    env=environment();result=load_environment(env)
    assert not any(result.flags.values())
    assert env['DISCORD_BOT_TOKEN'] not in repr(result)
    assert env['AZELLA_CORE_SECRET'] not in repr(result)


@pytest.mark.parametrize('name', ['DISCORD_BOT_TOKEN', 'AZELLA_CORE_URL',
                                  'AZELLA_CORE_KEY_ID', 'AZELLA_CORE_SECRET'])
def test_missing_or_whitespace_settings_fail_without_value(name):
    env=environment();env[name]=' secret-with-space '
    with pytest.raises(ValueError) as error:load_environment(env)
    assert name in str(error.value) and 'secret-with-space' not in str(error.value)


@pytest.mark.parametrize('name', ['DISCORD_SYNC_COMMANDS', 'DISCORD_DELIVERY_ENABLED',
                                  'DISCORD_CONVERSATIONS_ENABLED', 'DISCORD_VERIFY_MEMBERS'])
def test_typo_in_feature_flag_fails_instead_of_silent_disable(name):
    env=environment();env[name]='TRUE'
    with pytest.raises(ValueError, match=name):load_environment(env)


def test_cli_prints_only_configuration_status(monkeypatch,capsys):
    env=environment()
    for name,value in env.items():monkeypatch.setenv(name,value)
    assert main()==0
    output=capsys.readouterr()
    assert 'not contacted or verified' in output.out
    assert env['DISCORD_BOT_TOKEN'] not in output.out
    assert env['AZELLA_CORE_SECRET'] not in output.out
    monkeypatch.delenv('DISCORD_BOT_TOKEN')
    assert main()==1
    assert 'DISCORD_BOT_TOKEN' in capsys.readouterr().err


@pytest.mark.parametrize('key_id', ['invalid key', 'x'*65, 'bad\nheader'])
def test_key_id_matches_core_credential_contract(key_id):
    env=environment();env['AZELLA_CORE_KEY_ID']=key_id
    with pytest.raises(ValueError):load_environment(env)


def test_invalid_port_is_rejected_offline():
    env=environment();env['AZELLA_CORE_URL']='http://127.0.0.1:invalid'
    with pytest.raises(ValueError, match='port'):load_environment(env)
