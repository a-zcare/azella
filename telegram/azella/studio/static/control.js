'use strict';
const controlRole=()=>['admin','group_admin'].includes(user?.role);
const controlStatus={off:'Выключен',blocked:'Заблокирован зависимостью',setup:'Нужна настройка',unverified:'Настроен · ещё не проверен',ok:'Проверка пройдена',error:'Ошибка',running:'Проверяется'};
const controlValue=v=>v===null?'Наследовать':v===true?'Включено':v===false?'Выключено':typeof v==='object'?JSON.stringify(v,null,2):String(v??'—');
function controlField(key,f,value){return `<label>${esc(f.label)}${f.type==='activities'?`<textarea name="setting:${key}" rows="8">${esc(value)}</textarea>`:f.type==='bool'?`<input type="checkbox" name="setting:${key}" ${value?'checked':''}>`:`<input name="setting:${key}" type="${f.type==='int'?'number':'text'}" value="${esc(value)}" ${f.type==='int'?`min="${f.min}" max="${f.max}"`:''} required>`}</label>`;}

async function controlPage(){
  if(!controlRole())throw Error('Нужны права администратора');
  const pageVersion=renderVersion;
  const alive=()=>pageVersion===renderVersion&&Boolean($('#control-summary'));
  const full=user.role==='admin';const scopeKey='azella-control-scope:'+user.id;const remembered=Number(sessionStorage.getItem(scopeKey)||0);let scope=full?(Number.isSafeInteger(remembered)&&remembered<=0?remembered:0):(user.group_scopes||[]).includes(remembered)?remembered:(user.group_scopes||[])[0];
  if(scope===undefined){$('#page').innerHTML=heading('Администрирование групп','Общий администратор должен назначить тебе хотя бы одну группу.');return;}
  let data,observed=null,tab=full?'overview':'groups',dirty=false,initial='',commandDirty=false,commandBefore=null;
  const tabs=full?[['overview','Обзор'],['modules','Модули'],['groups','Бот и группы'],['commands','Команды'],['access','Пользователи'],['connections','Подключения'],['audit','Журнал']]:[['groups','Бот и группы'],['commands','Команды']];
  tabs.push(...universalTabs);
  $('#page').innerHTML=heading('Центр управления','Состояние системы, модули и доступ — без поиска по разным страницам.')+`<nav class="control-tabs" aria-label="Разделы администрирования">${tabs.map(([key,title])=>`<button data-control-tab="${key}">${title}</button>`).join('')}</nav><label class="control-section-picker">Раздел панели<select id="control-section">${tabs.map(([key,title])=>`<option value="${key}">${title}</option>`).join('')}</select></label><div id="control-summary"></div><section id="control-scope" class="panel" hidden><h2>Настройки группы</h2><form id="admin-scope" class="toolbar">${full?'<input name="chat" placeholder="Отрицательный ID группы, например -100…" required inputmode="numeric">':`<select name="chat">${(user.group_scopes||[]).map(id=>`<option value="${id}">${id}</option>`).join('')}</select>`}<button>Открыть группу</button></form><p>Ограничения действуют в этой группе. Глобальные выключения и права Telegram сохраняют приоритет. Личные и фоновые функции настраиваются глобально.</p></section><section id="control-overview"></section><section id="control-modules"></section><section id="control-commands"></section><section id="control-access"></section><section id="control-connections"></section><section id="control-audit"></section><section id="control-universal" hidden></section>`;
  const hasUnsaved=()=>dirty||commandDirty||Boolean(window.universalDirty);
  window.studioHasUnsaved=hasUnsaved;
  window.confirmStudioLeave=()=>!hasUnsaved()||confirm('Есть несохранённые настройки. Уйти и потерять изменения?');
  function clearDirty(){dirty=false;commandDirty=false;window.universalDirty=false;}
  function canDiscard(){return !hasUnsaved()||confirm('Есть несохранённые настройки. Перечитать настройки и потерять изменения?');}
  function collect(){
    const form=$('#module-form'),enabled={},settings={};
    for(const m of data.modules){const input=form.elements['module:'+m.id];if(input&&!input.disabled)enabled[m.id]=scope?(input.value==='inherit'?null:input.value==='on'):input.checked;}
    if(!scope)for(const [key,f] of Object.entries(data.fields)){const input=form.elements['setting:'+key];if(input)settings[key]=f.type==='bool'?input.checked:f.type==='int'?Number(input.value):input.value;}
    return {revision:data.revision,fingerprint:data.fingerprint,enabled,settings};
  }
  function markDirty(){dirty=JSON.stringify(collect())!==initial;$('#admin-dirty').textContent=dirty?'Есть несохранённые изменения':'Настройки загружены';}
  function renderModules(){
    $('#control-modules').innerHTML=`<form id="module-form"><section class="panel"><div class="section-heading"><div><h2>${scope?'Группа '+scope:'Модули'}</h2><small>Состояния ниже относятся к сохранённым настройкам.</small></div><input id="module-search" placeholder="Найти модуль…" aria-label="Найти модуль"></div><div class="module-grid">${data.modules.map(m=>{
      const worker=observed?.workers?.find(w=>(w.name==='publications'?'publishing':w.name)===m.id);
      const status=m.status==='unverified'&&worker?.enabled?(worker.stale?'error':worker.starting?'unverified':worker.age_seconds!==null?'ok':'unverified'):m.status;
      return `<article class="module-card" data-module-card="${m.id}"><div class="module-head"><span class="module-symbol">${esc(m.title[0])}</span>${scope?`<select name="module:${m.id}" aria-label="${esc(m.title)}" ${m.group_configurable?'':'disabled'}><option value="inherit" ${m.override===null?'selected':''}>Наследовать</option><option value="on" ${m.override===true?'selected':''}>Разрешить</option><option value="off" ${m.override===false?'selected':''}>Выключить</option></select>`:`<label class="module-switch"><input type="checkbox" name="module:${m.id}" aria-label="${esc(m.title)}" ${m.enabled?'checked':''}><span></span></label>`}</div><h3>${esc(m.title)}</h3><p>${esc(m.description)}</p><span class="control-state ${status}">${esc(controlStatus[status])}</span>${scope?`<small>Глобально: ${m.inherited?'разрешён':'выключен'} · ${m.override===null?'наследуется':'своё ограничение'}</small>`:''}${m.conditions.length?`<ul class="module-reasons">${m.conditions.map(c=>`<li>${esc(c)}</li>`).join('')}</ul>`:''}${worker?.age_seconds!==null&&worker?.age_seconds!==undefined?`<small>Сигнал обработчика: ${worker.age_seconds} сек. назад</small>`:''}<button type="button" data-configure-module="${m.id}">Настроить</button></article>`;
    }).join('')}</div></section><div class="control-hidden-fields" hidden>${Object.entries(data.fields).map(([key,f])=>controlField(key,f,data.settings[key])).join('')}</div><div class="admin-save"><p id="admin-dirty" role="status">Настройки загружены</p><div class="actions"><button type="button" id="module-reset">Сбросить правки</button><button class="primary" ${data.connected?'':'disabled'}>Проверить изменения</button></div></div></form>`;
    initial=JSON.stringify(collect());dirty=false;
    bind('module-form','change',markDirty);bind('module-form','input',markDirty);
    bind('module-search','input',e=>document.querySelectorAll('[data-module-card]').forEach(c=>c.hidden=!c.textContent.toLocaleLowerCase().includes(e.target.value.toLocaleLowerCase())));
    bind('module-reset','click',async()=>{if(canDiscard()){clearDirty();await load();}});
    bind('module-form','submit',async e=>{e.preventDefault();await reviewModules();});
    clickAll('[data-configure-module]',button=>{
      const m=data.modules.find(m=>m.id===button.dataset.configureModule);
      if(m.id==='commands')return showTab('commands');
      const fields=!scope?m.fields.filter(key=>data.fields[key]):[];
      modal('Настройки · '+m.title,`<p>${esc(m.description)}</p>${m.conditions.map(c=>`<div class="notice">${esc(c)}</div>`).join('')}${m.dependencies.length?`<p>Зависимости: ${m.dependencies.map(id=>esc(data.modules.find(m=>m.id===id)?.title||id)).join(', ')}</p>`:''}<form id="module-dialog">${fields.map(key=>{const f=data.fields[key],input=$('#module-form').elements['setting:'+key];return controlField(key,f,f.type==='bool'?input.checked:input.value);}).join('')}${fields.length?'<button class="primary">Добавить к изменениям</button>':`<p>${scope?'Параметры личных и фоновых функций меняет общий администратор.':'Дополнительные ключи и параметры запуска задаются на сервере. Проверку подключения можно запустить в разделе «Подключения».'}</p>`}</form>`);
      bind('module-dialog','submit',async e=>{e.preventDefault();for(const key of fields){const original=$('#module-form').elements['setting:'+key],input=e.target.elements['setting:'+key];if(data.fields[key].type==='bool')original.checked=input.checked;else original.value=input.value;}closeModal();markDirty();notify('Параметры добавлены. Проверь изменения перед сохранением.');});
    });
  }
  async function reviewModules(){
    const result=await api('modules/preview?scope='+scope,{method:'POST',body:collect()});
    modal('Проверь изменения',`<p>Область: ${scope?'группа '+scope:'весь бот и Studio'}. Применение не запускает выключенные на сервере обработчики.</p><div class="control-diff">${result.changes.map(c=>`<article><strong>${esc(c.label)}</strong><div class="columns"><div><small>Было</small><pre>${esc(controlValue(c.before))}</pre></div><div><small>Станет</small><pre>${esc(controlValue(c.after))}</pre></div></div></article>`).join('')}</div><p>Предпросмотр действует 5 минут. После чужих изменений понадобится новая проверка.</p><button id="module-apply" class="primary">Применить изменения</button>`);
    bind('module-apply','click',async()=>{const button=$('#module-apply');button.disabled=true;try{await api('modules/apply?scope='+scope,{method:'POST',body:{token:result.token}});clearDirty();closeModal();await load();$('#admin-dirty').textContent='Сохранено. Настройки применяются к следующим действиям.';notify('Настройки сохранены');}finally{if(button.isConnected)button.disabled=false;}});
  }
  function overviewMarkup(){
    if(!observed)return empty('Обзор доступен общему администратору.');
    const backup=observed.backup;
    return `<div class="stats">${[[observed.module_count??data.modules.filter(m=>m.effective).length,'Разрешённых модулей'],[observed.late,'Задержанных отправок'],[observed.conflicts,'Конфликтов каталога'],[(observed.disk_free/1024**3).toFixed(1)+' ГБ','Свободно на диске']].map(([n,label])=>`<article class="stat"><small>${label}</small><strong>${n}</strong></article>`).join('')}</div><div class="columns"><section class="panel"><h2>Требует внимания</h2>${observed.alerts.map(a=>`<div class="notice">${esc(a)}</div>`).join('')||'<p>По локальным проверкам новых предупреждений нет.</p>'}<p>Проверено: ${date(observed.checked_at)}</p><a href="#operations">Открыть очереди и конфликты →</a></section><section class="panel"><h2>Резервная копия</h2>${backup?`<p>${backup.verified?'Контрольные суммы проверены':'Целостность не подтверждена'} · ${esc(backup.status)}</p><p>${date(backup.created_at)}</p>`:'<p>Свежая копия не подтверждена.</p>'}<p>Копия вне сервера: не подтверждена.<br>Пробное восстановление реальных данных: не подтверждено.</p><a href="#operations">Управление резервными копиями →</a></section></div><section class="panel"><h2>Фоновые обработчики</h2><div class="control-worker-grid">${observed.workers.map(w=>`<article><strong>${esc(data.modules.find(m=>m.id===(w.name==='publications'?'publishing':w.name))?.title||w.name)}</strong><span class="control-state ${!w.enabled?'off':w.starting?'unverified':w.stale?'error':'ok'}">${!w.enabled?'Приостановлен':w.stale?'Нет свежего сигнала':w.age_seconds===null?'Ожидается первый сигнал':'Работает'}</span><small>${w.age_seconds===null?'Сигнала пока нет':w.age_seconds+' сек. назад'}</small></article>`).join('')}</div></section><section class="panel"><h2>Очередь публикаций</h2>${observed.queue.map(q=>`<p>${esc(statuses[q.status]||q.status)}: ${q.count} · самая ранняя ${date(q.oldest)}</p>`).join('')||empty('Очередь пуста.')}<a href="#planner">Открыть планировщик →</a></section>`;
  }
  function drawOverview(){
    $('#control-overview').innerHTML='<div class="actions"><button id="control-refresh">Обновить локальное состояние</button></div>'+overviewMarkup()+`<section class="panel"><h2>Последние ошибки и неподтверждённые операции</h2>${(observed?.errors||[]).map(e=>`<p>${date(e.created_at)} · ${esc(e.action)}</p>`).join('')||'<p>В журнале нет недавних событий ошибок. Это не заменяет проверку подключений.</p>'}</section>`;
    bind('control-refresh','click',async()=>{observed=await api('control/overview');drawOverview();});
  }
  async function connections(){
    $('#control-connections').innerHTML=`<section class="panel"><h2>Проверки подключений</h2><p>Обычные проверки читают состояние и метаданные. Они не публикуют сообщения и не меняют каталог. Для генерации нужен отдельный явный запуск.</p><div class="actions"><button data-probe="telegram">Проверить Telegram</button><button data-probe="gemini">Проверить Gemini без генерации</button><button data-probe="sync">Диагностика синхронизации</button><button id="probe-paid">Пробный ответ Gemini</button></div><div id="probe-result" role="status"></div></section><section class="panel"><h2>Последние результаты</h2>${(observed?.diagnostics||[]).map(r=>`<div class="settings-row"><div><strong>${esc(r.kind)}</strong><small>${date(r.created_at)}</small><p>${esc(r.result.message||'Проверка ещё не завершена')}</p></div><span class="control-state ${esc(r.result.status)}">${esc(controlStatus[r.result.status]||r.result.status)}</span></div>`).join('')||empty('Подключения ещё не проверялись.')}</section>`;
    async function run(kind,consent=false){const buttons=document.querySelectorAll('#control-connections button');buttons.forEach(b=>b.disabled=true);$('#probe-result').textContent='Проверяем…';try{const value=await api('control/diagnostics',{method:'POST',body:{kind,consent,request_key:crypto.randomUUID()}});$('#probe-result').innerHTML=`<div class="notice"><strong>${esc(controlStatus[value.status]||value.status)}</strong><p>${esc(value.message)}</p></div>`;observed=await api('control/overview');}finally{buttons.forEach(b=>b.disabled=false);}}
    clickAll('[data-probe]',b=>run(b.dataset.probe));
    bind('probe-paid','click',()=>{modal('Пробный запрос к Gemini','<p>Этот запрос вызывает генерацию у провайдера и использует общие AI-квоты и бюджет владельца. Передаётся только короткая тестовая фраза.</p><form id="paid-probe"><label><input type="checkbox" name="consent" required> Разрешаю пробную генерацию с возможным списанием</label><button class="primary">Выполнить пробный запрос</button></form>');bind('paid-probe','submit',async e=>{e.preventDefault();if(!e.target.elements.consent.checked)return;closeModal();await run('gemini_generate',true);});});
  }
  async function access(){
    if($('#control-access').dataset.loaded)return;
    $('#control-access').dataset.loaded='true';
    $('#control-access').innerHTML='<section class="panel"><h2>Новая учётная запись</h2><form id="control-new-user"><div class="split-form"><label>Логин<input name="username" maxlength="80" required></label><label>Пароль<input name="password" type="password" minlength="12" maxlength="256" autocomplete="new-password" required></label><label>Роль<select name="role"><option value="viewer">Просмотр</option><option value="editor">Редактор</option><option value="group_admin">Администратор группы</option><option value="admin">Общий администратор</option></select></label><label>ID назначенных групп через запятую<input name="groups" placeholder="-100…"></label></div><button>Создать</button></form></section>';
    await accountControls();
    const sessions=await api('control/access');
    $('#control-access').insertAdjacentHTML('beforeend',`<section class="panel"><h2>Активные сессии</h2><p>Здесь нет cookies, паролей или токенов. Старые сессии могут не иметь даты создания.</p>${sessions.sessions.map(s=>`<div class="settings-row"><div><strong>${esc(s.username)}${s.current?' · эта сессия':''}</strong><small>Вход: ${date(s.created_at)} · действует до ${date(s.expires_at)}</small></div><button data-session="${s.id}">Завершить</button></div>`).join('')||empty('Активных сессий нет.')}</section>`);
    clickAll('[data-session]',async b=>{const entry=sessions.sessions.find(s=>s.id===Number(b.dataset.session));await api('control/sessions/'+entry.id,{method:'POST',body:{}});if(entry.current)showLogin();else{delete $('#control-access').dataset.loaded;await access();}});
    bind('control-new-user','submit',async e=>{e.preventDefault();const d=formData(e.target),groups=d.groups.trim()?d.groups.split(/[\s,;]+/).filter(Boolean).map(Number):[];await api('users',{method:'POST',body:{username:d.username,password:d.password,role:d.role,group_scopes:groups}});delete $('#control-access').dataset.loaded;await access();notify('Учётная запись создана');});
  }
  async function audit(offset=0){const result=await api('control/audit?offset='+offset);$('#control-audit').innerHTML=`<section class="panel"><h2>Журнал Studio</h2>${result.rows.map(r=>`<details class="source-entry"><summary>${date(r.created_at)} · ${esc(r.username||'Система')} · ${esc(r.action)}</summary><pre>${esc(JSON.stringify(r.details,null,2))}</pre></details>`).join('')||empty('Событий пока нет.')}<div class="actions">${offset?'<button id="audit-prev">← Назад</button>':''}${result.has_more?'<button id="audit-next">Далее →</button>':''}</div></section><section class="panel"><h2>Изменения модулей · ${scope||'глобально'}</h2>${data.history.map(h=>`<details class="source-entry"><summary>${date(h.created_at)} · ${esc(h.actor)}</summary><pre>${esc(JSON.stringify(JSON.parse(h.details),null,2))}</pre></details>`).join('')||empty('Настройки ещё не менялись.')}</section>`;bind('audit-prev','click',()=>audit(Math.max(0,offset-50)));bind('audit-next','click',()=>audit(offset+50));}
  async function showTab(key){
    if(!tabs.some(t=>t[0]===key))return;
    if(key==='modules'&&scope&&full){if(!canDiscard())return;scope=0;clearDirty();await load();}
    tab=key;$('#control-section').value=key;
    document.querySelectorAll('[data-control-tab]').forEach(b=>{b.classList.toggle('active',b.dataset.controlTab===key);b.setAttribute('aria-pressed',String(b.dataset.controlTab===key));});
    for(const section of ['overview','modules','commands','access','connections','audit'])$('#control-'+section).hidden=section!==key&&!(key==='groups'&&section==='modules'&&scope<0);
    $('#control-scope').hidden=key!=='groups'&&!(key==='commands'&&!full);
    const universal=universalTabs.some(t=>t[0]===key);$('#control-universal').hidden=!universal;
    if(universal){$('#control-scope').hidden=true;$('#control-summary').innerHTML='';await universalControls(key,scope,full,async next=>{if(!canDiscard())return false;scope=next;sessionStorage.setItem(scopeKey,String(scope));clearDirty();await load();return true;});return;}
    if(key==='overview')drawOverview();
    if(key==='connections')await connections();
    if(key==='access')await access();
    if(key==='audit')await audit();
    if(key==='commands'){if(!$('#control-commands').dataset.loaded)await commandControls();}
    if(!alive())return;
    if(key==='groups'&&scope===0)$('#control-summary').innerHTML='<div class="notice">Укажи ID группы. После открытия появятся её ограничения и наследование.</div>';else $('#control-summary').innerHTML=`<p class="muted">${scope?'Область: группа '+scope:'Область: весь бот и Studio'}</p>`;
  }
  async function commandControls(){
    const requestedScope=scope;const c=await api('commands?scope='+scope);
    if(!alive()||scope!==requestedScope)return;commandBefore=c;
    $('#control-commands').dataset.loaded='true';
    $('#control-commands').innerHTML=`<section class="panel"><h2>Команды бота · ${scope?'группа '+scope:'глобально'}</h2><p>«Доступна» управляет выполнением команды. «В меню» — отображением в Telegram. Существующие права административных действий сохраняются. У владельца доступны все команды, включая алиасы; полный каталог — <code>/commands</code>. В одном меню Telegram помещается до 100 команд.</p><div class="notice">${!c.customization_enabled?'Модуль управления командами выключен: используются стандартные наборы. ':''}${c.pending?'Настройки ещё не подтверждены ботом. После запуска он обновит меню примерно в течение минуты.':'Бот подтвердил применение меню.'}${c.runtime.status==='error'?' Последнее обновление завершилось ошибкой; обработчик попробует снова.':''}</div><form id="commands-form"><div class="toolbar"><input id="command-search" placeholder="Найти команду…" aria-label="Найти команду"><select id="command-view"><option value="users">Обычные пользователи</option><option value="admins">Администраторы</option><option value="owner">Владелец · всё</option></select><select id="command-profile" aria-label="Профиль меню">${c.profiles.filter(p=>p!=='admins').map(p=>`<option value="${p}">${({default:'Общее меню бота',private:'Личные чаты',groups:'Группы'})[p]}</option>`).join('')}</select></div><div id="command-rows" class="command-rows"></div><div class="admin-save"><p id="commands-dirty">Настройки загружены</p><div class="actions">${scope?'<button type="button" id="commands-inherit">Наследовать глобальные настройки</button>':''}<button class="primary">Проверить изменения команд</button></div></div></form></section>`;
    $('#control-commands').insertAdjacentHTML('beforeend',`<section class="panel"><h2>История команд</h2>${c.history.map(h=>`<details class="source-entry"><summary>${date(new Date(h.created*1000))} · ${esc(h.actor)}</summary><pre>${esc(JSON.stringify(JSON.parse(h.document),null,2))}</pre></details>`).join('')||empty('Команды ещё не менялись.')}</section>`);
    const working=structuredClone(c.document);let inherit=false;
    const initialCommand=JSON.stringify(working);
    function changed(){commandDirty=inherit?Object.keys(c.override).length>0:JSON.stringify(working)!==initialCommand;$('#commands-dirty').textContent=commandDirty?'Есть несохранённые команды':'Настройки загружены';}
    function draw(){
      const audience=$('#command-view').value;const profile=audience==='admins'?'admins':$('#command-profile').value;$('#command-profile').hidden=audience!=='users';
      const allowedKey=audience==='admins'?'allowed_admins':'allowed_users',filter=$('#command-search').value.toLocaleLowerCase();
      const entries=c.catalog.filter(row=>(audience==='owner'||row.audience!=='owner'&&(audience==='admins'||row.audience==='users'))&&('/'+row.name+' '+row.description).toLocaleLowerCase().includes(filter));
      $('#command-rows').innerHTML=entries.map(row=>{const locked=audience==='owner'||scope&&!c.global_document[allowedKey].includes(row.name);return `<article class="command-row"><div><strong>/${esc(row.name)}</strong><small>${esc(row.description)}${row.audience==='owner'?' · только владелец':''}</small></div><label><input type="checkbox" data-command-allowed="${row.name}" ${audience==='owner'||working[allowedKey].includes(row.name)?'checked':''} ${locked?'disabled':''}> Доступна</label>${audience==='owner'?'<small>Полный список: /commands</small>':`<label><input type="checkbox" data-command-menu="${row.name}" ${working.menus[profile]?.includes(row.name)?'checked':''} ${locked||!working[allowedKey].includes(row.name)?'disabled':''}> В меню</label>`}</article>`;}).join('')||empty('Совпадений нет.');
      document.querySelectorAll('[data-command-allowed]').forEach(box=>box.onchange=()=>{inherit=false;const name=box.dataset.commandAllowed;if(box.checked)working[allowedKey].push(name);else{working[allowedKey]=working[allowedKey].filter(n=>n!==name);for(const key of audience==='admins'?['admins']:['default','private','groups'])working.menus[key]=working.menus[key].filter(n=>n!==name);}changed();draw();});
      document.querySelectorAll('[data-command-menu]').forEach(box=>box.onchange=()=>{inherit=false;const name=box.dataset.commandMenu;if(box.checked){if(working.menus[profile].length>=100){box.checked=false;notify('В одном меню не больше 100 команд.');return;}working.menus[profile].push(name);}else working.menus[profile]=working.menus[profile].filter(n=>n!==name);changed();});
    }
    bind('command-search','input',draw);bind('command-view','change',draw);bind('command-profile','change',draw);
    bind('commands-inherit','click',()=>{inherit=true;Object.assign(working,structuredClone(c.global_document));changed();draw();});
    bind('commands-form','submit',async e=>{e.preventDefault();const document=inherit?{}:{allowed_users:working.allowed_users,allowed_admins:working.allowed_admins,menus:Object.fromEntries(c.profiles.map(p=>[p,working.menus[p]]))};const result=await api('commands/preview?scope='+scope,{method:'POST',body:{revision:c.revision,fingerprint:c.fingerprint,document}});modal('Проверь команды','<p>Доступ владельца остаётся полным. Telegram-меню обновляет запущенный бот; ограничения команд читаются при следующем запросе.</p>'+result.changes.map(v=>`<details open><summary>${esc(v.field)}</summary><pre>${esc(JSON.stringify(v,null,2))}</pre></details>`).join('')+'<button id="commands-apply" class="primary">Применить команды</button>');bind('commands-apply','click',async()=>{const button=$('#commands-apply');button.disabled=true;try{await api('commands/apply?scope='+scope,{method:'POST',body:{token:result.token}});commandDirty=false;closeModal();await commandControls();notify('Команды сохранены. Ожидается подтверждение меню от бота.');}finally{if(button.isConnected)button.disabled=false;}});});
    draw();
  }
  async function load(){
    const version=renderVersion;
    const result=await Promise.all([api('modules?scope='+scope),full?api('control/overview'):Promise.resolve(null)]);
    if(version!==renderVersion||!$('#control-modules'))return;
    [data,observed]=result;renderModules();delete $('#control-commands').dataset.loaded;$('#control-commands').innerHTML='';commandDirty=false;await showTab(tab);
  }
  clickAll('[data-control-tab]',b=>showTab(b.dataset.controlTab));
  bind('control-section','change',e=>showTab(e.target.value));
  bind('admin-scope','submit',async e=>{e.preventDefault();const next=Number(formData(e.target).chat);if(!Number.isSafeInteger(next)||next>=0)throw Error('Укажи отрицательный ID группы');if(!canDiscard())return;scope=next;sessionStorage.setItem(scopeKey,String(scope));clearDirty();await load();});
  await load();
}


