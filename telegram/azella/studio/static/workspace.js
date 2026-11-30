'use strict';
const studioRoleLabels={admin:'Общий администратор',group_admin:'Администратор группы',editor:'Редактор',viewer:'Просмотр'};
pages.splice(2,0,['collections','◇','Коллекции'],['personal','♡','Моё избранное']);
pages.push(['quality','✓','Проверка библиотеки']);
pages.push(['operations','◈','Состояние системы']);
$('#nav').innerHTML=pages.map(([key,icon,name])=>`<a href="#${key}" data-page="${key}"><span>${icon}</span>${name}</a>`).join('');
const can=cap=>user?.role==='group_admin'?false:user?.role==='admin'||(user?.capabilities?.[cap]??(user?.role==='editor'&&['library','draft'].includes(cap)));
const guarded=async fn=>{try{await fn();}catch(e){notify(e.message);}};
function clickAll(selector,fn){document.querySelectorAll(selector).forEach(b=>b.onclick=()=>guarded(()=>fn(b)));}
function optionList(rows,selected=''){return rows.map(r=>`<option value="${r.id}" ${String(selected)===String(r.id)?'selected':''}>${esc(r.title||r.name)}</option>`).join('');}
window.workspacePages={quality:qualityPage,collections:collectionPage,personal:personalPage,operations:operationPage};
window.afterStudioRender=async key=>{
  const admin=$('[data-page="operations"]');if(admin)admin.hidden=user.role!=='admin';
  if(!can('library'))document.querySelectorAll('#new-item,#quick-import,#quick-media,#add,#import,#media-form,#category-form,#type-form,#categorize-form,#link-form').forEach(e=>e.hidden=true);
  if(!can('draft'))document.querySelectorAll('#quick-post,#new-post,#new-series').forEach(e=>e.hidden=true);
  if(key==='library'&&(can('library')||can('publish'))){$('#page').insertAdjacentHTML('afterbegin','<p><a href="#quality">✓ Проверка всей библиотеки →</a></p>');}
  if(key==='settings'){await accountControls();if(user.role==='admin')await stickerControls();}
  if(key==='planner')await editorialControls();
};

async function collectionPage(){
  const rows=await api('collections');
  $('#page').innerHTML=heading('Коллекции','Планы на вечер, поездки и рецепты на неделю — собирай своё.')+`<section class="panel"><form id="create-collection" class="toolbar"><input name="name" required maxlength="100" placeholder="Например: Посмотреть вечером"><button class="primary">＋ Коллекция</button></form></section><div class="grid">${rows.map(c=>`<article class="card"><div class="card-body"><span class="badge">${c.item_ids.length} записей</span><h3>${esc(c.name)}</h3><button data-collection="${c.id}">Открыть</button><button data-digest="${c.id}">Подборка для поста</button></div></article>`).join('')}</div>${rows.length?'':empty('Создай свою первую коллекцию.','◇')}`;
  bind('create-collection','submit',async e=>{e.preventDefault();await api('collections',{method:'POST',body:{operation:'create',...formData(e.target)}});await render();});
  clickAll('[data-collection]',async b=>{
    const collection=rows.find(c=>c.id===Number(b.dataset.collection));
    function updateCount(){const badge=document.querySelector('[data-collection="'+collection.id+'"]')?.closest('.card')?.querySelector('.badge');if(badge)badge.textContent=collection.item_ids.length+' записей';}
    async function show(offset=0){
      const version=renderVersion;
      const page=await api('collections/'+collection.id+'/items?offset='+offset);
      if(version!==renderVersion||location.hash!=='#collections')return;
      modal(collection.name,`<form id="rename-collection" class="toolbar"><input name="name" value="${esc(collection.name)}" required><button>Переименовать</button></form><div>${page.rows.map(i=>`<div class="settings-row"><button data-open-item="${i.id}">${esc(i.title)}</button><small>${i.archived?'В архиве':''}</small><button data-remove-item="${i.id}">Убрать</button></div>`).join('')}</div><div class="actions">${offset?'<button id="collection-prev">← Назад</button>':''}${page.has_more?'<button id="collection-next">Далее →</button>':''}</div><form id="find-collection-item"><label>Найти запись для добавления<input name="q" maxlength="256"></label><button>Найти</button></form><form id="add-to-collection"><label>Добавить запись<select name="item_id"></select></label><button class="primary">Добавить</button></form>`);
      async function choices(q=''){const items=await api('items?limit=60&q='+encodeURIComponent(q));if($('#add-to-collection'))$('#add-to-collection select').innerHTML=optionList(items.filter(i=>!collection.item_ids.includes(i.id)));}
      bind('find-collection-item','submit',async e=>{e.preventDefault();await choices(formData(e.target).q);});await choices();
      bind('collection-prev','click',async()=>{closeModal();await show(Math.max(0,offset-page.limit));});
      bind('collection-next','click',async()=>{closeModal();await show(offset+page.limit);});
      bind('rename-collection','submit',async e=>{e.preventDefault();const name=formData(e.target).name;await api('collections',{method:'POST',body:{id:collection.id,operation:'rename',name}});collection.name=name;closeModal();await show(offset);});
      bind('add-to-collection','submit',async e=>{e.preventDefault();const id=Number(formData(e.target).item_id);if(!id)throw Error('Найди и выбери запись.');await api('collections',{method:'POST',body:{id:collection.id,operation:'add',item_id:id}});collection.item_ids.push(id);updateCount();closeModal();await show();});
      clickAll('[data-open-item]',async e=>{closeModal();await viewItem(e.dataset.openItem);});
      clickAll('[data-remove-item]',async e=>{const id=Number(e.dataset.removeItem);await api('collections',{method:'POST',body:{id:collection.id,item_id:id,operation:'remove'}});collection.item_ids=collection.item_ids.filter(i=>i!==id);updateCount();closeModal();await show(offset);});
    }
    await show();
  });
  clickAll('[data-digest]',async b=>{const data=await api('collections/'+b.dataset.digest+'/digest');postForm();$('#post-form [name="body"]').value=data.text;$('#post-form [name="body"]').dispatchEvent(new Event('input'));});
}

