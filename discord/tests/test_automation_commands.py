import discord
from discord import app_commands

from azella_core.automation_client import AutomationClient, AutomationSettings
from azella_discord import automation


def test_registers_free_names_and_keeps_existing_ones():
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)

    @tree.command(name='memory', description='existing')
    async def memory(i: discord.Interaction):
        pass

    @tree.command(name='status', description='existing status')
    async def status(i: discord.Interaction):
        pass

    ac = AutomationClient(AutomationSettings('http://127.0.0.1:1', 'azt_x'))
    added = automation.register(tree, ac, {c.name for c in tree.get_commands()})
    assert 'status' not in added and 'assistant' in added and 'memories' in added
    assert tree.get_command('status').description == 'existing status'
    assistant = tree.get_command('assistant')
    assert [p.name for p in assistant.parameters] == ['request']
    memories = tree.get_command('memories')
    action = next(p for p in memories.parameters if p.name == 'action')
    assert [c.value for c in action.choices] == ['list', 'add', 'search', 'forget', 'off', 'on']
    reminders = tree.get_command('reminders')
    assert {p.name for p in reminders.parameters} == {'when', 'text', 'cancel_id'}


def test_install_requires_configuration(monkeypatch):
    monkeypatch.delenv('AZELLA_AUTOMATION_URL', raising=False)
    assert automation.install(object()) is None
