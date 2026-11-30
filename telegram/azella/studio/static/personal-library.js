'use strict';
pages.push(['private-library','◇','Личная библиотека']);
window.workspacePages['private-library']=privateLibraryPage;
$('#nav').innerHTML=pages.map(([key,icon,name])=>`<a href="#${key}" data-page="${key}"><span>${icon}</span>${name}</a>`).join('');
async function privateLibraryPage(){
  if(!user.telegram_id){$('#page').innerHTML=heading('Личная библиотека','Сначала свяжи Telegram в настройках профиля.');return;}
  let offset=0,rows=[],loadSequence=0;
  $('#page').innerHTML=heading('Личная библиотека','Только твои записи. Общий и групповые каталоги открываются отдельно.', '<button id="private-new" class="primary">＋ Запись</button><button id="private-batch-new">＋ Добавить списком</button><button id="private-bulk-edit">Изменить выбранные</button><button id="private-bulk-trash">В корзину выбранные</button><button id="private-bulk-duplicate">Копировать выбранные</button><button id="private-bulk-restore">Восстановить выбранные</button><button id="private-select-page">Выбрать страницу</button><button id="private-clear-selection">Снять выбор</button><button id="private-import">CSV / JSON импорт</button><button id="private-jobs">Задания импорта</button><button id="private-storage">Изображения и место</button><a href="/api/personal-library/export" download>JSON экспорт</a><a href="/api/personal-library/export.csv" download>CSV экспорт</a>')+'<form id="private-search" class="toolbar"><input name="q" placeholder="Название или описание"><select name="category"><option value="">Все типы</option>'+typeOptions()+'</select><select name="state"><option value="">Активные записи</option><option value="all">Все состояния</option><option value="draft">Черновики</option><option value="pending_review">На проверке</option><option value="approved">Одобрены</option><option value="published">Опубликованы</option><option value="archived">Архив</option></select><input name="year" type="number" min="1800" max="2200" placeholder="Год"><input name="tag" maxlength="200" placeholder="Тег"><input name="source" maxlength="200" placeholder="Источник"><label><input type="checkbox" name="trash" value="true">Корзина · 30 дней</label><button>Найти</button></form><div id="private-count" aria-live="polite"></div><div id="private-cards" class="grid"></div><div class="actions"><button id="private-prev">Назад</button><button id="private-next">Далее</button></div>';
  async function load(){const generation=renderVersion,sequence=++loadSequence;const p=new URLSearchParams(formData($('#private-search')));for(const key of ['year','tag','source','state'])if(!p.get(key))p.delete(key);p.set('offset',offset);const data=await api('personal-library?'+p);if(generation!==renderVersion||sequence!==loadSequence)return;rows=data.rows;$('#private-bulk-trash').disabled=$('#private-search [name=trash]').checked;$('#private-bulk-duplicate').disabled=$('#private-search [name=trash]').checked;$('#private-bulk-edit').disabled=$('#private-search [name=trash]').checked;$('#private-bulk-restore').disabled=!$('#private-search [name=trash]').checked;$('#private-count').textContent='Найдено записей: '+Number(data.total||0);$('#private-prev').disabled=!offset;$('#private-next').disabled=!data.has_more;$('#private-cards').innerHTML=rows.map(r=>`<article class="card">${r.images?.length?`<div class="card-art"><img src="${esc(r.images[0].url)}" alt="" loading="lazy"></div>`:''}<div class="card-body"><label><input type="checkbox" data-private-select="${r.id}" > Выбрать</label><span class="badge">${esc(names[r.category]||r.category)}</span><span class="badge">${esc(r.state||'draft')}</span><h3>${esc(r.title)}</h3><p>${esc(r.payload.description||'')}</p><button data-private-open="${r.id}">Открыть</button></div></article>`).join('')||empty('Здесь пока пусто.');clickAll('[data-private-open]',b=>open(Number(b.dataset.privateOpen)));}
  const fields={movie:['year','genres','source'],series:['year','genres','source'],anime:['year','genres','source'],book:['author','year','genres'],article:['source'],recipe:['ingredients_text','steps','source'],place:['country','city','address','source']};
  const labels={year:'Год',genres:'Жанры',source:'Источник',author:'Автор',ingredients_text:'Ингредиенты',steps:'Приготовление',country:'Страна',city:'Город',address:'Адрес'};
  function edit(row){
    const payload=row?.payload||{};
    modal(row?'Изменить личную запись':'Новая личная запись',`<form id="private-edit"><label>Тип<select name="category" ${row?'disabled':''}>${typeOptions(row?.category||'movie')}</select></label><label>Название<input name="title" required maxlength="300" value="${esc(payload.title||'')}"></label><label>Короткое описание<textarea name="description" maxlength="10000">${esc(payload.description||'')}</textarea></label><label>Теги<input name="tags" value="${esc(Array.isArray(payload.tags)?payload.tags.join(', '):payload.tags||'')}"></label><div id="private-fields"></div><button class="primary">Сохранить</button></form>`);
    function draw(){const category=row?.category||$('#private-edit [name=category]').value;$('#private-fields').innerHTML=(fields[category]||[]).map(k=>`<label>${labels[k]}<input name="${k}" value="${esc(payload[k]||'')}" ${(k==='year'&&['movie','series','anime'].includes(category))||(k==='author'&&category==='book')?'required':''} maxlength="4000"></label>`).join('');}
    draw();bind('private-edit','change',e=>{if(e.target.name==='category')draw();});
    bind('private-edit','submit',async e=>{e.preventDefault();const body=formData(e.target);const category=row?.category||body.category;delete body.category;await api('personal-library',{method:'POST',body:{operation:row?'edit':'create',id:row?.id,revision:row?.revision,category,payload:body}});closeModal();await load();});
  }
  async function change(row,operation,more={}){await api('personal-library',{method:'POST',body:{operation,id:row.id,revision:row.revision,...more}});closeModal();await load();}
  async function open(id){
    const row=await api('personal-library/'+id);
    modal(row.title,`<p>${esc(row.payload.description||'')}</p><div class="media-grid">${(row.images||[]).map(image=>`<figure><img src="${esc(image.url)}" alt="Изображение записи"><figcaption>${Number(image.bytes)} байт ${!row.deleted_at?`<button data-private-image-remove="${esc(image.digest)}">Убрать из записи</button>`:''}</figcaption></figure>`).join('')}</div><pre>${esc(JSON.stringify(row.payload,null,2))}</pre><div class="actions">${row.deleted_at?'<button id="private-restore">Восстановить</button>':'<button id="private-update">Изменить</button><button id="private-archive">'+(row.state==='archived'?'Вернуть из архива':'В архив')+'</button><button id="private-duplicate">Создать копию</button><button id="private-trash">В корзину</button>'}</div>${!row.deleted_at?'<form id="private-image-upload"><p>До пяти изображений. JPG, PNG, WebP, GIF (первый кадр), поддерживаемые HEIF/AVIF · до 10 МБ. Оригинал не сохраняется.</p><input name="file" type="file" accept="image/jpeg,image/png,image/webp,image/gif,.heic,.heif,.avif" required><button>Добавить изображение</button></form>':''}<h3>История версий</h3>${row.versions.map(v=>`<details><summary>Версия ${v.revision} · ${date(new Date(v.created_at*1000))}</summary><pre>${esc(JSON.stringify(v.payload,null,2))}</pre><button data-private-version="${v.id}">Восстановить как новую версию</button></details>`).join('')||'<p>Пока нет предыдущих версий.</p>'}`);
    bind('private-update','click',()=>{closeModal();edit(row);});
    bind('private-duplicate','click',async()=>{const copy=await api('personal-library/'+row.id+'/duplicate',{method:'POST',body:{revision:row.revision}});closeModal();await load();await open(copy.id);});
    bind('private-trash','click',()=>{if(confirm('Переместить запись в корзину на 30 дней?'))change(row,'trash');});
    bind('private-restore','click',()=>change(row,'restore'));
    bind('private-archive','click',()=>change(row,row.state==='archived'?'unarchive':'archive'));
    clickAll('[data-private-version]',b=>{if(confirm('Восстановить выбранную версию и её изображения?'))change(row,'restore_version',{version:Number(b.dataset.privateVersion)});});
    if($('#private-image-upload')){
      $('#private-image-upload').insertAdjacentHTML('afterend','<form id="private-image-url"><label>Прямая HTTPS ссылка на фото<input name="url" type="url" required></label><button>Скачать и добавить</button></form>');
      bind('private-image-url','submit',async event=>{event.preventDefault();await api('personal-library/'+row.id+'/images/url',{method:'POST',body:{url:event.target.elements.url.value,revision:row.revision,consent:true}});closeModal();await load();await open(row.id);});
      const photoForm=$('#private-image-upload'),input=photoForm.elements.file;
      const pick=file=>{if(!file||!file.type.startsWith('image/'))return;const d=new DataTransfer();d.items.add(file);input.files=d.files;};
      photoForm.addEventListener('paste',event=>{const image=[...(event.clipboardData?.items||[])].find(i=>i.kind==='file'&&i.type.startsWith('image/'));if(image){event.preventDefault();pick(image.getAsFile());}});
      photoForm.addEventListener('dragover',event=>event.preventDefault());photoForm.addEventListener('drop',event=>{event.preventDefault();pick(event.dataTransfer?.files[0]);});
    }
    bind('private-image-upload','submit',async e=>{e.preventDefault();const data=new FormData(e.target);data.set('revision',row.revision);await api('personal-library/'+row.id+'/images',{method:'POST',body:data});closeModal();await load();await open(row.id);});
    clickAll('[data-private-image-remove]',async b=>{if(!confirm('Убрать изображение? Оно останется в истории версий.'))return;await api('personal-library/'+row.id+'/images/detach',{method:'POST',body:{digest:b.dataset.privateImageRemove,revision:row.revision,confirmed:true}});closeModal();await load();await open(row.id);});
  }
  async function showImportJob(id,expected=window.studioModalGeneration){
    const pageVersion=renderVersion,job=await api('personal-library/import/jobs/'+id);
    if(pageVersion!==renderVersion||expected!==window.studioModalGeneration)return;
    modal('Импорт · задание '+id,`<p>Состояние: ${esc(job.status)} · обработано ${Number(job.processed)} / ${Number(job.total)}. Уже сохранённые строки сохраняются при отмене или повторном запуске.</p><pre>${esc(JSON.stringify(job.counts,null,2))}</pre><pre>${esc(JSON.stringify(job.rows,null,2))}</pre><button id="private-job-refresh">Обновить</button>${['queued','running'].includes(job.status)?'<button id="private-job-cancel">Отменить оставшиеся строки</button>':''}`);
    bind('private-job-refresh','click',async()=>{const expected=window.studioModalGeneration;await load();await showImportJob(id,expected);});
    bind('private-job-cancel','click',async()=>{const expected=window.studioModalGeneration;$('#private-job-cancel').disabled=true;await api('personal-library/import/jobs/'+id+'/cancel',{method:'POST',body:{}});await showImportJob(id,expected);});
  }
  async function showImportPreview(plan,expected=window.studioModalGeneration){
    if(expected!==window.studioModalGeneration||location.hash!=='#private-library')return;
    modal('Проверка импорта',`<p>Всего строк: ${Number(plan.total)}. Возможные дубликаты и строки с ошибками будут пропущены. ${plan.background_required?'Большой импорт будет выполнен фоновым заданием.':''}</p><pre>${esc(JSON.stringify(plan.rows,null,2))}</pre><div class="actions"><button id="private-preview-prev" ${!plan.offset?'disabled':''}>Назад</button><button id="private-preview-next" ${!plan.has_more?'disabled':''}>Далее</button><button id="private-import-apply">Подтверждаю импорт корректных строк</button></div>`);
    bind('private-preview-prev','click',async()=>{const expected=window.studioModalGeneration;await showImportPreview(await api('personal-library/import/preview/'+plan.token+'?offset='+Math.max(0,plan.offset-100)),expected);});
    bind('private-preview-next','click',async()=>{const expected=window.studioModalGeneration;await showImportPreview(await api('personal-library/import/preview/'+plan.token+'?offset='+(plan.offset+100)),expected);});
    bind('private-import-apply','click',async()=>{const expected=window.studioModalGeneration;$('#private-import-apply').disabled=true;const report=await api('personal-library/import/apply',{method:'POST',body:{token:plan.token,confirmed:true}});await load();if(expected!==window.studioModalGeneration)return;if(report.queued){await showImportJob(report.job_id,expected);}else modal('Результат импорта','<pre>'+esc(JSON.stringify(report.rows,null,2))+'</pre>');});
  }
  bind('private-import','click',()=>{
    modal('Импорт личной библиотеки','<form id="private-import-form"><p>CSV или JSON · до 12 МБ и 2000 строк. Больше 200 строк — в фоне. Проверь предварительный просмотр перед сохранением.</p><input name="file" type="file" accept=".csv,.json" required><details><summary>Сопоставление колонок CSV</summary><p>Оставь пустыми для стандартных имён. Укажи имя колонки из своего файла.</p>'+['category','title','year','author','description','tags','source'].map(key=>'<label>'+esc(key)+'<input data-import-map="'+key+'" maxlength="100"></label>').join('')+'</details><button>Проверить</button></form>');
    bind('private-import-form','submit',async e=>{e.preventDefault();const expected=window.studioModalGeneration,data=new FormData(e.target);const mapping={};for(const field of e.target.querySelectorAll('[data-import-map]'))if(field.value.trim())mapping[field.dataset.importMap]=field.value.trim();data.set('mapping',JSON.stringify(mapping));const plan=await api('personal-library/import/preview',{method:'POST',body:data});await showImportPreview(plan,expected);});
  });
  bind('private-jobs','click',async()=>{const jobs=await api('personal-library/import/jobs');modal('Мои задания импорта',jobs.rows.map(job=>`<p>№${Number(job.id)} · ${esc(job.status)} <button data-private-job="${Number(job.id)}">Открыть</button></p>`).join('')||'<p>Заданий пока нет.</p>');clickAll('[data-private-job]',b=>showImportJob(Number(b.dataset.privateJob)));});
  bind('private-storage','click',async()=>{const data=await api('personal-library/storage');modal('Мои изображения',`<p>Использовано: ${Number(data.bytes)} байт / ${Number(data.quota_bytes)}. Изображения, используемые записями, корзиной или версиями, защищены от удаления.</p><p>Неиспользуемых изображений: ${data.orphaned.length}</p><button id="private-storage-cleanup" ${!data.orphaned.length?'disabled':''}>Удалить проверенные неиспользуемые изображения</button>`);bind('private-storage-cleanup','click',async()=>{if(!confirm('Удалить '+data.orphaned.length+' неиспользуемых изображений без возможности восстановления?'))return;const result=await api('personal-library/storage/cleanup',{method:'POST',body:{digests:data.orphaned.map(r=>r.digest),confirmed:true}});modal('Очистка завершена','<p>Удалено: '+Number(result.deleted)+'. Защищено ссылками: '+Number(result.protected)+'.</p>');});});
  bind('private-batch-new','click',()=>{
    modal('Добавить записи списком',`<p>Каждая строка — отдельная запись. Заполни название, год и другие нужные поля. До 100 записей за раз.</p><form id="private-batch-form"><label>Тип<select name="category">${typeOptions()}</select></label><div class="actions"><button type="button" id="private-batch-add">＋ Строка</button><button type="submit" class="primary">Проверить и сохранить</button></div><div style="overflow-x:auto"><table><thead><tr><th>Название *</th><th>Год</th><th>Автор</th><th>Жанры</th><th>Описание</th><th></th></tr></thead><tbody id="private-batch-rows"></tbody></table></div></form>`);
    let count=0;
    function addRow(){
      if(count>=100)return;
      const tr=document.createElement('tr');
      tr.innerHTML='<td><input name="title" required maxlength="300"></td><td><input name="year" type="number" min="1800" max="2200"></td><td><input name="author" maxlength="300"></td><td><input name="genres" maxlength="500"></td><td><input name="description" maxlength="10000"></td><td><button type="button" data-remove-row aria-label="Удалить строку">×</button></td>';
      tr.querySelector('[data-remove-row]').addEventListener('click',()=>{tr.remove();count--;});
      $('#private-batch-rows').appendChild(tr);count++;
    }
    addRow();addRow();addRow();
    bind('private-batch-add','click',addRow);
    bind('private-batch-form','submit',async e=>{
      e.preventDefault();
      const category=e.target.elements.category.value;
      const records=Array.from($('#private-batch-rows').querySelectorAll('tr')).map(tr=>{
        const payload={};
        for(const field of tr.querySelectorAll('input'))if(field.value.trim())payload[field.name]=field.value.trim();
        return {category,payload};
      }).filter(r=>Object.keys(r.payload).length);
      if(!records.length){modal('Нет записей','<p>Заполни хотя бы одну строку.</p>');return;}
      if(!confirm('Создать '+records.length+' записей в личной библиотеке?'))return;
      const result=await api('personal-library/bulk/create',{method:'POST',body:{records,confirmed:true}});
      closeModal();offset=0;await load();modal('Записи добавлены','<p>Создано записей: '+Number(result.created)+'</p>');
    });
  });
  bind('private-select-page','click',()=>{document.querySelectorAll('[data-private-select]').forEach(el=>{el.checked=true;});});
  bind('private-clear-selection','click',()=>{document.querySelectorAll('[data-private-select]').forEach(el=>{el.checked=false;});});
  bind('private-bulk-edit','click',()=>{
    const selected=Array.from(document.querySelectorAll('[data-private-select]:checked'))
      .map(el=>rows.find(r=>r.id===Number(el.dataset.privateSelect))).filter(r=>r&&!r.deleted_at);
    if(!selected.length){modal('Массовое редактирование','<p>Выбери записи для редактирования.</p>');return;}
    const available=[['title','Название'],['description','Описание'],['tags','Теги'],['genres','Жанры'],['year','Год'],['author','Автор'],['source','Источник']];
    modal('Изменить выбранные',`<form id="private-bulk-edit-form"><p>Записей: ${selected.length}. Меняются только отмеченные поля. Несовместимые с категорией поля не затрагиваются.</p>${available.map(([key,label])=>`<label><input type="checkbox" name="set-${key}"> ${label}</label><input name="${key}" maxlength="${key==='description'?'10000':'500'}" placeholder="${label}">`).join('')}<button class="primary">Применить</button></form>`);
    bind('private-bulk-edit-form','submit',async e=>{
      e.preventDefault();
      const form=e.target;
      const changes={};
      for(const [key] of available)if(form.elements['set-'+key].checked)changes[key]=form.elements[key].value;
      if(!Object.keys(changes).length){modal('Нет изменений','<p>Отметь хотя бы одно поле.</p>');return;}
      const supported={movie:['year','genres','source'],series:['year','genres','source'],anime:['year','genres','source'],book:['author','year','genres'],article:['source'],recipe:['source'],place:['source']};
      const entries=selected.map(r=>{
        const payload={};
        for(const [key,value] of Object.entries(changes))if(['title','description','tags'].includes(key)||(supported[r.category]||[]).includes(key))payload[key]=value;
        return {id:r.id,revision:r.revision,payload};
      }).filter(r=>Object.keys(r.payload).length);
      if(!entries.length){modal('Нет подходящих полей','<p>Выбранные поля не подходят категориям записей.</p>');return;}
      if(!confirm('Изменить '+entries.length+' записей?'))return;
      const result=await api('personal-library/bulk/edit',{method:'POST',body:{entries,confirmed:true}});
      closeModal();await load();modal('Готово','<p>Обновлено: '+Number(result.updated)+'</p>');
    });
  });
  bind('private-bulk-duplicate','click',async()=>{
    const entries=Array.from(document.querySelectorAll('[data-private-select]:checked')).map(el=>rows.find(r=>r.id===Number(el.dataset.privateSelect))).filter(r=>r&&!r.deleted_at).map(r=>({id:r.id,revision:r.revision}));
    if(!entries.length){modal('Копирование','<p>Выбери записи для копирования.</p>');return;}
    if(!confirm('Создать копии '+entries.length+' записей?'))return;
    const result=await api('personal-library/bulk/duplicate',{method:'POST',body:{entries,confirmed:true}});
    offset=0;await load();modal('Готово','<p>Создано копий: '+Number(result.duplicated)+'</p>');
  });
  bind('private-bulk-restore','click',async()=>{
    const entries=Array.from(document.querySelectorAll('[data-private-select]:checked')).map(el=>rows.find(r=>r.id===Number(el.dataset.privateSelect))).filter(r=>r&&r.deleted_at).map(r=>({id:r.id,revision:r.revision}));
    if(!entries.length){modal('Восстановление','<p>Открой корзину и выбери записи для восстановления.</p>');return;}
    if(!confirm('Восстановить '+entries.length+' записей?'))return;
    const result=await api('personal-library/bulk/restore',{method:'POST',body:{entries,confirmed:true}});
    offset=0;await load();modal('Готово','<p>Восстановлено: '+Number(result.restored)+'</p>');
  });
  bind('private-bulk-trash','click',async()=>{
    const entries=Array.from(document.querySelectorAll('[data-private-select]:checked')).map(el=>rows.find(r=>r.id===Number(el.dataset.privateSelect))).filter(r=>r&&!r.deleted_at).map(r=>({id:r.id,revision:r.revision}));
    if(!entries.length){modal('Массовое действие','<p>Сначала выбери записи из текущего списка.</p>');return;}
    if(!confirm('Переместить '+entries.length+' записей в корзину?'))return;
    const result=await api('personal-library/bulk/trash',{method:'POST',body:{entries,confirmed:true}});
    offset=0;await load();modal('Готово','<p>В корзину перемещено: '+Number(result.trashed)+'</p>');
  });
  bind('private-search','change',e=>{if(e.target.name==='trash'){const bin=e.target.checked;$('#private-bulk-trash').disabled=bin;$('#private-bulk-duplicate').disabled=bin;$('#private-bulk-edit').disabled=bin;$('#private-bulk-restore').disabled=!bin;offset=0;load();}});
  $('#private-bulk-restore').disabled=true;
  bind('private-new','click',()=>edit());bind('private-search','submit',async e=>{e.preventDefault();offset=0;await load();});bind('private-prev','click',async()=>{offset=Math.max(0,offset-60);await load();});bind('private-next','click',async()=>{offset+=60;await load();});await load();
}