async function personalPage(){
  const data=await api('me');
  $('#page').innerHTML=heading('Моё избранное','Твои сохранённые записи, история и список покупок из Telegram.')+
    (!data.linked?`<section class="panel">${empty('Свяжи свой Telegram в настройках профиля.<br>Подтверждение выполняется в личном чате с ботом.','♡')}<a href="#settings">Открыть настройки ↗</a></section>`:`<div class="columns"><section class="panel"><h2>Избранное</h2>${data.favorites.map(i=>{const p=JSON.parse(i.payload);return `<div class="settings-row"><button data-personal-item="${p._studio_id||''}">${esc(i.title)}</button><small>Сохранено в Telegram</small></div>`;}).join('')||empty('Пока нет сохранённых записей.')}<h2>Статусы</h2>${data.statuses.map(i=>`<p>${esc(i.title)} · ${i.status==='done'?'Готово':'Не предлагать'}</p>`).join('')}</section><section class="panel"><h2>Список покупок</h2>${data.shopping.map(i=>`<div class="settings-row"><label><input type="checkbox" data-shopping-check="${i.id}" ${i.checked?'checked':''}> ${esc(i.name)} · ${esc(i.amount)} ${esc(i.unit)}</label><button data-shopping-remove="${i.id}">×</button></div>`).join('')||empty('Добавь ингредиенты из карточки рецепта.')}<h2>История рекомендаций</h2>${data.history.slice(0,20).map(i=>`<p>${esc(i.title)}</p>`).join('')}</section></div>`);
  clickAll('[data-personal-item]',async b=>{if(b.dataset.personalItem)await viewItem(b.dataset.personalItem);});
  document.querySelectorAll('[data-shopping-check]').forEach(box=>box.onchange=()=>guarded(async()=>{await api('me',{method:'POST',body:{operation:'shopping_check',id:Number(box.dataset.shoppingCheck),checked:box.checked}});}));
  clickAll('[data-shopping-remove]',async b=>{await api('me',{method:'POST',body:{operation:'shopping_remove',id:Number(b.dataset.shoppingRemove)}});await render();});
}

