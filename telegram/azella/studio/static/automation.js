'use strict';

const beforeAlbumForm=postForm;
postForm=function(item=null){
  beforeAlbumForm(item);
  const form=$('#post-form'),body=form.elements.body,channel=form.elements.channel;
  const section=document.createElement('section');section.className='panel';
  section.innerHTML='<h3>Фотоальбом Telegram</h3><p>Выбери 1–10 фото. Порядок можно менять стрелками. Общая подпись — до 1000 символов, до 30 МБ суммарно.</p><div class="album-picker"></div><small class="album-count"></small>';
  form.querySelector('button.primary').before(section);
  function update(){
    const enabled=channel.value==='telegram';section.hidden=!enabled;
    section.querySelectorAll('input').forEach(box=>box.disabled=!enabled);
    const count=enabled?section.querySelectorAll('input:checked').length:0;
    section.querySelector('.album-count').textContent='Выбрано фото: '+count;
    body.maxLength=count||form.elements.media_id?.value?1000:4000;
    body.setCustomValidity(count>10?'Выбери до 10 фотографий':'');
  }
  channel.addEventListener('change',update);
  form.elements.media_id?.addEventListener('change',update);
  const load=async()=>{
    const photos=(item?.media||await api('media')).filter(m=>['image/jpeg','image/png','image/webp'].includes(m.mime)).sort((a,b)=>a.id-b.id);
    if(!form.isConnected)return;
    section.querySelector('.album-picker').innerHTML=photos.length?photos.map(m=>`<div class="album-choice"><label><input type="checkbox" name="album_media" value="${m.id}"><img src="/api/media/${m.id}?width=320" loading="lazy" alt="${esc(m.filename)}"><span>${esc(m.filename)}</span></label><button type="button" data-album-up aria-label="Фото выше">↑</button><button type="button" data-album-down aria-label="Фото ниже">↓</button></div>`).join(''):'<p>Добавь фотографии через раздел «Медиа» или карточку записи.</p>';
    section.querySelectorAll('input').forEach(box=>box.onchange=update);
    section.querySelectorAll('[data-album-up]').forEach(button=>button.onclick=()=>{const row=button.parentElement;if(row.previousElementSibling)row.parentElement.insertBefore(row,row.previousElementSibling);});
    section.querySelectorAll('[data-album-down]').forEach(button=>button.onclick=()=>{const row=button.parentElement;if(row.nextElementSibling)row.parentElement.insertBefore(row.nextElementSibling,row);});
    update();
  };
  load().catch(error=>notify(error.message));update();
};

// Add weekly wall-clock settings to the existing rubric form without duplicating its controls.
const beforeRecurrenceModal=modal;
modal=function(title,body){
  beforeRecurrenceModal(title,body);
  const form=$('#series-form');if(!form)return;
  form.insertAdjacentHTML('afterbegin',`<label>Повторение<select name="recurrence"><option value="interval">Через указанное число дней</option><option value="weekly">По дням недели</option></select></label><section id="weekly-schedule" hidden><div class="weekday-options">${['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].map((day,i)=>`<label><input name="weekday" type="checkbox" value="${i}">${day}</label>`).join('')}</div><label>Местное время<input name="weekly_time" type="time" value="09:00"></label><label>Часовой пояс<input name="weekly_timezone" value="Europe/Riga" list="weekly-zones"></label><datalist id="weekly-zones"><option value="Europe/Riga"><option value="Europe/London"><option value="Europe/Berlin"><option value="UTC"></datalist><p>Время сохраняется при переводе часов. Несуществующее весеннее время переносится вперёд; повторяющееся осеннее срабатывает один раз.</p></section>`);
  form.elements.recurrence.onchange=()=>{
    const weekly=form.elements.recurrence.value==='weekly';$('#weekly-schedule').hidden=!weekly;
    form.elements.next_at.required=!weekly;form.elements.next_at.parentElement.hidden=weekly;
    form.elements.interval_days.required=!weekly;form.elements.interval_days.parentElement.hidden=weekly;
  };
};

