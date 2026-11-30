"""Native, user-bound components. Every selection rechecks Core permissions."""
import discord
from .core import CoreError

class ResultPicker(discord.ui.View):
    def __init__(self,bot,context,records,*,personal=False):
        super().__init__(timeout=120);self.bot=bot;self.context=context;self.personal=personal
        selector=discord.ui.Select(placeholder='Выберите запись',min_values=1,max_values=1,options=[discord.SelectOption(label=r['title'][:100],value=str(r['id']),description=r['category'][:100]) for r in records[:25]])
        selector.callback=self.selected;self.add_item(selector)
    async def interaction_check(self,i):
        if str(i.user.id)!=self.context['user_id'] or (str(i.guild_id) if i.guild_id else None)!=self.context.get('guild_id'):
            await i.response.send_message('Это меню другого пользователя.',ephemeral=True);return False
        return True
    async def selected(self,i):
        ident=int(self.children[0].values[0])
        await self.bot.execute(i,'record',id=ident,personal=self.personal)

class ChannelModal(discord.ui.Modal,title='Каналы Azella'):
    mapping=discord.ui.TextInput(label='Каналы по категориям (JSON)',style=discord.TextStyle.paragraph,max_length=2000)
    def __init__(self,bot,config):super().__init__();self.bot=bot;self.config=config;self.mapping.default=__import__('json').dumps(config['channels'])
    async def on_submit(self,i):
        import json
        await i.response.defer(ephemeral=True)
        try:
            channels=json.loads(self.mapping.value)
            if not isinstance(channels,dict):raise ValueError()
            if len(channels)>30 or i.guild is None:raise ValueError()
            for category,cid in channels.items():
                if not isinstance(category,str) or not 1<=len(category)<=64:raise ValueError()
                if not isinstance(cid,str) or not cid.isascii() or not cid.isdecimal() or not 1<=len(cid)<=20 or cid.startswith('0'):raise ValueError()
                channel=i.guild.get_channel_or_thread(int(cid))
                if not isinstance(channel,(discord.TextChannel,discord.Thread)) or channel.guild.id!=i.guild_id:raise ValueError()
            await self.bot.core.request('/core/v1/guilds/update',{**self.bot.context(i),'revision':self.config['revision'],'channels':channels})
            await i.followup.send('Каналы сохранены.',ephemeral=True)
        except (ValueError,CoreError):await i.followup.send('Не удалось сохранить: проверьте каналы, текущую роль и редакцию настроек.',ephemeral=True)

class SettingsView(discord.ui.View):
    def __init__(self,bot,context,config):super().__init__(timeout=120);self.bot=bot;self.context=context;self.config=config
    async def interaction_check(self,i):
        if str(i.user.id)!=self.context['user_id'] or str(i.guild_id)!=self.context.get('guild_id'):
            await i.response.send_message('Это настройки другого пользователя.',ephemeral=True);return False
        return True
    @discord.ui.button(label='Настроить каналы',style=discord.ButtonStyle.secondary)
    async def channels(self,i,button):await i.response.send_modal(ChannelModal(self.bot,self.config))

class CardActions(discord.ui.View):
    def __init__(self,bot,context,record):super().__init__(timeout=120);self.bot=bot;self.context=context;self.record=record
    async def interaction_check(self,i):
        if str(i.user.id)!=self.context['user_id'] or (str(i.guild_id) if i.guild_id else None)!=self.context.get('guild_id'):
            await i.response.send_message('Эта карточка другого пользователя.',ephemeral=True);return False
        return True
    @discord.ui.button(label='Ещё рекомендация',style=discord.ButtonStyle.secondary)
    async def another(self,i,button):await self.bot.execute(i,'random',category=self.record['category'])
    @discord.ui.button(label='В избранное',style=discord.ButtonStyle.secondary)
    async def favorite(self,i,button):
        if i.guild_id:
            await i.response.send_message('Личные отметки доступны в DM: /favorite record_id:'+str(self.record['id']),ephemeral=True);return
        await self.bot.mark_favorite(i,self.record['id'])