const originalViewItem=viewItem;
viewItem=async function(id){
  await originalViewItem(id);
  const [item,preview,collections,similar]=await Promise.all([api('items/'+id),api('items/'+id+'/preview'),window.studioModuleEnabled?.('collections')===false?Promise.resolve([]):api('collections'),api('items/'+id+'/similar')]);
  if(!$('#modal').open||$('#modal-title').textContent!==item.title)return;
  if(!can('library'))document.querySelectorAll('#edit-item,#archive-item,#enrich-item,#edit-aliases').forEach(b=>b.hidden=true);
  const coords=item.attributes.coordinates;
  if(similar.length){$('#modal-body').insertAdjacentHTML('beforeend','<section class="panel"><h3>Похожие записи по тегам</h3>'+similar.map(i=>`<button data-similar="${i.id}">${esc(i.title)}</button>`).join(' ')+'</section>');clickAll('[data-similar]',async b=>{closeModal();await viewItem(b.dataset.similar);});}
  const raw=$('#modal-body > pre');if(raw){const details=document.createElement('details');details.innerHTML='<summary>Все характеристики</summary>';raw.before(details);details.append(raw);}
  $('#modal-body').insertAdjacentHTML('beforeend',`<section class="panel"><h3>Как увидит Telegram</h3><div class="telegram-preview"><pre>${esc(preview.text)}</pre></div></section>${coords?`<p><a href="https://www.openstreetmap.org/?mlat=${encodeURIComponent(coords.lat)}&mlon=${encodeURIComponent(coords.lon)}#map=14/${encodeURIComponent(coords.lat)}/${encodeURIComponent(coords.lon)}" target="_blank" rel="noopener noreferrer">Открыть точку на карте ↗</a></p>`:''}<section class="panel"><h3>Личное</h3><div class="actions"><button id="personal-fav">♡ В избранное / убрать</button><button id="personal-done">✓ Готово</button><button id="personal-skip">Не предлагать</button><button id="personal-clear">Снять статус</button>${item.kind==='recipe'?'<button id="personal-shopping">🛒 Ингредиенты в покупки</button>':''}</div><form id="item-collection"><label>Коллекция<select name="id">${optionList(collections)}</select></label><button>Добавить в коллекцию</button></form></section>${user.role!=='viewer'?`<section class="panel"><h3>Фото и файлы записи</h3><form id="item-media"><input name="file" type="file" accept=".jpg,.jpeg,.png,.webp,.pdf,.txt,.zip" required><label>Автор<input name="attribution"></label><label>Лицензия<input name="license" placeholder="Собственное фото / CC BY…"></label><button>Загрузить</button></form></section>`:''}`);
  if(window.studioModuleEnabled?.('collections')===false)$('#item-collection').hidden=true;
  if(window.studioModuleEnabled?.('personal')===false)document.querySelectorAll('[id^=personal-]').forEach(e=>e.hidden=true);
  if(window.studioModuleEnabled?.('media')===false&&$('#item-media'))$('#item-media').hidden=true;
  for(const [key,operation,status] of [['fav','favorite'],['done','status','done'],['skip','status','skip'],['clear','status','clear'],['shopping','shopping']])bind('personal-'+key,'click',async()=>{await api('me',{method:'POST',body:{operation,status,item_id:item.id,request_key:crypto.randomUUID()}});notify('Сохранено в твоём Telegram');});
  bind('item-collection','submit',async e=>{e.preventDefault();await api('collections',{method:'POST',body:{operation:'add',item_id:item.id,...formData(e.target)}});notify('Добавлено в коллекцию');});
  if(can('library')&&$('#item-media')){
    $('#item-media').insertAdjacentHTML('afterend',`<form id="item-url-media"><label>Прямая HTTPS ссылка на фото<input name="url" type="url" required></label><button>Скачать и добавить</button></form><div class="actions">${item.media.filter(m=>m.mime.startsWith('image/')).map(m=>`<div><img src="/api/media/${m.id}?width=320" width="100" alt="${esc(m.filename)}"><button data-primary-photo="${m.id}">Сделать обложкой</button><button data-detach-photo="${m.id}">Убрать из карточки</button></div>`).join('')}</div>`);
    bind('item-url-media','submit',async event=>{event.preventDefault();await api('media/url',{method:'POST',body:{item_id:item.id,revision:item.revision,url:event.target.elements.url.value,consent:true}});closeModal();await viewItem(item.id);});
    const photoAction=async(media,operation)=>{if(!confirm('Изменить фото? Карточка потребует повторной проверки.'))return;await api('content/items/'+item.id+'/media',{method:'POST',body:{media_id:Number(media),revision:item.revision,operation,confirm:true}});closeModal();await viewItem(item.id);};
    clickAll('[data-primary-photo]',b=>photoAction(b.dataset.primaryPhoto,'primary'));clickAll('[data-detach-photo]',b=>photoAction(b.dataset.detachPhoto,'detach'));
  }
  bind('item-media','submit',async e=>{e.preventDefault();const body=new FormData(e.target);body.set('item_id',item.id);await api('media',{method:'POST',body});closeModal();await viewItem(item.id);});
};

