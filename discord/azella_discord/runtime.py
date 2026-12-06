"""Independent Gateway runtime. Commands ACK first; Core owns every grant."""
import sys
import asyncio
import io
import logging
import os
from pathlib import Path
import signal
import discord
from discord import app_commands
from .core import CoreClient,CoreError
from .cards import render,CardLimitError,units
from .standalone import StandaloneClient, StandaloneSettings

LOG=logging.getLogger('azella.discord')

class Azella(discord.Client):
    def __init__(self,core,*,sync=False,standalone_owner=None):
        self.standalone_owner = standalone_owner
        intents=discord.Intents.none();intents.guilds=True
        if standalone_owner is None and os.getenv('DISCORD_VERIFY_MEMBERS','false')=='true':intents.members=True
        if standalone_owner is None and os.getenv('DISCORD_CONVERSATIONS_ENABLED','false')=='true':intents.messages=True;intents.message_content=True
        super().__init__(intents=intents,allowed_mentions=discord.AllowedMentions.none(),max_messages=None,member_cache_flags=discord.MemberCacheFlags.none())
        self.core=core;self.sync_commands=sync;self.tree=app_commands.CommandTree(self);self.heartbeat_task=None;self.delivery_task=None;self.active=0;self._azella_closing=False;self.stop_event=asyncio.Event();self.guild_config_cache={}
        self.add_commands()
        from .automation import install as install_automation
        self.automation=install_automation(self)  # optional; only adds names not used above
        self.automation_task=None
        self.pending_guilds={}
    async def setup_hook(self):
        # Registration is explicit: a restart must not continuously recreate commands.
        if self.sync_commands:await self.tree.sync()
        if self.automation is not None:
            from .automation import relay_worker
            self.automation_task=asyncio.create_task(relay_worker(self,self.automation),name='automation-relay')
        if self.standalone_owner is not None:
            return
        self.heartbeat_task=asyncio.create_task(self.heartbeat(),name='core-heartbeat')
        if os.getenv('DISCORD_DELIVERY_ENABLED','false')=='true':
            from .delivery import worker
            self.delivery_task=asyncio.create_task(worker(self),name='discord-delivery')
    async def on_ready(self):
        LOG.info('gateway_ready guild_count=%s',len(self.guilds))
        if self.standalone_owner is not None:
            return
        for guild in self.guilds:
            await self.register_or_defer(guild)
    async def register_or_defer(self,guild):
        try:
            await self.register(guild)
            self.pending_guilds.pop(guild.id,None)
        except CoreError:
            self.pending_guilds[guild.id]=None
            LOG.warning('guild_registration_unavailable')
    async def retry_registration(self):
        # One guild per heartbeat bounds recovery traffic after a Core outage.
        if not self.is_ready() or not self.pending_guilds:return
        ident=next(iter(self.pending_guilds));guild=self.get_guild(ident)
        if guild is None:self.pending_guilds.pop(ident,None)
        else:
            self.pending_guilds.pop(ident,None)
            await self.register_or_defer(guild)
    async def register(self,guild):
        await self.core.request('/core/v1/guilds/discover',{'guild_id':str(guild.id),'name':guild.name})
        channels=[{'id':str(c.id),'name':c.name[:100]} for c in getattr(guild,'text_channels',[])][:500]
        for i in range(0,len(channels),25):await self.core.request('/core/v1/guilds/observe',{'guild_id':str(guild.id),'channels':channels[i:i+25]})
    async def on_message(self,message):
        if self.standalone_owner is not None or message.author.bot or os.getenv('DISCORD_CONVERSATIONS_ENABLED','false')!='true' or self.active>=4:return
        import time
        self.active+=1
        try:
            participation='dm';guild_id=str(message.guild.id) if message.guild else None
            if message.guild:
                cached=self.guild_config_cache.get(guild_id)
                if not cached or time.monotonic()-cached[0]>30:
                    config=await self.core.request('/core/v1/guilds/config',{'guild_id':guild_id})
                    if len(self.guild_config_cache)>=256:self.guild_config_cache.pop(next(iter(self.guild_config_cache)))
                    self.guild_config_cache[guild_id]=(time.monotonic(),config)
                else:config=cached[1]
                if self.user in message.mentions and config.get('ai_mentions'):participation='mention'
                elif str(message.channel.id) in config.get('ai_channels',[]):participation='channel'
                else:return
            question=message.content
            if self.user:
                question=question.replace('<@'+str(self.user.id)+'>','').replace('<@!'+str(self.user.id)+'>','').strip()
            if not 1<=len(question)<=2000:return
            result=await self.core.request('/core/v1/ai/ask',{'user_id':str(message.author.id),'guild_id':guild_id,'channel_id':str(message.channel.id),'role_ids':[str(r.id) for r in getattr(message.author,'roles',[]) if not message.guild or r.id!=message.guild.id],'question':question,'request_id':'message:'+str(message.id),'participation':participation})
            if units(result['text'])<=4000:await message.channel.send(embed=discord.Embed(description=result['text'],color=0x8B79B9),allowed_mentions=discord.AllowedMentions.none())
        except CoreError:pass
        except Exception:LOG.error('conversation_unavailable')
        finally:self.active-=1

    async def on_guild_join(self,guild):
        if self.standalone_owner is None:
            await self.register_or_defer(guild)
    async def on_guild_remove(self,guild):
        self.pending_guilds.pop(guild.id,None)
        self.guild_config_cache.pop(str(guild.id),None)
    async def heartbeat(self):
        while not self.is_closed():
            try:
                await self.core.request('/core/v1/runtime/heartbeat',{'connected':self.is_ready() and not (self.delivery_task is not None and self.delivery_task.done())})
                await self.retry_registration()
                if self.is_ready() and self.intents.members:
                    counts=[{'id':str(g.id),'members':g.member_count} for g in self.guilds if g.member_count is not None]
                    for n in range(0,len(counts),100):await self.core.request('/core/v1/guilds/counts',{'guilds':counts[n:n+100]})
            except CoreError:LOG.warning('core_health_unavailable')
            await asyncio.sleep(30)
    async def close(self):
        if self._azella_closing:return
        self._azella_closing=True
        self.stop_event.set()
        if self.delivery_task:
            try:await asyncio.wait_for(asyncio.shield(self.delivery_task),35)
            except (asyncio.TimeoutError,asyncio.CancelledError):
                self.delivery_task.cancel();await asyncio.gather(self.delivery_task,return_exceptions=True)
        if self.heartbeat_task:
            self.heartbeat_task.cancel();await asyncio.gather(self.heartbeat_task,return_exceptions=True)
        if self.automation_task:
            self.automation_task.cancel();await asyncio.gather(self.automation_task,return_exceptions=True)
        if self.automation is not None:await self.automation.close()
        if self.standalone_owner is None:
            try:
                async with asyncio.timeout(5):await self.core.request('/core/v1/runtime/heartbeat',{'connected':False})
            except (CoreError,asyncio.TimeoutError):pass
        try:await self.core.close()
        finally:await super().close()
    def context(self,i):return {'user_id':str(i.user.id),'guild_id':str(i.guild_id) if i.guild_id else None,'channel_id':str(i.channel_id) if getattr(i,'channel_id',None) else None,'role_ids':[str(r.id) for r in getattr(i.user,'roles',[]) if r.id!=i.guild_id]}
    async def execute(self,i,operation,**data):
        await i.response.defer(ephemeral=True,thinking=True)
        if self.active>=4:
            await i.followup.send('Azella занята. Повторите позже.',ephemeral=True);return
        self.active+=1
        try:
            context=self.context(i) if self.standalone_owner is None else {}
            if operation in ('search','random','record','personal'):
                from .components import ResultPicker
                personal=operation=='personal' or data.pop('personal',False)
                mode='search' if operation=='personal' else operation
                base='/core/v1/personal/' if personal else '/core/v1/library/'
                result=await self.core.request(base+mode,{**context,**data,'limit':10})
                rows=result.get('records',[result])
                if len(rows)>1:
                    await i.followup.send('Найдено записей: '+str(len(rows)),view=ResultPicker(self,context,rows,personal=personal),ephemeral=True);return
                if not rows:await i.followup.send('Ничего не найдено.',ephemeral=True);return
                record=rows[0];embed=render(record,image=record['has_image']);kwargs={}
                if not personal:
                    from .components import CardActions
                    kwargs['view']=CardActions(self,context,record)
                if record['has_image']:
                    image=await self.core.request(base+'image',{**context,'id':record['id']},binary=True)
                    kwargs['file']=discord.File(io.BytesIO(image),filename='azella.webp')
                await i.followup.send(embed=embed,ephemeral=True,**kwargs)
            elif operation=='ask':
                if self.standalone_owner is None:
                    result=await self.core.request('/core/v1/ai/ask',{**context,**data,'request_id':str(i.id)})
                    answer=result['text']
                else:
                    answer = await self.core.ask(data['question'])
                # Discord content limit: one response, no uncontrolled follow-up chains.
                if units(answer)>4000:raise CardLimitError('Ответ ИИ превышает безопасный размер сообщения.')
                await i.followup.send(embed=discord.Embed(description=answer,color=0x8B79B9),ephemeral=True)
            elif operation=='library':
                result=await self.core.request('/core/v1/library/taxonomy',context)
                await i.followup.send('Категории: '+', '.join(r['kind'] for r in result['categories']),ephemeral=True)
            elif operation=='settings':
                if not i.guild or not i.permissions.manage_guild:raise CoreError(403)
                result=await self.core.request('/core/v1/guilds/config',{**context,'for_settings':True})
                from .components import SettingsView
                await i.followup.send('Управление доступом: Azella Studio. Разрешённые команды: '+', '.join(result['commands']),view=SettingsView(self,context,result),ephemeral=True)
        except CoreError as e:
            message={403:'Доступ закрыт. Требуется одобрение владельца Azella и разрешение команды.',429:'Лимит запросов исчерпан. Повторите позже.'}.get(e.status,'Core временно недоступен. Повторите позже.')
            if self.standalone_owner is not None:
                message = 'Провайдер ИИ временно недоступен. Проверьте настройки и повторите позже.'
            await i.followup.send(message,ephemeral=True)
        except CardLimitError as e:await i.followup.send(str(e),ephemeral=True)
        except Exception:
            LOG.error('interaction_failed')
            await i.followup.send('Не удалось обработать запрос.',ephemeral=True)
        finally:self.active-=1
    async def mark_favorite(self,i,ident):
        await i.response.defer(ephemeral=True)
        if i.guild_id:await i.followup.send('Личные отметки доступны только в DM.',ephemeral=True);return
        try:
            data={**self.context(i),'id':ident}
            current=await self.core.request('/core/v1/favorites',data)
            await self.core.request('/core/v1/favorites',{**data,'favorite':True})
            await i.followup.send('Добавлено в общее личное избранное.',ephemeral=True)
        except CoreError:await i.followup.send('Нужны проверенная связь, согласие на личные отметки и отдельный доступ к общей библиотеке.',ephemeral=True)

    def add_commands(self):
        @self.tree.command(name='help',description='Как пользоваться Azella и получить доступ')
        async def help_command(i:discord.Interaction):
            if self.standalone_owner is not None:
                await i.response.send_message('Azella · /ask для владельца бота в личном чате.', ephemeral=True)
                return
            await i.response.send_message('Azella · /search /random /library /ask. Новый сервер должен одобрить владелец Azella в Studio. ИИ включается отдельно.',ephemeral=True)
        @self.tree.command(name='menu',description='Открыть меню Azella')
        async def menu(i:discord.Interaction):await help_command.callback(i)
        if self.standalone_owner is not None:
            @self.tree.command(name='ask', description='Задать вопрос ИИ в личном чате')
            @app_commands.dm_only()
            async def standalone_ask(i: discord.Interaction, question: app_commands.Range[str, 1, 2000]):
                if (i.guild_id is not None or i.user.id != self.standalone_owner
                        or getattr(i.channel, 'type', None) != discord.ChannelType.private):
                    await i.response.send_message('Команда доступна владельцу бота в личном чате.', ephemeral=True)
                    return
                await self.execute(i, 'ask', question=question)
            return
        @self.tree.command(name='search',description='Найти запись в общей библиотеке')
        @app_commands.describe(query='Что найти',category='Категория')
        @app_commands.choices(category=[app_commands.Choice(name=k,value=k) for k in ('recipe','movie','book','anime','place','series','article')])
        async def search(i:discord.Interaction,query:app_commands.Range[str,1,200],category:str=''):
            await self.execute(i,'search',query=query,category=category)
        @search.autocomplete('query')
        async def complete_search(i:discord.Interaction,current:str):
            if len(current)<2:return []
            if self.active>=4:return []
            self.active+=1
            try:
                async with asyncio.timeout(2):result=await self.core.request('/core/v1/library/search',{**self.context(i),'query':current[:200],'limit':10})
                return [app_commands.Choice(name=r['title'][:100],value=r['title'][:100]) for r in result['records']]
            except (CoreError,asyncio.TimeoutError):return []
            finally:self.active-=1
        @self.tree.command(name='random',description='Случайная рекомендация')
        @app_commands.choices(category=[app_commands.Choice(name=k,value=k) for k in ('recipe','movie','book','anime','place','series','article')])
        async def random(i:discord.Interaction,category:str=''):await self.execute(i,'random',category=category)
        @self.tree.command(name='library',description='Категории библиотеки Azella')
        async def library(i:discord.Interaction):await self.execute(i,'library')
        @self.tree.command(name='ask',description='Задать вопрос ИИ при наличии отдельного разрешения')
        @app_commands.choices(tool=[app_commands.Choice(name='Поиск в общей библиотеке',value='library_search'),app_commands.Choice(name='Случайная рекомендация',value='random_recommendation'),app_commands.Choice(name='Категории',value='category_browse')])
        async def ask(i:discord.Interaction,question:app_commands.Range[str,1,2000],tool:str=''):
            payload={'question':question}
            if tool:payload['tool']={'name':tool,'query':question[:200]}
            await self.execute(i,'ask',**payload)
        @self.tree.command(name='favorite',description='Запланировать запись в своих личных отметках')
        async def favorite(i:discord.Interaction,record_id:app_commands.Range[int,1,9007199254740991]):await self.mark_favorite(i,record_id)
        @self.tree.command(name='personal',description='Личная библиотека по проверенной связи и явному согласию')
        async def personal(i:discord.Interaction,query:app_commands.Range[str,0,200]=''):
            await self.execute(i,'personal',query=query)
        @self.tree.command(name='memory',description='Управлять памятью своего AI-диалога')
        @app_commands.choices(action=[app_commands.Choice(name='Включить',value='enable'),app_commands.Choice(name='Выключить',value='disable'),app_commands.Choice(name='Очистить',value='clear')])
        async def memory(i:discord.Interaction,action:str,all_contexts:bool=False):
            await i.response.defer(ephemeral=True)
            try:
                await self.core.request('/core/v1/ai/memory',{**self.context(i),'operation':'clear' if action=='clear' else 'configure','enabled':action=='enable','all_contexts':all_contexts})
                await i.followup.send('Настройки памяти сохранены. Память отделена по пользователю, платформе, серверу и каналу.',ephemeral=True)
            except CoreError:await i.followup.send('Память недоступна: нужны AI-доступ и настроенное шифрование.',ephemeral=True)
        @self.tree.command(name='privacy',description='Экспорт или удаление своих данных платформы')
        @app_commands.choices(action=[app_commands.Choice(name='Экспорт',value='export'),app_commands.Choice(name='Удаление',value='delete')])
        async def privacy(i:discord.Interaction,action:str,confirmation:str='',page:app_commands.Range[int,1,1000]=1):
            await i.response.defer(ephemeral=True)
            if i.guild_id:await i.followup.send('Используйте личное сообщение боту.',ephemeral=True);return
            try:
                import json
                result=await self.core.request('/core/v1/privacy',{'user_id':str(i.user.id),'private':True,'operation':action,'confirmation':confirmation,'offset':(page-1)*1000},binary=action=='export')
                if action=='export':await i.followup.send(file=discord.File(io.BytesIO(result),filename='azella-platform-data.json'),ephemeral=True)
                else:await i.followup.send('Личные данные платформы удалены. Опубликованные сообщения и учётные доказательства сохраняются отдельно.',ephemeral=True)
            except CoreError:await i.followup.send('Для удаления введите DELETE MY PLATFORM DATA. Настройки и доступ проверяются сервером.',ephemeral=True)
        @self.tree.command(name='settings',description='Информация о настройках сервера')
        @app_commands.default_permissions(manage_guild=True)
        async def settings(i:discord.Interaction):await self.execute(i,'settings')
        @self.tree.command(name='link',description='Связать свои аккаунты; права и подписки остаются раздельными')
        async def link(i:discord.Interaction,code:str=''):
            await i.response.defer(ephemeral=True)
            if i.guild_id:await i.followup.send('Используйте эту команду в личном сообщении боту.',ephemeral=True);return
            try:
                op='complete' if code else 'start'
                result=await self.core.request('/core/v1/identity/'+op,{'user_id':str(i.user.id),'private':True,'code':code})
                await i.followup.send('Аккаунты связаны.' if code else 'Подтвердите код в Studio, войдя в аккаунт с подтверждённым Telegram ID: '+result['code'],ephemeral=True)
            except CoreError:await i.followup.send('Связывание недоступно.',ephemeral=True)
        @self.tree.command(name='unlink',description='Удалить связь с другим аккаунтом')
        async def unlink(i:discord.Interaction):
            await i.response.defer(ephemeral=True)
            if i.guild_id:await i.followup.send('Используйте личные сообщения.',ephemeral=True);return
            try:
                await self.core.request('/core/v1/identity/unlink',{'user_id':str(i.user.id),'private':True})
                await i.followup.send('Связь удалена.',ephemeral=True)
            except CoreError:await i.followup.send('Операция недоступна.',ephemeral=True)

def main():
    from .check import load_environment
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / '.env')
    try:
        environment = load_environment()
    except ValueError as error:
        print(f'Configuration error: {error}', file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s')
    # Upstream transport debug logging may contain operational identifiers.
    logging.getLogger('httpx').setLevel(logging.WARNING)
    backend = environment.backend
    if isinstance(backend, StandaloneSettings):
        client = StandaloneClient(backend)
        bot = Azella(client, sync=environment.flags['DISCORD_SYNC_COMMANDS'],
                     standalone_owner=backend.owner_id)
    else:
        bot = Azella(CoreClient(backend), sync=environment.flags['DISCORD_SYNC_COMMANDS'])
    async def run():
        loop=asyncio.get_running_loop()
        for sig in (signal.SIGTERM,signal.SIGINT):loop.add_signal_handler(sig,lambda:asyncio.create_task(bot.close()))
        async with bot:await bot.start(environment.token)
    try:
        asyncio.run(run())
    except discord.LoginFailure:
        print('Discord rejected DISCORD_BOT_TOKEN. Check the token in .env', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