const controlPreviousViewItem=viewItem;
viewItem=async function(id){
  await controlPreviousViewItem(id);
  const body=$('#modal-body');if(!$('#modal').open||!body||body.dataset.itemId!==String(id))return;
  body.insertAdjacentHTML('beforeend','<section class="panel"><h3>Возможные совпадения</h3><p>Сравнение помогает проверить год, автора и варианты названия. Само по себе оно ничего не удаляет.</p><button id="item-matches">Найти похожие карточки</button></section>');
  bind('item-matches','click',async()=>{
    const result=await api('items/'+id+'/matches');closeModal();
    modal('Возможные совпадения · '+result.item.title,result.candidates.length?result.candidates.map((c,index)=>`<article class="panel"><h3>${esc(c.title)}</h3><p>${esc(c.explanation)}</p>${c.reviewed?'<span class="badge">Проверено: оставлены обе</span>':''}<button data-match-compare="${index}">Сравнить рядом</button></article>`).join(''):empty(result.item.kind==='recipe'?'Рецепты с одинаковым названием допускаются и не считаются копиями.':'Подходящих совпадений по текущим правилам нет.'));
    clickAll('[data-match-compare]',b=>{const c=result.candidates[Number(b.dataset.matchCompare)];return contentCompare(result.item.id,c.id,c.explanation);});
  });
};
const controlPreviousCompare=contentCompare;
contentCompare=async function(first,second,explanation=''){
  const value=await controlPreviousCompare(first,second);if(!value||!$('#modal').open)return;
  const notice=$('#modal-body .notice');if(notice)notice.textContent=(explanation?explanation+' ':'')+'По умолчанию обе карточки сохраняются. Решение «Оставить обе» не меняет тексты, ID, избранное или фотографии. Издание, перевод, том и расширенное название проверяются вручную.';
  const archive=$('#duplicate-preview');if(archive){archive.textContent='Дополнить основную и проверить архивирование второй';archive.classList.remove('primary');archive.hidden=!can('library');}
  if(can('library')){
    $('#modal-body').insertAdjacentHTML('beforeend','<button id="duplicates-keep" class="primary">Оставить обе карточки</button>');
    bind('duplicates-keep','click',async()=>{await api('content/duplicate-decisions',{method:'POST',body:{first:value.first.id,second:value.second.id,first_revision:value.first.revision,second_revision:value.second.revision}});closeModal();notify('Обе карточки сохранены. Решение записано для этих версий.');});
  }
};