const originalItemForm=itemForm;
itemForm=function(item=null){
  originalItemForm(item);
  const attributes=$('#item-attributes'),form=$('#item-form');
  const enhance=()=>{
    const kind=form.querySelector('[name="kind"]').value;let data={};try{data=JSON.parse(attributes.value);}catch{}
    const ingredient=form.querySelector('[data-attribute="ingredients"]');
    if(ingredient){ingredient.parentElement.innerHTML=`Ингредиенты · продукт | количество | единица<textarea id="recipe-ingredients" rows="5" placeholder="Курица | 500 | г\nСоль | | по вкусу">${esc(Array.isArray(data.ingredients)?data.ingredients.map(i=>`${i.name} | ${i.amount??''} | ${i.unit||''}`).join('\n'):data.ingredients||'')}</textarea>`;const input=$('#recipe-ingredients');input.oninput=()=>{let value;try{value=JSON.parse(attributes.value);}catch{return;}const rows=input.value.split('\n').filter(s=>s.trim()).map(line=>line.split('|').map(s=>s.trim()));input.setCustomValidity(rows.some(r=>r.length!==3)?'Каждая строка: продукт | количество | единица':'');value.ingredients=rows.map(r=>({name:r[0],amount:r[1]||'',unit:r[2]||''}));attributes.value=JSON.stringify(value,null,2);};}
  };
  const type=form.querySelector('[name="kind"]'),old=type.onchange;type.onchange=()=>{old();enhance();};enhance();
  const source=form.querySelector('[name="sources"]');source.parentElement.hidden=true;
  const first=(()=>{try{return JSON.parse(source.value)[0]||{};}catch{return {};}})();
  source.parentElement.insertAdjacentHTML('beforebegin',`<div class="full split-form"><label class="full">Источник<input id="source-url" type="url" placeholder="https://…" value="${esc(first.url||'')}"></label><label>Лицензия источника<input id="source-license" value="${esc(first.license||'')}"></label><label>Атрибуция<input id="source-attribution" value="${esc(first.attribution||'')}"></label></div>`);
  for(const id of ['source-url','source-license','source-attribution'])$('#'+id).oninput=()=>{let sources=[];try{sources=JSON.parse(source.value);}catch{}const entry={...(sources[0]||{}),url:$('#source-url').value,license:$('#source-license').value,attribution:$('#source-attribution').value};if(!entry.license)delete entry.license;if(!entry.attribution)delete entry.attribution;source.value=JSON.stringify(entry.url?[entry,...sources.slice(1)]:sources.slice(1));};
  const label=attributes.parentElement;const details=document.createElement('details');details.className='full';const summary=document.createElement('summary');summary.textContent='Дополнительные характеристики';label.before(details);details.append(summary,label);
};

const originalPostForm=postForm;
postForm=function(item=null){
  originalPostForm(item);
  $('#post-form').insertAdjacentHTML('beforeend','<section class="panel"><h3>Предпросмотр публикации</h3><div class="telegram-preview" id="post-live-preview"></div></section>');
  const body=$('#post-form [name="body"]');const preview=()=>{if($('#post-live-preview'))$('#post-live-preview').textContent=body.value;};body.addEventListener('input',preview);preview();
  if(item?.id){const initial=body.value;api('items/'+item.id+'/preview').then(data=>{if(body.isConnected&&body.value===initial){body.value=data.text;preview();}}).catch(e=>notify(e.message));}
  if(item?.id&&can('ai')&&user.role!=='admin'){$('#post-form').insertAdjacentHTML('beforeend','<label><input id="workspace-ai-consent" type="checkbox"> Разрешаю передать факты записи текущему AI-провайдеру</label><button type="button" id="workspace-rewrite">✦ Переписать через AI</button>');bind('workspace-rewrite','click',async()=>{const result=await api('ai/rewrite',{method:'POST',body:{item_id:item.id,consent:$('#workspace-ai-consent').checked}});body.value=result.text;preview();notify(result.notice);});}
  if(item?.media?.length){const input=$('#post-form [name="media_id"]');input.parentElement.innerHTML=`Вложение<select name="media_id"><option value="">Без вложения</option>${item.media.map(m=>`<option value="${m.id}">${esc(m.filename)}</option>`).join('')}</select><small>Подпись до 1000 символов</small>`;}
};

