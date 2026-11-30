"""Declarative inline menus. Visibility never grants command permissions."""
import asyncio
from aiogram import F
from aiogram.types import InlineKeyboardButton as Button,InlineKeyboardMarkup as Markup
from azella import modules,bot_commands,workspace_config as config

CALLBACKS = {
 'search':('v1:search','menu:search'),'watch':('dash:go:watch','dash:go:watch'),
 'read':('dash:go:read','dash:go:read'),'cook':('dash:go:cook','dash:go:cook'),
 'places':('dash:go:places','dash:go:places'),'random':('v1:random','menu:random'),
 'favorites':('v1:mine','menu:favorites'),'lists':('v1:mine','menu:mylist'),
 'tasks':('hub:page:0',None),'activities':('v1:activity','chance:activity'),
 'decision':('v1:decision','chance:decision'),'settings':('v1:settings',None),
 'help':('help:home','help:home'),
}


async def render(app,message,actor=None,parent=None):
    ident=actor or message.from_user.id;scope=message.chat.id if message.chat.id<0 else 0
    root,_=modules.configuration_path(app.store.path,scope)
    if not await asyncio.to_thread(modules.enabled,'commands',root,scope):return None
    row=await asyncio.to_thread(config.record,root,'menu',scope)
    if not row['revision'] and scope:row=await asyncio.to_thread(config.record,root,'menu',0)
    if not row['revision']:return None
    nodes=row['document']['nodes'];owner=bool(app.OWNER_ID and ident==app.OWNER_ID)
    admin=owner or await app.is_admin(ident,message.bot,message.chat.id)
    async def visible(node):
        if node['audience']=='owner' and not owner or node['audience']=='admins' and not admin:return False
        if 'children' in node:return any([await visible(child) for child in node['children']])
        action=node['action'];module,command=config.ACTIONS[action][1:]
        return bool(CALLBACKS[action][0 if scope==0 else 1] and (not module or await asyncio.to_thread(modules.enabled,module,root,scope)) and await asyncio.to_thread(bot_commands.allowed,root,command,scope=scope,admin=admin,owner=owner))
    if parent:
        node=next((n for n in nodes if n['id']==parent),None)
        if not node or 'children' not in node or not await visible(node):return Markup(inline_keyboard=[[Button(text='Главное меню',callback_data='dash:home')]])
        nodes=node['children']
    buttons=[]
    for node in nodes:
        if await visible(node):buttons.append(Button(text=node['label'],callback_data='dash:'+node['id'] if 'children' in node else CALLBACKS[node['action']][0 if scope==0 else 1]))
    rows=[buttons[i:i+2] for i in range(0,len(buttons),2)]
    if parent:rows.append([Button(text='← Главное меню',callback_data='dash:home')])
    return Markup(inline_keyboard=rows) if rows else Markup(inline_keyboard=[[Button(text='Помощь',callback_data='help:home')]])


def install(app):
    @app.dp.callback_query(F.data.startswith('dash:'))
    async def menu(c):
        if not c.message:return await c.answer()
        if c.data.startswith('dash:go:'):
            root,scope=modules.configuration_path(app.store.path,c.message.chat.id if c.message.chat.id<0 else 0)
            record=config.record(root,'menu',scope)
            if not record['revision'] and scope:record=config.record(root,'menu',0)
            choices=set()
            for parent in [None]+[n['id'] for n in record['document'].get('nodes',[]) if 'children' in n]:
                view=await render(app,c.message,c.from_user.id,parent)
                if view:choices.update(b.callback_data for row in view.inline_keyboard for b in row)
            if c.data not in choices:return await c.answer('Эта кнопка больше недоступна',show_alert=True)
            categories={'watch':{'movie','series'},'read':{'book'},'cook':{'recipe'},'places':{'place'}}.get(c.data.rsplit(':',1)[-1],set())
            category=app.category_scope(c.message)
            if category=='forbidden':return await c.answer('Нет доступа в этой теме',show_alert=True)
            if category:categories&={'movie','series'} if category=='media' else {category}
            if not categories:return await c.answer('Открой соответствующую тему группы',show_alert=True)
            proxy=c.message.model_copy(update={'from_user':c.from_user}).as_(c.bot)
            await app.navigator.create(proxy,'',categories)
            return await c.answer()
        markup=await render(app,c.message,c.from_user.id,None if c.data=='dash:home' else c.data.partition(':')[2])
        if markup:
            await c.message.edit_reply_markup(reply_markup=markup)
        await c.answer()
