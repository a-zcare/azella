'use strict';
pages.push(['group-avatar','◉','Фото группы']);
window.workspacePages['group-avatar']=async()=>{
 const version=renderVersion;let data=await api('operations/group-avatar');if(version!==renderVersion)return;
 function draw(){
  $('#page').innerHTML=heading('Фото группы',data.chat_id ? `Настроенная группа ${data.chat_id}` : 'Группа для фото не настроена')+`<section class="panel"><p role="status">${data.writes_enabled?'Изменения разрешены конфигурацией; каждое применение требует подтверждения.':'Изменения фото отключены владельцем.'}</p><p>${esc(data.external_validation)}</p><p>Выбрано: ${esc(data.selected)} · ${esc(data.reason)} · ${esc(data.status.state||'не проверено')}</p><p>Последнее успешное обновление: ${esc(data.status.updated_at||'нет данных')}</p><button id="avatar-recheck">Перепроверить локально</button><button id="avatar-auto">Автоматический календарь</button><button id="avatar-enabled">${data.enabled?'Отключить':'Включить'} планировщик</button><button id="avatar-default" ${data.writes_enabled?'':'disabled'}>Восстановить default</button></section><section class="panel"><h2>Изображения</h2><div class="cards">${data.images.map(i=>`<article><img src="${esc(i.url)}" alt="${esc(i.title)}" loading="lazy" width="160" height="160"><h3>${esc(i.title)}</h3><p>${esc(i.period)}</p><button data-avatar="${esc(i.id)}" ${data.writes_enabled?'':'disabled'}>Применить к группе</button></article>`).join('')}</div><form id="avatar-upload"><label>Добавить JPEG/PNG, 320–4096 px, до 10 MB<input name="image" type="file" accept="image/jpeg,image/png" required></label><button>Загрузить без применения</button></form></section><section class="panel"><h2>Календарь</h2><p>Событие использует ID изображения, start/end в MM-DD либо month/day. Порядок задаёт приоритет. Christmas можно настроить с отдельным загруженным изображением. Часовой пояс Europe/Riga; проверка в 00:05.</p><form id="avatar-schedule"><label>Расписание JSON<textarea name="schedule" rows="12">${esc(JSON.stringify(data.schedule,null,2))}</textarea></label><button>Сохранить без применения</button></form></section><section class="panel"><h2>Последние обновления и ошибки</h2><pre>${esc(JSON.stringify(data.history,null,2))}</pre></section>`;
  async function action(operation,extra={}){
   const controls=[...$('#page').querySelectorAll('button')];controls.forEach(b=>b.disabled=true);
   try{const result=await api('operations/group-avatar',{method:'POST',body:{revision:data.revision,operation,...extra}});if(version!==renderVersion)return;data=result;draw();}
   finally{if(version===renderVersion)draw();}
  }
  bind('avatar-recheck','click',async()=>{const result=await api('operations/group-avatar');if(version===renderVersion){data=result;draw();}});
  bind('avatar-auto','click',async()=>{if(confirm('Сохранить автоматический календарь? Если допуск включён, фото группы может измениться сейчас.'))await action('auto',{confirm_chat_id:data.chat_id});});
  bind('avatar-enabled','click',async()=>{if(confirm('Изменить допуск планировщика? Применение по расписанию требует серверного допуска.'))await action('enabled',{enabled:!data.enabled});});
  bind('avatar-default','click',async()=>{if(confirm('Применить default к настроенной группе?'))await action('default',{confirm_chat_id:data.chat_id});});
  clickAll('[data-avatar]',async b=>{if(confirm('Применить выбранное фото к настроенной группе?'))await action('apply',{name:b.dataset.avatar,confirm_chat_id:data.chat_id});});
  bind('avatar-schedule','submit',async e=>{e.preventDefault();await action('schedule',{schedule:JSON.parse(e.target.elements.schedule.value)});});
  bind('avatar-upload','submit',async e=>{e.preventDefault();const result=await api('operations/group-avatar',{method:'POST',body:new FormData(e.target)});if(version===renderVersion){data=result;draw();}});
 }
 draw();
};