async function editorialControls(){
  const [rows,series,collections,legacy]=await Promise.all([api('posts'),api('series'),window.studioModuleEnabled?.('collections')===false?Promise.resolve([]):api('collections'),api('legacy-schedules')]);
  const scheduled=rows.filter(r=>r.status==='scheduled').sort((a,b)=>new Date(a.scheduled_at)-new Date(b.scheduled_at));
  $('#page').insertAdjacentHTML('beforeend',`<section class="panel"><h2>Календарь публикаций</h2><div class="calendar-list">${scheduled.map(p=>`<div class="calendar-entry"><strong>${date(p.scheduled_at)}</strong><p>${esc(p.body.slice(0,100))}</p><small>${esc(p.channel)} · ${esc(p.destination)}</small></div>`).join('')||empty('Публикаций в календаре пока нет.')}</div></section><section class="panel"><h2>Редактировать черновики</h2>${rows.filter(p=>['draft','approved'].includes(p.status)).map(p=>`<div class="settings-row"><span>${esc(p.body.slice(0,80))}</span><button data-edit-draft="${p.id}">Редактировать</button></div>`).join('')}</section><section class="panel"><h2>Повторяющиеся рубрики</h2><p>По расписанию создаются черновики. Публикация проходит обычное согласование. Записи коллекции не повторяются; после исчерпания рубрика приостанавливается.</p>${series.map(s=>`<div class="settings-row"><div>${esc(s.name)}<small>${s.template.schedule?'По дням недели · '+esc(s.template.schedule.time)+' · '+esc(s.template.schedule.timezone):'Каждые '+s.interval_days+' дн.'} · ${date(s.next_at)}</small></div><button data-series="${s.id}" data-enabled="${!s.enabled}">${s.enabled?'Приостановить':'Включить'}</button></div>`).join('')}<button id="new-series" class="primary">＋ Рубрика</button></section>`);
  if(legacy.length){$('#page').insertAdjacentHTML('beforeend','<section class="panel"><h2>Подборки Telegram</h2>'+legacy.map(p=>`<div class="settings-row"><div>${esc(names[p.category]||p.category)}<small>${esc(p.next_at)} UTC · ${p.enabled===1?'Запланировано':p.enabled===-1?'Требуется сверка':'Завершено / отменено'}</small></div>${p.enabled===1&&can('publish')?`<button data-legacy-cancel="${p.id}">Отменить</button>`:''}</div>`).join('')+'</section>');clickAll('[data-legacy-cancel]',async b=>{const row=legacy.find(p=>p.id===Number(b.dataset.legacyCancel));await api('legacy-schedules',{method:'POST',body:{id:row.id,next_at:row.next_at}});await render();});}
  clickAll('[data-edit-draft]',async b=>{const post=rows.find(p=>p.id===Number(b.dataset.editDraft));modal('Редактировать черновик',`<form id="edit-draft"><textarea name="body" rows="10" required maxlength="${post.media_id?1000:4000}">${esc(post.body)}</textarea><div class="notice">После изменения понадобится новое согласование.</div><button class="primary">Сохранить</button></form>`);bind('edit-draft','submit',async e=>{e.preventDefault();await api('posts/'+post.id,{method:'POST',body:{action:'edit',revision:post.revision,...formData(e.target)}});closeModal();await render();});});
  clickAll('[data-series]',async b=>{await api('series/'+b.dataset.series,{method:'POST',body:{enabled:b.dataset.enabled==='true'}});await render();});
  bind('new-series','click',()=>{modal('Новая рубрика',`<form id="series-form"><label>Название<input name="name" required></label><label>Коллекция<select name="collection_id"><option value="">Повторять заданный текст</option>${optionList(collections)}</select></label><label>Текст<textarea name="body" maxlength="4000"></textarea></label><div class="split-form"><label>Канал<select name="channel"><option value="telegram">Telegram</option><option value="facebook">Facebook Page</option></select></label><label>Адресат<input name="destination" required></label><label>Тема Telegram<input name="thread_id" type="number" min="1"></label><label>Интервал · дни<input name="interval_days" type="number" value="7" min="1" max="365" required></label><label>Первый черновик<input name="next_at" type="datetime-local" required></label></div><button class="primary">Создать рубрику</button></form>`);bind('series-form','submit',async e=>{e.preventDefault();const d=formData(e.target);const schedule=d.recurrence==='weekly'?{weekdays:new FormData(e.target).getAll('weekday').map(Number),time:d.weekly_time,timezone:d.weekly_timezone}:undefined;await api('series',{method:'POST',body:{name:d.name,schedule,interval_days:Number(d.interval_days),next_at:schedule?null:new Date(d.next_at).toISOString(),template:{channel:d.channel,destination:d.destination,thread_id:d.thread_id?Number(d.thread_id):null,body:d.body,collection_id:d.collection_id?Number(d.collection_id):null}}});closeModal();await render();});});
}