let monitorTimer;
const beforeSourcesPage=window.workspacePages.sources;
window.workspacePages.sources=async()=>{
  clearTimeout(monitorTimer);await beforeSourcesPage();
  if(!can('library'))return;
  const sourceTargets=await api('transfers/libraries');
  const sourceTargetLabel=x=>x.kind==='personal'?'Личная':x.kind==='global'?'Общая':'Группа '+x.group_id;
  $('#page').insertAdjacentHTML('beforeend',`<section class="panel"><h2>Автоматическая проверка источников</h2><p>Новые записи появляются в сохранённом предпросмотре. Добавление в библиотеку и публикация требуют твоего действия.</p><form id="monitor-create"><div class="split-form"><label>Название<input name="name" maxlength="100" required></label><label>Интервал · минуты<input name="interval_minutes" type="number" min="15" max="10080" value="60" required></label><label class="full">HTTPS ссылка<input name="url" type="url" required></label><label>Тип записей<select name="kind">${typeOptions('article')}</select></label><label>Целевая библиотека<select name="target_index">${sourceTargets.map((x,i)=>`<option value="${i}">${esc(sourceTargetLabel(x))}</option>`).join('')}</select></label><label>Дубликаты<select name="duplicate_policy"><option value="skip">Пропускать точные совпадения</option><option value="review">Оставлять для ручной сверки</option></select></label><label>Ошибки<select name="error_policy"><option value="retry">Повторять по расписанию</option><option value="pause">Приостановить источник</option></select></label><label><input name="metadata_enrichment" type="checkbox"> Дополнить метаданные из разрешённых страниц статей/мест/рецептов (до 5 новых за проверку)</label></div><p>Для общей библиотеки с обычной политикой доступен прежний предпросмотр в истории источника. Другие библиотеки и расширенные политики создают предпросмотры в разделе «Перенос записей». Добавление и публикация требуют проверки. Структурированные метаданные не используют AI; включение разрешает сетевые запросы к страницам источников. Существующие сведения сохраняются.</p><button class="primary">Включить проверку</button></form></section><section id="monitored-sources" class="panel"></section>`);
  bind('monitor-create','submit',async event=>{event.preventDefault();await api('sources',{method:'POST',body:(()=>{const payload={...formData(event.target),target:sourceTargets[Number(event.target.elements.target_index.value)],moderation:true,metadata_enrichment:event.target.elements.metadata_enrichment.checked,operation:'create'};if(payload.target.kind==='global'&&payload.duplicate_policy==='skip'&&payload.error_policy==='retry'&&!payload.metadata_enrichment)delete payload.target;return payload;})()});event.target.reset();await refresh();});
  async function refresh(){
    clearTimeout(monitorTimer);const panel=$('#monitored-sources');if(!panel)return;
    const rows=await api('sources');if(!panel.isConnected)return;
    const snapshot=JSON.stringify(rows);
    if(panel.dataset.snapshot===snapshot){if(location.hash==='#sources')monitorTimer=setTimeout(()=>refresh().catch(error=>notify(error.message)),15000);return;}
    panel.dataset.snapshot=snapshot;
    const opened=new Set([...panel.querySelectorAll('details[open]')].map(details=>details.dataset.sourceHistory));
    panel.innerHTML='<h2>Мои источники</h2>'+rows.map(source=>`<article class="source-entry"><h3>${esc(source.name)}</h3><p>${esc(source.url)}</p><p>Цель: ${esc(sourceTargetLabel(source.target||{kind:'global'}))} · дубликаты: ${esc(source.duplicate_policy||'skip')} · ошибки: ${esc(source.error_policy||'retry')}</p><small>${source.enabled?'Включён':'Приостановлен'} · каждые ${source.interval_minutes} мин. · следующая проверка ${date(source.next_at)}${source.processing?' · Проверяется':''}</small><div class="actions"><button data-monitor-toggle="${source.id}" data-enabled="${!source.enabled}">${source.enabled?'Приостановить':'Включить'}</button><button data-monitor-check="${source.id}" ${source.enabled?'':'disabled'}>Проверить сейчас</button><button data-monitor-reset="${source.id}" ${source.enabled?'':'disabled'}>Предложить всё заново</button></div><details data-source-history="${source.id}" ${opened.has(String(source.id))?'open':''}><summary>История проверок</summary>${(source.runs||[]).map(run=>`<p>${date(run.created_at)} · ${esc(run.note)} ${run.transfer_tokens?.length?'<a href="#transfers">Открыть предпросмотры целевой библиотеки</a>':''} ${run.import_id?`<button data-monitor-preview="${esc(run.import_id)}">Открыть предпросмотр</button>`:''}</p>`).join('')||'<p>Первая проверка ожидает запуска.</p>'}</details></article>`).join('')||empty('Добавь первый источник.');
    clickAll('[data-monitor-toggle]',async b=>{await api('sources',{method:'POST',body:{id:Number(b.dataset.monitorToggle),operation:'toggle',enabled:b.dataset.enabled==='true'}});await refresh();});
    clickAll('[data-monitor-check]',async b=>{await api('sources',{method:'POST',body:{id:Number(b.dataset.monitorCheck),operation:'check'}});await refresh();});
    clickAll('[data-monitor-reset]',async b=>{await api('sources',{method:'POST',body:{id:Number(b.dataset.monitorReset),operation:'reset'}});await refresh();});
    clickAll('[data-monitor-preview]',async b=>{await sourcePreview(b.dataset.monitorPreview);});
    if(location.hash==='#sources')monitorTimer=setTimeout(()=>refresh().catch(error=>notify(error.message)),15000);
  }
  await refresh();
};
async function sourcePreview(id){
  const version=renderVersion;
  const result=await api('import/saved/'+encodeURIComponent(id));
  if(version!==renderVersion||location.hash!=='#sources')return;
  modal('Предпросмотр источника',`<p id="source-preview-status">Статус: ${result.status==='committed'?'Уже сохранён':'Ожидает проверки'}. Всего строк: ${result.report.length}.</p><div class="batch-preview">${result.report.slice(0,200).map(row=>`<p>${esc(row.item?.title||'—')} · ${esc(row.status==='ready'?'Добавить':row.status==='duplicate'?'Дубликат':row.error)}</p>`).join('')}</div><p>Показаны первые 200 строк.</p><button id="source-report-download">Полный отчёт JSON</button><button id="monitor-import-commit" class="primary" ${result.status==='preview'&&result.report.some(row=>row.status==='ready')?'':'disabled'}>Добавить новые записи</button>`);
  bind('source-report-download','click',()=>{const url=URL.createObjectURL(new Blob([JSON.stringify(result.report,null,2)],{type:'application/json'}));const link=document.createElement('a');link.href=url;link.download='azella-source-report.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
  bind('monitor-import-commit','click',async()=>{const button=$('#monitor-import-commit');button.disabled=true;try{const saved=await api('import/commit',{method:'POST',body:{id}});if($('#source-preview-status'))$('#source-preview-status').textContent='Статус: Уже сохранён. Всего строк: '+result.report.length+'.';notify('Сохранено: '+saved.count);}catch(error){button.disabled=false;throw error;}});
}