async function accountControls(){
  const me=await api('session');user=me;const accountContainer=$('#control-access')||$('#page');
  accountContainer.insertAdjacentHTML('beforeend',`<section class="panel"><h2>Твой профиль</h2><p>${me.telegram_id?'Telegram подтверждён: '+esc(me.telegram_id):'Telegram пока не связан'}</p><button id="link-telegram">Связать Telegram</button><div id="link-command"></div><form id="password-form"><div class="split-form"><label>Текущий пароль<input name="old_password" type="password" required autocomplete="current-password"></label><label>Новый пароль<input name="password" type="password" minlength="12" maxlength="256" required autocomplete="new-password"></label></div><button>Сменить пароль и завершить сессии</button></form></section><section id="account-admin" class="panel" hidden></section>`);
  bind('link-telegram','click',async()=>{const data=await api('account/link',{method:'POST',body:{}});$('#link-command').innerHTML=`<p>Отправь в личный чат с ботом в течение 5 минут:</p><pre>${esc(data.command)}</pre>`;});
  bind('password-form','submit',async e=>{e.preventDefault();await api('account/password',{method:'POST',body:formData(e.target)});showLogin();notify('Пароль изменён. Войди заново.');});
  if(user.role!=='admin')return;
  const accounts=await api('users');$('#account-admin').hidden=false;$('#account-admin').innerHTML='<h2>Пользователи и права</h2>'+accounts.map(a=>`<div class="settings-row"><div><strong>${esc(a.username)}</strong><small>${esc(studioRoleLabels[a.role]||a.role)} · ${a.enabled?'Активен':'Отключён'}</small></div><div class="actions"><button data-account="${a.id}">Настроить</button><button data-revoke="${a.id}">Завершить сессии</button>${a.telegram_id?`<button data-unlink="${a.id}">Отвязать Telegram</button>`:''}</div></div>`).join('');
  clickAll('[data-revoke]',async b=>{await api('users/'+b.dataset.revoke,{method:'POST',body:{operation:'revoke_sessions'}});notify('Сессии завершены');if(Number(b.dataset.revoke)===user.id)showLogin();});
  clickAll('[data-unlink]',async b=>{await api('users/'+b.dataset.unlink,{method:'POST',body:{operation:'unlink_telegram'}});notify('Telegram отвязан');if(Number(b.dataset.unlink)===user.id)showLogin();else await render();});
  clickAll('[data-account]',async b=>{const a=accounts.find(u=>u.id===Number(b.dataset.account));const defaults={admin:['library','ai','draft','publish'],editor:['library','draft'],viewer:[],group_admin:[]};modal('Доступ: '+a.username,`<form id="grants-form"><label>Роль<select name="role">${['admin','group_admin','editor','viewer'].map(r=>`<option value="${r}" ${r===a.role?'selected':''}>${studioRoleLabels[r]}</option>`).join('')}</select></label><label>ID назначенных групп через запятую<input name="group_scopes" value="${esc((a.group_scopes||[]).join(', '))}" placeholder="-100…"></label><label><input name="enabled" type="checkbox" ${a.enabled?'checked':''}> Учётная запись активна</label>${Object.entries({library:'Изменение библиотеки',ai:'Генерация через AI',draft:'Создание черновиков и рубрик',publish:'Согласование и отправка'}).map(([k,label])=>`<label><input type="checkbox" name="${k}" ${(a.capabilities[k]??defaults[a.role].includes(k))?'checked':''}> ${label}</label>`).join('')}<button class="primary">Сохранить права</button></form><form id="reset-password"><label>Новый пароль<input name="password" type="password" minlength="12" maxlength="256" required autocomplete="new-password"></label><button>Сбросить пароль и сессии</button></form>`);
    const grants=$('#grants-form'),roleSelect=grants.elements.role;
    function limitGroupGrants(reset=false){for(const key of ['library','ai','draft','publish']){const input=grants.elements[key];input.disabled=roleSelect.value==='group_admin';if(input.disabled)input.checked=false;else if(reset)input.checked=defaults[roleSelect.value].includes(key);}}
    roleSelect.addEventListener('change',()=>limitGroupGrants(true));limitGroupGrants();
    bind('grants-form','submit',async e=>{e.preventDefault();const f=e.target;await api('users/'+a.id,{method:'POST',body:{operation:'grants',role:f.elements.role.value,group_scopes:f.elements.group_scopes.value.trim()?f.elements.group_scopes.value.split(/[\s,;]+/).filter(Boolean).map(Number):[],enabled:f.elements.enabled.checked,capabilities:Object.fromEntries(['library','ai','draft','publish'].map(k=>[k,f.elements[k].checked]))}});closeModal();if(a.id===user.id)showLogin();else await render();});
    bind('reset-password','submit',async e=>{e.preventDefault();await api('users/'+a.id,{method:'POST',body:{operation:'reset_password',...formData(e.target)}});closeModal();notify('Пароль изменён, сессии завершены');if(a.id===user.id)showLogin();});
  });
}

async function operationPage(){
  const [report,conflicts]=await Promise.all([api('operations'),api('sync')]);
  report.alerts=[...report.alerts,...(report.workers||[]).filter(w=>w.stale).map(w=>'Ожидается свежий сигнал обработчика: '+w.name)];
  $('#page').innerHTML=heading('Состояние системы','Резервные копии, публикации и синхронизация под контролем.')+`<section class="panel"><h2>Проверки</h2>${report.resources?`<p>RAM доступно: ${report.resources.ram_available===null?'нет данных':(report.resources.ram_available/1024**2).toFixed(0)+' МБ'} · swap свободно: ${report.resources.swap_free===null?'нет данных':(report.resources.swap_free/1024**2).toFixed(0)+' МБ'}</p><p>RSS процесса: ${report.resources.process_rss===null?'нет данных':(report.resources.process_rss/1024**2).toFixed(1)+' МБ'} · CPU: ${report.resources.cpu_percent==null?'ожидание второго замера':Number(report.resources.cpu_percent).toFixed(1)+'%'} (${report.resources.cpu_count??'—'} ядер) · load average: ${(report.resources.load_average||[]).map(v=>Number(v).toFixed(2)).join(' / ')||'нет данных'}</p>`:''}<p>Свободно на диске: ${(report.disk_free/1024**3).toFixed(1)} ГБ</p>${report.alerts.map(a=>`<div class="notice">${esc(a)}</div>`).join('')||'<span class="badge sent">Проблем не обнаружено</span>'}<h3>Последние операции</h3>${report.state.filter(r=>r.key!=='owner_alert').map(r=>`<div class="settings-row"><span>${({sync:'Синхронизация',backup:'Резервная копия'})[r.key]||esc(r.key)}</span><small>${esc(r.value.status||'')} · ${date(r.updated_at)}</small></div>`).join('')}<button id="backup-now" class="primary">Создать и проверить резервную копию</button><p>Автоматический режим и уведомления владельцу включаются в локальных настройках сервера.</p></section><section class="panel"><h2>Конфликты каталога</h2>${conflicts.map(c=>`<article class="panel"><strong>${esc(c.details.studio?.title||'Карточка')}</strong><div class="columns"><div><h3>Telegram</h3><pre>${esc(JSON.stringify(c.details.telegram,null,2))}</pre><button data-resolve="${c.id}" data-source="telegram">Выбрать Telegram</button></div><div><h3>Studio</h3><pre>${esc(JSON.stringify(c.details.studio,null,2))}</pre><button data-resolve="${c.id}" data-source="studio">Выбрать Studio</button></div></div></article>`).join('')||empty('Конфликтов нет. Изменения передаются автоматически.')}</section>`;
  bind('backup-now','click',async()=>{const b=$('#backup-now');b.disabled=true;try{const data=await api('operations',{method:'POST',body:{operation:'backup'}});notify('Копия создана и проверена: '+data.name);await render();}finally{if(b.isConnected)b.disabled=false;}});
  clickAll('[data-resolve]',async b=>{const row=conflicts.find(c=>c.id===Number(b.dataset.resolve));await api('sync',{method:'POST',body:{id:row.id,sqlite_hash:row.sqlite_hash,revision:row.revision,resolution:b.dataset.source}});await render();});
}
if(user)render();

async function qualityPage(offset=0){
  const data=await api('quality?offset='+offset),s=data.summary;
  $('#page').innerHTML=heading('Проверка библиотеки','Автоматическая проверка всех карточек, включая архив. Без изменения данных и внешних запросов.')+`<section class="panel"><div class="actions">${can('library')?'<button id="quality-run" class="primary">Проверить всю библиотеку</button>':''}</div><p>${s?`Проверено: ${s.total} · Карточек с замечаниями: ${s.affected} · Ошибок: ${s.errors} · Предупреждений: ${s.warnings}<br>Средняя полнота: ${s.average_score??'—'}/100 · Без обложек: ${s.missing_covers??'—'} · Без описаний: ${s.missing_descriptions??'—'} · Без жанров: ${s.missing_genres??'—'}<br>Последняя проверка: ${date(s.checked_at)}`:'Первая автоматическая проверка выполняется после запуска Studio.'}</p><small>По умолчанию проверка запускается раз в сутки. Пропуски — рекомендации по заполнению, а не запрет на сохранение. Изменённые после проверки карточки нужно проверить повторно.</small></section><section class="panel"><h2>Замечания к карточкам</h2>${data.rows.map(r=>`<article class="panel"><button data-quality-item="${r.item_id}">${esc(r.title)}</button> <span class="badge">${esc(names[r.kind]||r.kind)}</span> ${r.archived?'<span class="badge">Архив</span>':''}${r.stale?'<div class="notice">Карточка изменена после проверки. Замечания могут быть устаревшими.</div>':''}<ul>${r.issues.map(i=>`<li class="${i.severity==='error'?'error':''}">${esc(i.message)}</li>`).join('')}</ul></article>`).join('')||empty(s?'Замечаний нет.':'Отчёт ещё не готов.')}<div class="actions">${offset?'<button id="quality-prev">← Назад</button>':''}${offset+data.limit<data.total?'<button id="quality-next">Далее →</button>':''}</div><small>Карточек с замечаниями в отчёте: ${data.total}</small></section>`;
  bind('quality-run','click',async()=>{const b=$('#quality-run');b.disabled=true;b.textContent='Проверяю…';try{const result=await api('quality',{method:'POST',body:{}});notify(result.status==='busy'?'Проверка уже выполняется':'Проверка завершена');await qualityPage();}finally{if(b.isConnected){b.disabled=false;b.textContent='Проверить всю библиотеку';}}});
  bind('quality-prev','click',()=>qualityPage(Math.max(0,offset-data.limit)));bind('quality-next','click',()=>qualityPage(offset+data.limit));
  clickAll('[data-quality-item]',b=>viewItem(b.dataset.qualityItem));
}



async function stickerControls(){
  const version=renderVersion,tools=await api('bot/tools');
  if(version!==renderVersion||location.hash!=='#settings')return;
  $('#page').insertAdjacentHTML('beforeend',`<section class="panel" id="sticker-tools"><h2>🎨 Стикеры через Telegram</h2><p>Создай набор или добавь стикеры в существующий. В боте доступны ZIP, PNG, WebP, TGS и WebM. Загрузка в Telegram начинается после предпросмотра и подтверждения.</p>${tools.url?`<a class="primary" href="${esc(tools.url)}" target="_blank" rel="noopener noreferrer">Открыть управление стикерами</a>`:'<p>Открой личный чат со своим ботом.</p>'}<p>Команда: <code>/stickers</code>. Нужны права администратора бота; при выключенном разделе владелец может включить его через <code>/setcfg stickers_enabled true</code>.</p><small>Права администратора Studio сами по себе не дают прав управления стикерами в боте.</small></section>`);
}

function aliasForm(item){
  modal('Другие названия и написания',`<form id="alias-form"><p>По одному варианту на строку, до 20 вариантов. Основное название и автор сохраняются. Эти варианты помогают поиску и не объединяют карточки.</p><label>Другие названия<textarea name="titles" rows="5">${esc((Array.isArray(item.attributes.alternative_titles)?item.attributes.alternative_titles:[item.attributes.alternative_titles||'']).join('\n'))}</textarea></label>${item.kind==='book'?`<label>Другие написания имени автора<textarea name="authors" rows="4">${esc((Array.isArray(item.attributes.author_aliases)?item.attributes.author_aliases:[item.attributes.author_aliases||'']).join('\n'))}</textarea></label>`:''}<button class="primary">Сохранить варианты</button></form>`);
  bind('alias-form','submit',async e=>{
    e.preventDefault();const data=formData(e.target);
    const lines=value=>(value||'').split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
    const attributes={...item.attributes,alternative_titles:lines(data.titles)};
    if(item.kind==='book')attributes.author_aliases=lines(data.authors);
    await api('items/'+item.id,{method:'POST',body:{revision:item.revision,attributes}});
    closeModal();await viewItem(item.id);notify('Варианты сохранены');
  });
}
