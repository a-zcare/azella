'use strict';

const previousGenreItemForm=itemForm;
itemForm=function(item=null){
  previousGenreItemForm(item);
  const form=$('#item-form');
  function installGenres(){
    const field=form.querySelector('[data-attribute="genres"]');
    if(!field)return;
    field.hidden=true;
    const picker=document.createElement('div');picker.className='genre-picker';
    field.after(picker);
    picker.innerHTML='<div class="genre-selected"></div><div class="genre-options"></div><div class="genre-custom"><input type="text" maxlength="100" placeholder="Свой жанр" aria-label="Свой жанр"><button type="button">＋ Добавить</button></div><small>Можно выбрать несколько жанров или добавить свой.</small>';
    let known=[];
    const key=value=>value.normalize('NFKC').trim().replace(/\s+/g,' ').toLocaleLowerCase('ru-RU');
    let selected=[...new Map(field.value.split(/[,;\n]/).map(v=>v.trim()).filter(Boolean).map(v=>[key(v),v])).values()];
    function draw(){
      field.value=selected.join(', ');field.dispatchEvent(new Event('input',{bubbles:true}));
      picker.querySelector('.genre-selected').innerHTML=selected.map((g,i)=>`<button type="button" data-remove-genre="${i}" class="tag" aria-label="Убрать жанр ${esc(g)}">${esc(g)} ×</button>`).join('');
      picker.querySelectorAll('[data-remove-genre]').forEach(b=>b.onclick=()=>{selected.splice(Number(b.dataset.removeGenre),1);draw();});
      const available=known.filter(g=>!selected.some(s=>key(s)===key(g)));
      picker.querySelector('.genre-options').innerHTML=available.slice(0,30).map((g,i)=>`<button type="button" data-add-genre="${i}" class="tag">＋ ${esc(g)}</button>`).join('');
      picker.querySelectorAll('[data-add-genre]').forEach(b=>b.onclick=()=>{selected.push(available[Number(b.dataset.addGenre)]);draw();});
    }
    const input=picker.querySelector('.genre-custom input');
    function add(){
      for(const value of input.value.split(/[,;\n]/)){
        const name=value.normalize('NFKC').trim().replace(/\s+/g,' ');
        if(name&&name.length<=100&&!selected.some(g=>key(g)===key(name))&&selected.length<100)selected.push(name);
      }
      input.value='';draw();
    }
    picker.querySelector('.genre-custom button').onclick=()=>{add();input.focus();};
    input.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();add();}});
    form.addEventListener('submit',()=>{if(picker.isConnected&&input.value.trim())add();},{capture:true});
    draw();
    api('genres?kind='+encodeURIComponent(form.elements.kind.value)).then(values=>{if(picker.isConnected){known=values;draw();}}).catch(e=>notify(e.message));
  }
  form.elements.kind.addEventListener('change',installGenres);
  installGenres();
  installSimpleCardForm(form,item);
};

const studioTagPresets={
 movie:['на вечер','с друзьями','для двоих','семейный просмотр','захватывающий','спокойный','лёгкий','мрачный','вдохновляющий','душевный','неожиданный финал','основан на реальных событиях','для обсуждения','ностальгия','пересмотреть','короткий фильм','медленный темп','динамичный','красивые кадры','сильный сюжет'],
 series:['на выходные','мини-сериал','завершён','новые серии','короткие серии','длинные серии','смотреть залпом','для двоих','с друзьями','атмосферный','захватывающий','медленный темп','сложный сюжет','лёгкий','детали важны','на вечер','пересмотреть','историческая атмосфера','сильные персонажи','уютный'],
 anime:['полнометражное','сериал','завершено','сезонное','уютное','динамичное','эмоциональное','с друзьями','на вечер','красивый рисунок','про дружбу','про путешествия','необычный мир','сильные персонажи','пересмотреть','короткое','длинное','философское','мрачное','вдохновляющее'],
 book:['читать вечером','в дорогу','короткая','объёмная','лёгкое чтение','вдумчивое чтение','перечитать','для обсуждения','практическая','для начинающих','для работы','об отношениях','о привычках','о путешествиях','вдохновляющая','захватывающая','атмосферная','с иллюстрациями','сборник','в список чтения'],
 place:['море','лес','озеро','река','горы','пляж','парк','город','природа','домик','кемпинг','пешая прогулка','велосипед','с детьми','с собакой','для двоих','с друзьями','тихое место','красивый вид','закат','фотопрогулка','доступно на коляске','общественный транспорт','парковка','туалет','кафе рядом','летом','зимой','в помещении','на выходные'],
 recipe:['быстро','на каждый день','на выходные','завтрак','обед','ужин','перекус','десерт','салат','суп','курица','рыба','овощи','мясо','без мяса','вегетарианское','острое','неострое','духовка','аэрогриль','сковорода','без выпечки','для гостей','заготовки','бюджетное','на двоих','на семью','попробовать'],
 article:['технологии','наука','история','культура','путешествия','кулинария','обучение','работа','безопасность','экология','исследование','инструкция','обзор','интервью','мнение','короткое чтение','подробный разбор','проверить факты','обсудить','сохранить']
};

function installSimpleCardForm(form,item){
  const kind=form.elements.kind;
  const attributes=$('#item-attributes');
  attributes.closest('details').hidden=true;
  for(const id of ['source-license','source-attribution'])$('#'+id).parentElement.hidden=true;
  const sourceContainer=$('#source-url').parentElement.parentElement;
  const advanced=document.createElement('button');advanced.type='button';advanced.textContent='Дополнительные поля и атрибуция';advanced.setAttribute('aria-expanded','false');attributes.closest('details').before(advanced);advanced.onclick=()=>{const open=advanced.getAttribute('aria-expanded')!=='true';advanced.setAttribute('aria-expanded',String(open));attributes.closest('details').hidden=!open;for(const id of ['source-license','source-attribution'])$('#'+id).parentElement.hidden=!open;};
  const tagInput=form.elements.tags;
  tagInput.placeholder='Добавь свои теги через запятую';
  tagInput.insertAdjacentHTML('afterend','<div id="tag-suggestions" class="genre-options"></div>');
  let tagChoices=[];
  function tags(){
    const chosen=tagInput.value.split(',').map(v=>v.trim().toLocaleLowerCase('ru-RU')).filter(Boolean);
    $('#tag-suggestions').innerHTML=(tagChoices.length?tagChoices:studioTagPresets[kind.value]||[]).map((tag,i)=>`<button type="button" data-preset-tag="${i}" class="tag ${chosen.includes(tag.toLocaleLowerCase('ru-RU'))?'selected':''}">${chosen.includes(tag.toLocaleLowerCase('ru-RU'))?'✓':'＋'} ${esc(tag)}</button>`).join('');
    $('#tag-suggestions').querySelectorAll('[data-preset-tag]').forEach(b=>b.onclick=()=>{const tag=(tagChoices.length?tagChoices:studioTagPresets[kind.value]||[])[Number(b.dataset.presetTag)];const values=tagInput.value.split(',').map(v=>v.trim()).filter(Boolean);const index=values.findIndex(v=>v.toLocaleLowerCase('ru-RU')===tag.toLocaleLowerCase('ru-RU'));if(index>=0)values.splice(index,1);else values.push(tag);tagInput.value=values.join(', ');tags();});
  }
  tagInput.addEventListener('input',tags);
  form.querySelector('button.primary').insertAdjacentHTML('beforebegin',`<label class="card-photo-field">Фото / обложка<input id="card-photo" type="file" accept=".jpg,.jpeg,.png,.webp"><small>Выбери файл, перетащи фото сюда или вставь Ctrl+V. Существующие изображения сохранятся.</small><img id="card-photo-preview" hidden alt="Предпросмотр выбранного фото"></label><div class="actions"><button type="button" id="draft-enrich">Найти сведения по названию и году</button></div>`);
  $('#card-photo').parentElement.insertAdjacentHTML('afterend','<label>Или прямая HTTPS ссылка на фото<input id="card-photo-url" type="url" placeholder="https://…/image.jpg"><small>Studio скачает, проверит и сожмёт фото после сохранения. Указывай изображение, которое разрешено использовать.</small></label>');
  const choosePhoto=file=>{if(!file||!['image/jpeg','image/png','image/webp'].includes(file.type))return;const transfer=new DataTransfer();transfer.items.add(file);$('#card-photo').files=transfer.files;$('#card-photo').dispatchEvent(new Event('change'));};
  form.addEventListener('paste',event=>{const image=[...(event.clipboardData?.items||[])].find(i=>i.kind==='file'&&i.type.startsWith('image/'));if(image){event.preventDefault();choosePhoto(image.getAsFile());}});
  const dropzone=$('#card-photo').parentElement;dropzone.tabIndex=0;
  dropzone.addEventListener('dragover',event=>{event.preventDefault();});
  dropzone.addEventListener('drop',event=>{event.preventDefault();choosePhoto(event.dataTransfer?.files[0]);});
  let imageUrl;
  $('#card-photo').onchange=()=>{const file=$('#card-photo').files[0];if(imageUrl)URL.revokeObjectURL(imageUrl);const preview=$('#card-photo-preview');preview.hidden=!file;if(file){if(file.size>12*1024*1024){$('#card-photo').value='';preview.hidden=true;notify('Фото: до 12 МБ');return;}imageUrl=URL.createObjectURL(file);preview.src=imageUrl;}};
  $('#modal').addEventListener('close',()=>{if(imageUrl)URL.revokeObjectURL(imageUrl);},{once:true});
  function adapt(){
    const type=kind.value;
    form.elements.description.parentElement.hidden=false;form.elements.description.parentElement.firstChild.textContent=['movie','series','anime'].includes(type)?'Короткое описание':'Описание';
    sourceContainer.hidden=false;
    $('#source-url').parentElement.firstChild.textContent='Источник · по желанию';
    for(const field of form.querySelectorAll('[data-attribute]')){
      const key=field.dataset.attribute;
      if(key==='year'){field.type='number';field.min='1800';field.max='2199';field.required=['movie','series','anime'].includes(type);}
      if(key==='author')field.required=type==='book';
      if(key==='steps')field.required=type==='recipe';
      if(['url','map_url','price_url'].includes(key))field.type='url';
      if(['year','author'].includes(key)&&field.required)field.parentElement.firstChild.textContent=(key==='year'?'Год':'Автор')+' · обязательное';
      if(key==='genres')field.parentElement.firstChild.textContent='Жанры';
    }
    const recipeIngredients=form.querySelector('#recipe-ingredients');if(recipeIngredients)recipeIngredients.required=type==='recipe';
    const free=form.querySelector('[data-attribute="free"]');
    if(free){if(free.value==='true')free.value='Да';if(free.value==='false')free.value='Нет';free.addEventListener('input',()=>{const data=JSON.parse(attributes.value),value=free.value.trim().toLocaleLowerCase('ru-RU');if(['да','true','yes'].includes(value))data.free=true;else if(['нет','false','no'].includes(value))data.free=false;else delete data.free;attributes.value=JSON.stringify(data,null,2);free.setCustomValidity(!value||['да','true','yes','нет','false','no','неизвестно'].includes(value)?'':'Выбери Да, Нет или Неизвестно');});free.placeholder='Да / нет / неизвестно';free.setAttribute('list','free-options');if(!$('#free-options'))free.insertAdjacentHTML('afterend','<datalist id="free-options"><option value="Да"><option value="Нет"><option value="Неизвестно"></datalist>');}
    $('#draft-enrich').hidden=!['movie','series','anime','book'].includes(type);
    $('#draft-enrich').textContent=type==='book'?'Найти сведения по названию и автору':'Найти сведения по названию и году';
    tagChoices=[];tags();
    api('tags?kind='+encodeURIComponent(type)).then(values=>{if(form.isConnected&&kind.value===type){tagChoices=[...new Set([...(studioTagPresets[type]||[]),...values])];tags();}}).catch(()=>{});
  }
  kind.addEventListener('change',adapt);adapt();
  // The template hint is advisory; its extra fields must not reappear in the form.
  api('content/templates').then(()=>{if(form.isConnected)adapt();}).catch(()=>{});
  bind('draft-enrich','click',async()=>{
    if(!form.elements.title.reportValidity())return;
    if(kind.value==='book'&&!form.querySelector('[data-attribute="author"]').reportValidity())return;
    const button=$('#draft-enrich');button.disabled=true;
    try{
      const current={kind:kind.value,title:form.elements.title.value,description:form.elements.description.value,tags:tagInput.value,attributes:JSON.parse(attributes.value),sources:JSON.parse(form.elements.sources.value)};
      const result=await api('metadata',{method:'POST',body:{item:current,consent:true}});
      $('#metadata-matches')?.remove();
      button.parentElement.insertAdjacentHTML('afterend','<section id="metadata-matches" class="panel"><h3>Выбери произведение</h3><p>Данные появятся в форме для проверки. Карточка сохранится только после нажатия «Сохранить».</p><div id="metadata-options"></div></section>');
      $('#metadata-options').innerHTML=result.candidates.length?result.candidates.map((row,i)=>`<article class="metadata-option"><strong>${esc(row.title)}</strong><p>${esc(row.year||'Год не указан')} · ${esc(row.author||row.original_title||'')} · ${row.media_kind==='tv'?'Сериал':row.media_kind==='movie'?'Фильм':'Книга'}</p><p>${esc(row.description||'')}</p><button type="button" data-metadata-choice="${i}">Выбрать и заполнить форму</button></article>`).join(''):'<p>Совпадений нет. Уточни название, год или автора и повтори поиск.</p>';
      clickAll('[data-metadata-choice]',async choice=>{
        choice.disabled=true;
        try{
          const selected=await api('metadata',{method:'POST',body:{item:current,selection:result.candidates[Number(choice.dataset.metadataChoice)],consent:true}});
          if(!form.isConnected)return;
          form.elements.title.value=selected.candidate.title;
          form.elements.description.value=selected.candidate.description;
          attributes.value=JSON.stringify(selected.candidate.attributes,null,2);
          form.elements.sources.value=JSON.stringify(selected.candidate.sources);
          const source=selected.candidate.sources[0]||{};
          for(const [id,key] of [['source-url','url'],['source-license','license'],['source-attribution','attribution']])if($('#'+id))$('#'+id).value=source[key]||'';
          kind.dispatchEvent(new Event('change'));
          $('#metadata-matches')?.remove();notify(selected.note);
        }finally{if(choice.isConnected)choice.disabled=false;}
      });
    }finally{if(button.isConnected)button.disabled=false;}
  });
}

pages.push(['covers','▧','Обложки']);
$('#nav').innerHTML=pages.map(([key,icon,name])=>`<a href="#${key}" data-page="${key}"><span>${icon}</span>${name}</a>`).join('');
const coverStates={queued:'В очереди',processing:'Поиск',added:'Обложка добавлена',unmatched:'Нужно уточнение',needs_info:'Не хватает данных',needs_setup:'Нужна настройка',error:'Ошибка источника',stale:'Карточка изменилась',skipped:'Пропущено'};
window.workspacePages.covers=async function(){
  const report=await api('covers');
  $('#page').innerHTML=heading('Обложки','Автопоиск недостающих обложек фильмов, сериалов, аниме и книг.')+`<section class="panel"><p>Автопоиск: <strong>${report.enabled?'включён':'выключен'}</strong>. Новые карточки попадут в очередь после сохранения. Существующие фотографии сохраняются. Обрабатывается одна запись за раз.</p><p>Источники: TMDB — ${report.tmdb_configured?'настроен':'нужен TMDB_API_KEY на сервере'}; Open Library — поиск по точному названию и автору. Аниме ищется как фильм и сериал; неоднозначные совпадения пропускаются.</p><div class="notice">Включение разрешает отправлять названия, год и автора этим источникам и сохранять подтверждённые обложки. Лицензия изображения не предполагается: источник записывается, права требуют проверки.</div>${!report.runtime_enabled?'<p class="error">Обработчик выключен переменной STUDIO_COVERS_ENABLED на сервере.</p>':''}${user.role==='admin'?`<label><input type="checkbox" id="cover-rights" ${report.rights_confirmed?'checked':''}> Я проверил(а) разрешение на хранение и использование этих изображений</label><label>Лицензия / основание разрешения<input id="cover-rights-basis" maxlength="500" value="${esc(report.rights_basis||'')}"></label><div class="actions"><button id="cover-toggle" class="primary">${report.enabled?'Остановить автопоиск':'Включить автопоиск'}</button><button id="cover-retry">Повторить неудачные после исправлений</button><button id="cover-refresh">Обновить</button></div>`:'<button id="cover-refresh">Обновить</button>'}</section><section class="panel"><div class="actions">${report.counts.map(c=>`<span class="badge">${esc(coverStates[c.status]||c.status)}: ${esc(c.count)}</span>`).join('')}</div>${report.rows.map(row=>`<div class="settings-row"><div><button data-cover-item="${row.item_id}">${esc(row.title)}</button><small>${esc(row.note)}</small></div><span class="badge">${esc(coverStates[row.status]||row.status)}</span></div>`).join('')||empty('Очередь появится после включения автопоиска.')}<small>Показаны последние 100 заданий. Существующие обложки не заменяются.</small></section>`;
  bind('cover-toggle','click',async()=>{await api('covers',{method:'POST',body:{enabled:!report.enabled,rights_confirmed:$('#cover-rights').checked,rights_basis:$('#cover-rights-basis').value}});await window.workspacePages.covers();});
  bind('cover-retry','click',async()=>{await api('covers',{method:'POST',body:{enabled:report.enabled,retry:true,rights_confirmed:$('#cover-rights').checked,rights_basis:$('#cover-rights-basis').value}});await window.workspacePages.covers();});
  bind('cover-refresh','click',()=>window.workspacePages.covers());
  clickAll('[data-cover-item]',b=>viewItem(b.dataset.coverItem));
};

pages.push(['table','▤','Добавить таблицей']);
$('#nav').innerHTML=pages.map(([key,icon,name])=>`<a href="#${key}" data-page="${key}"><span>${icon}</span>${name}</a>`).join('');
const gridLabels={title:'Название',description:'Короткое описание',tags:'Теги',year:'Год',genres:'Жанры',director:'Режиссёр',author:'Автор',url:'Ссылка',country:'Страна',best_time:'Когда ехать',free:'Бесплатно: да/нет',price:'Цена',price_url:'Ссылка на цены',map_url:'Google Maps',ingredients:'Ингредиенты: продукт | количество | единица',steps:'Приготовление',tips:'Советы',source_url:'Источник'};
function parseGridPaste(text){
  const rows=[];let row=[],cell='',quoted=false;
  for(let i=0;i<text.length;i++){
    const c=text[i];
    if(c==='"'&&(quoted||!cell)){if(quoted&&text[i+1]==='"'){cell+='"';i++;}else quoted=!quoted;}
    else if(!quoted&&(c==='\t'||c==='\n')){row.push(cell.replace(/\r$/,''));cell='';if(c==='\n'){rows.push(row);row=[];}}
    else cell+=c;
  }
  if(quoted)throw Error('Вставка содержит незакрытые кавычки.');
  if(cell||row.length){row.push(cell.replace(/\r$/,''));rows.push(row);}
  return rows;
}
window.workspacePages.table=async function(){
  let kind='movie',rows=[{},{},{}],plan=null,activeRows=[],generation=0,pendingPhotos=[];
  const draftKey='azella-table-draft:'+user.id;
  try{const saved=JSON.parse(localStorage.getItem(draftKey)||'null');if(saved&&Object.keys(names).includes(saved.kind)&&Array.isArray(saved.rows)&&saved.rows.length<=100){kind=saved.kind;rows=saved.rows.length?saved.rows:[{}];}}catch{}
  function persistDraft(){try{localStorage.setItem(draftKey,JSON.stringify({kind,rows:rows.map(({photo,...text})=>text)}));}catch{notify('Не удалось сохранить черновик в браузере. Экспортируй таблицу перед уходом.');}}
  window.beforeStudioNavigate=()=>!rows.some(r=>r.photo)&&!pendingPhotos.length||confirm('Выбранные фото не сохраняются в черновике браузера. Покинуть таблицу?');
  window.studioGridHasPhotos=()=>location.hash==='#table'&&(rows.some(r=>r.photo)||pendingPhotos.length>0);

  $('#page').innerHTML=heading('Добавить таблицей','Одна строка — одна карточка. Можно вставить диапазон из Excel или Google Sheets.')+`<section class="panel"><div class="toolbar"><select id="grid-kind" aria-label="Тип записей">${typeOptions(kind)}</select><button id="grid-add">＋ Строка</button><button id="grid-preview" class="primary">Проверить дубликаты и ошибки</button><button id="grid-clear">Очистить черновик</button><button id="grid-enrich">Дополнить выбранные · до 20</button><span id="grid-progress" role="status"></span></div><p>До 100 строк за раз. Пустые строки пропускаются. Название обязательно; у фильмов, сериалов и аниме нужен год, у книг — автор. Сначала предпросмотр, затем сохранение. Текст автоматически сохраняется в этом браузере для твоего аккаунта. Фотографии после перезагрузки нужно выбрать заново.</p><div class="table-wrap entry-grid"><table id="entry-grid"></table></div></section><section id="grid-result" class="panel" hidden></section>`;
  function columns(){return ['title',...(!['place','recipe'].includes(kind)?['description']:[]),'tags',...(studioFormFields[kind]||[]),...(['movie','series','anime'].includes(kind)?['source_url']:[])];}
  function invalidate(){persistDraft();generation++;plan=null;const commit=$('#grid-commit');if(commit)commit.disabled=true;}
  function draw(){
    const fields=columns();
    $('#entry-grid').innerHTML=`<thead><tr><th>Выбор</th><th>#</th>${fields.map(f=>`<th>${esc(gridLabels[f]||f)}</th>`).join('')}<th>Фото / обложка</th><th></th></tr></thead><tbody>${rows.map((row,i)=>`<tr><td><input type="checkbox" data-grid-select="${i}" aria-label="Выбрать строку ${i+1}" ${row._selected?'checked':''}></td><td>${i+1}</td>${fields.map(f=>`<td><textarea rows="2" data-row="${i}" data-field="${f}" aria-label="${esc(gridLabels[f]||f)} · строка ${i+1}">${esc(row[f]||'')}</textarea></td>`).join('')}<td><input type="file" data-photo-row="${i}" accept=".jpg,.jpeg,.png,.webp" aria-label="Фото · строка ${i+1}"><small>${esc(row.photo?.name||'')}</small></td><td><button data-delete-row="${i}" aria-label="Удалить строку ${i+1}">×</button></td></tr>`).join('')}</tbody>`;
    document.querySelectorAll('[data-row][data-field]').forEach(input=>{
      input.oninput=()=>{rows[Number(input.dataset.row)][input.dataset.field]=input.value;invalidate();};
      input.onpaste=e=>{const text=e.clipboardData.getData('text/plain');if(!text.includes('\t'))return;e.preventDefault();guarded(async()=>{if(text.length>1024*1024)throw Error('Вставка: до 1 МБ текста.');const values=parseGridPaste(text);const start=Number(input.dataset.row),column=fields.indexOf(input.dataset.field);if(start+values.length>100)throw Error('В таблице допускается до 100 строк.');for(let i=0;i<values.length;i++){rows[start+i]??={};for(let j=0;j<values[i].length&&column+j<fields.length;j++)rows[start+i][fields[column+j]]=values[i][j];}invalidate();draw();});};
    });
    document.querySelectorAll('[data-grid-select]').forEach(box=>box.onchange=()=>{rows[Number(box.dataset.gridSelect)]._selected=box.checked;persistDraft();});
    document.querySelectorAll('[data-photo-row]').forEach(input=>input.onchange=()=>{const file=input.files[0];if(file?.size>12*1024*1024){input.value='';notify('Фото: до 12 МБ');return;}rows[Number(input.dataset.photoRow)].photo=file;input.nextElementSibling.textContent=file?.name||'';invalidate();});
    clickAll('[data-delete-row]',b=>{rows.splice(Number(b.dataset.deleteRow),1);if(!rows.length)rows.push({});invalidate();draw();});
  }
  $('#grid-kind').value=kind;
  $('#grid-kind').onchange=e=>{kind=e.target.value;for(const row of rows){delete row._attributes;delete row._sources;}invalidate();draw();};
  bind('grid-clear','click',()=>{if(!confirm('Очистить текст и выбранные фото черновика?'))return;rows=[{},{},{}];pendingPhotos=[];invalidate();draw();$('#grid-result').hidden=true;});
  bind('grid-add','click',()=>{if(rows.length>=100)throw Error('До 100 строк. Сохрани текущую таблицу.');rows.push({});invalidate();draw();});
  bind('grid-enrich','click',async()=>{
    const selected=rows.filter(row=>row._selected);
    if(!['movie','series','anime','book'].includes(kind))throw Error('Поиск поддерживает фильмы, сериалы, аниме и книги.');
    if(!selected.length||selected.length>20)throw Error('Выбери от 1 до 20 строк.');
    const button=$('#grid-enrich');button.disabled=true;let done=0,matched=0;
    try{
      for(const row of selected){
        const original=JSON.stringify(row),capturedKind=kind;
        try{
          if(!row.title?.trim()||kind==='book'&&!row.author?.trim()||kind!=='book'&&!/^(18|19|20|21)[0-9]{2}$/.test(row.year||''))throw Error('Нужно название и точный год / автор');
          const attrs={...(row._attributes||{})};for(const field of studioFormFields[kind]||[])if(row[field]?.trim())attrs[field]=field==='year'?Number(row[field]):field==='genres'?row[field].split(',').map(v=>v.trim()).filter(Boolean):row[field];
          const result=await api('enrich-draft',{method:'POST',body:{consent:true,item:{kind,title:row.title,description:row.description||'',tags:row.tags||'',attributes:attrs,sources:row._sources||[]}}});
          if(!$('#grid-kind')||capturedKind!==kind||!rows.includes(row)||JSON.stringify(row)!==original)continue;
          const candidate=result.candidate;
          if(!candidate.attributes.external_id){notify('Строка '+(rows.indexOf(row)+1)+': '+result.note);continue;}
          if(!row.description)row.description=candidate.description;
          row._attributes=candidate.attributes;row._sources=candidate.sources;
          for(const field of studioFormFields[kind]||[])if(!row[field]&&candidate.attributes[field]!=null)row[field]=Array.isArray(candidate.attributes[field])?candidate.attributes[field].join(', '):String(candidate.attributes[field]);
          if(!row.source_url&&candidate.sources.length)row.source_url=candidate.sources[0].url;
          matched++;invalidate();draw();
        }catch(error){notify('Строка '+(rows.indexOf(row)+1)+': '+error.message);}
        finally{done++;if($('#grid-progress'))$('#grid-progress').textContent='Проверено '+done+'/'+selected.length+' · Дополнено '+matched;}
      }
    }finally{if(button.isConnected)button.disabled=false;}
  });
  async function uploadPhotos(){
    const failed=[];
    for(const photo of pendingPhotos){try{const data=new FormData();data.append('file',photo.file);data.append('item_id',photo.id);await api('media',{method:'POST',body:data});}catch(error){failed.push(photo);notify('Фото карточки #'+photo.id+': '+error.message);}}
    pendingPhotos=failed;
    return failed.length;
  }
  bind('grid-preview','click',async()=>{
    invalidate();const version=generation;activeRows=rows.filter(row=>Object.entries(row).some(([key,value])=>key!=='photo'&&!key.startsWith('_')&&String(value||'').trim())||row.photo);
    if(!activeRows.length)throw Error('Заполни хотя бы одну строку.');
    document.querySelectorAll('[aria-invalid]').forEach(e=>{e.removeAttribute('aria-invalid');e.removeAttribute('title');});
    const errors=[];
    for(const row of activeRows){const index=rows.indexOf(row);const add=(field,message)=>{const input=document.querySelector(`[data-row="${index}"][data-field="${field}"]`);if(input){input.setAttribute('aria-invalid','true');input.title=message;}errors.push('Строка '+(index+1)+': '+message);};
      if(!row.title?.trim())add('title','нужно название');
      if(['movie','series','anime'].includes(kind)&&(!/^(18|19|20|21)[0-9]{2}$/.test(row.year||'')))add('year','укажи год от 1800 до 2199');
      if(kind==='book'&&!row.author?.trim())add('author','нужен автор');
      for(const field of ['source_url','url','price_url','map_url'])if(row[field]){try{const url=new URL(row[field]);if(url.protocol!=='https:'||url.username||url.password)throw Error();}catch{add(field,'нужна корректная HTTPS ссылка');}}
    }
    if(errors.length){$('#grid-result').hidden=false;$('#grid-result').innerHTML='<h2>Исправь отмеченные ячейки</h2>'+errors.map(error=>'<p class="error">'+esc(error)+'</p>').join('');document.querySelector('[aria-invalid=true]')?.focus();return;}
    const data=activeRows.map((row,i)=>{
      if(!row.title?.trim())throw Error('Строка '+(i+1)+': нужно название.');
      if(['movie','series','anime'].includes(kind)&&!/^\d{4}$/.test(row.year||''))throw Error('Строка '+(i+1)+': нужен год из четырёх цифр.');
      if(kind==='book'&&!row.author?.trim())throw Error('Строка '+(i+1)+': укажи автора.');
      const attributes={...(row._attributes||{})};
      for(const field of studioFormFields[kind]||[]){const value=row[field]?.trim();if(!value){delete attributes[field];continue;}if(field==='free'&&value.toLocaleLowerCase('ru-RU')==='неизвестно')continue;if(field==='free'&&!['да','нет','true','false','yes','no'].includes(value.toLocaleLowerCase('ru-RU')))throw Error('Бесплатно: укажи да, нет или неизвестно.');attributes[field]=field==='year'?Number(value):field==='genres'?value.split(',').map(s=>s.trim()).filter(Boolean):field==='ingredients'?value.split('\n').filter(s=>s.trim()).map(line=>{const [name,amount='',unit='']=line.split('|').map(s=>s.trim());return {name,amount,unit};}):field==='free'?['да','true','yes'].includes(value.toLocaleLowerCase('ru-RU')):value;}
      return {kind,title:row.title,description:row.description||'',tags:row.tags||'',attributes,sources:row.source_url?[{...(row._sources?.[0]||{}),url:row.source_url},...(row._sources||[]).slice(1)]:row._sources||[]};
    });
    const file=new File([JSON.stringify(data)],'table.json',{type:'application/json'}),upload=new FormData();upload.append('file',file);
    const result=await api('import/preview',{method:'POST',body:upload});if(version!==generation)return;plan=result.id;
    $('#grid-result').hidden=false;$('#grid-result').innerHTML=`<h2>Предпросмотр</h2><p>${result.report.filter(r=>r.status==='ready').length} новых · ${result.report.filter(r=>r.status==='duplicate').length} дубликатов · ${result.report.filter(r=>r.status==='error').length} ошибок</p>${result.report.map(r=>`<p>Строка ${r.row-1}: ${esc(r.item?.title||'—')+(r.possible_duplicate?' ⚠ Возможный дубль — будет сохранён':'')} — ${esc(r.error||({ready:'Добавить',duplicate:'Пропустить дубликат'})[r.status])}</p>`).join('')}<button id="grid-commit" class="primary" ${!result.report.some(r=>r.status==='ready')?'disabled':''}>Сохранить новые записи</button>`;
    bind('grid-commit','click',async()=>{const button=$('#grid-commit');button.disabled=true;const result=await api('import/commit',{method:'POST',body:{id:plan}});plan=null;pendingPhotos=result.created.filter(r=>activeRows[r.row-2]?.photo).map(r=>({id:r.id,file:activeRows[r.row-2].photo}));const failed=await uploadPhotos();const savedRows=new Set(result.created.map(r=>activeRows[r.row-2]));rows=rows.filter(row=>!savedRows.has(row));if(!rows.length)rows=[{},{},{}];persistDraft();draw();$('#grid-result').innerHTML=`<h2>Сохранено карточек: ${result.count}</h2><p>${failed?'Не загрузилось фото: '+failed+'. Карточки сохранены. Можно повторить загрузку.':'Фотографии новых карточек загружены. Дубликаты пропущены вместе с выбранными для них фото.'}</p>${result.created.map(r=>`<button data-grid-item="${r.id}">Карточка #${r.id}</button>`).join(' ')}${failed?'<button id="grid-retry-photos">Повторить загрузку фото</button>':''}`;clickAll('[data-grid-item]',b=>viewItem(b.dataset.gridItem));bind('grid-retry-photos','click',async()=>{const left=await uploadPhotos();notify(left?'Осталось фото: '+left:'Фото загружены');if(!left)$('#grid-retry-photos').hidden=true;});});
  });
  draw();
};

const previousLibraryToolsRender=window.afterStudioRender;
window.afterStudioRender=async key=>{
  await previousLibraryToolsRender?.(key);
  if(key==='library'&&can('library')&&!$('#add-table')){
    $('.page-heading .actions').insertAdjacentHTML('beforeend','<button id="add-table">＋ Таблицей</button>');
    bind('add-table','click',()=>{location.hash='table';});
  }
};


// Keep the main navigation compact; existing deep links remain valid.
function studioNavigation(key){
  const main=[['home','⌂','Главная'],['library','▦','Библиотека'],['find','⌕','Найти везде'],['import','↥','Импорт'],['planner','▣','Планировщик'],['organizer','☑','Моё пространство'],['personal','♡','Избранное'],['settings','⚙','Настройки'],...(['admin','group_admin'].includes(user?.role)?[['admin','⚙','Администрирование']]:[])];
  const groups={library:['taxonomy','media','ai','quality','content','covers','table','sources'],organizer:['collections'],personal:[],planner:['history'],settings:user?.role==='admin'?['operations']:[]};
  const active=Object.entries(groups).find(([parent,children])=>children.includes(key))?.[0]||key;
  if(window.renderStudioNavigation)window.renderStudioNavigation(key);else $('#nav').innerHTML=main.filter(([id])=>id!=='import'||can('library')).map(([id,icon,label])=>`<a href="#${id}" data-page="${id}" class="${active===id?'active':''}"><span>${icon}</span>${label}</a>`).join('');
  const children=(groups[active]||[]).filter(id=>(!['quality','content','covers','table','sources'].includes(id)||can('library'))&&(!modulePages[id]||window.studioModuleEnabled?.(modulePages[id])!==false));
  if(children.length&&!$('#studio-section-tools'))$('#page').insertAdjacentHTML('afterbegin','<nav id="studio-section-tools" class="section-tools" aria-label="Инструменты раздела">'+children.map(id=>{const row=pages.find(p=>p[0]===id);return row?`<a href="#${id}" data-page="${id}" class="${id===key?'active':''}">${esc(row[2])}</a>`:'';}).join('')+'</nav>');
}
window.workspacePages.import=async()=>{await library();importForm();};
const beforeCompactRender=window.afterStudioRender;
window.afterStudioRender=async key=>{await beforeCompactRender?.(key);studioNavigation(key);};

pages.push(['sources','↥','Ссылки и ленты']);
window.workspacePages.sources=async()=>{
  $('#page').innerHTML=heading('Ссылки и ленты','Предпросмотр RSS, Atom, публичной ленты YouTube или страницы перед добавлением.')+`<section class="panel"><form id="source-import"><label>HTTPS ссылка<input name="url" type="url" required placeholder="https://www.youtube.com/feeds/videos.xml?channel_id=UC…"></label><label>Тип карточек<select name="kind">${typeOptions('article')}</select></label><p>Веб-сайты и RSS-домены разрешаются администратором на сервере. Читаются название, описание и ссылка; фото и скрипты не загружаются.</p><button class="primary">Прочитать и показать предпросмотр</button></form></section><section id="source-report" class="panel" hidden></section>`;
  bind('source-import','submit',async event=>{event.preventDefault();const button=event.target.querySelector('button');button.disabled=true;try{const data=await api('import/source',{method:'POST',body:{...formData(event.target),consent:true}});$('#source-report').hidden=false;$('#source-report').innerHTML=`<h2>Найдено: ${data.report.length}</h2>${data.report.map(r=>`<p>${esc(r.item?.title||'—')+(r.possible_duplicate?' ⚠ Возможный дубль — будет сохранён':'')} · ${esc(r.status==='ready'?'Добавить':r.status==='duplicate'?'Дубликат — пропустить':r.error)}</p>`).join('')}<button id="source-commit" class="primary" ${data.report.some(r=>r.status==='ready')?'':'disabled'}>Сохранить новые записи</button>`;bind('source-commit','click',async()=>{const result=await api('import/commit',{method:'POST',body:{id:data.id}});$('#source-commit').disabled=true;notify('Сохранено: '+result.count);});}finally{if(button.isConnected)button.disabled=false;}});
};


// Session-scoped text recovery: never persist File objects, credentials or grants.
const beforeRecoveryItemForm=itemForm;
itemForm=function(item=null){
  beforeRecoveryItemForm(item);
  const form=$('#item-form'),dialog=$('#modal');
  const key='azella-draft:item:'+user.id+':'+(item?.id||'new');
  const revision=item?.revision||0;let savedRevision=revision,persistedId=item?.id||null;
  const controls=()=>[...form.querySelectorAll('input,textarea,select')].filter(e=>e.type!=='file'&&e.type!=='password'&&(e.name||e.id||e.dataset.attribute||e.dataset.coordinate));
  const identity=e=>e.name?'name:'+e.name:e.id?'id:'+e.id:e.dataset.attribute?'attr:'+e.dataset.attribute:'coord:'+e.dataset.coordinate;
  const snapshot=()=>Object.fromEntries(controls().map(e=>[identity(e),e.value]));
  const baseline=JSON.stringify(snapshot());let storageFailed=false,finished=false,canPersist=false;
  form.insertAdjacentHTML('afterbegin','<section id="item-recovery" class="notice" aria-live="polite"></section>');
  const status=form.querySelector('#item-recovery');
  const message='Текст черновика сохранён в этой вкладке. Файл фото нужно выбрать заново после закрытия.';
  function persist(){
    if(finished||!form.isConnected||!canPersist)return;
    const fields=snapshot();
    try{
      if(JSON.stringify(fields)===baseline)sessionStorage.removeItem(key);
      else sessionStorage.setItem(key,JSON.stringify({version:1,revision:savedRevision,recordId:persistedId,at:Date.now(),fields}));
      storageFailed=false;status.textContent=JSON.stringify(fields)===baseline?'Черновик сохраняется в этой вкладке автоматически.':message;
    }catch{storageFailed=true;status.textContent='Не удалось сохранить черновик. Скопируй текст перед закрытием.';}
  }
  for(const type of ['input','change'])form.addEventListener(type,event=>{if(event.isTrusted)canPersist=true;queueMicrotask(persist);});
  form.addEventListener('click',event=>{if(event.isTrusted&&event.target.closest('[data-preset-tag],[data-remove-genre],[data-add-genre],.genre-custom button,[data-metadata-choice]')){canPersist=true;queueMicrotask(persist);}});
  let saved;
  try{saved=JSON.parse(sessionStorage.getItem(key)||'null');}catch{}
  status.textContent='Черновик сохраняется в этой вкладке автоматически.';
  if(saved?.version===1&&saved.fields&&typeof saved.fields==='object'&&Date.now()-saved.at<7*86400000){
    const resumeCreated=!!saved.recordId&&!item?.id;
    const compatible=resumeCreated||saved.revision===revision;
    status.innerHTML=`<p>${compatible?'Есть несохранённый черновик.':'Запись изменилась после сохранения черновика. Автовосстановление заблокировано.'}</p>${compatible?'<button type="button" id="restore-item-draft">Восстановить черновик</button>':''}<button type="button" id="discard-item-draft">Удалить черновик</button><details><summary>Сохранённый текст</summary><pre>${esc(JSON.stringify(saved.fields,null,2))}</pre></details>`;
    const discard=()=>{sessionStorage.removeItem(key);status.textContent='Черновик удалён.';};
    status.querySelector('#discard-item-draft').onclick=discard;
    const restore=status.querySelector('#restore-item-draft');
    if(restore)restore.onclick=async()=>{
      if(resumeCreated){
        try{
          const current=await api('items/'+saved.recordId);
          if(current.revision!==saved.revision){status.textContent='Сохранённая запись #'+saved.recordId+' изменилась. Открой её для сверки; черновик не применён.';return;}
          sessionStorage.setItem('azella-draft:item:'+user.id+':'+saved.recordId,JSON.stringify(saved));
          sessionStorage.removeItem(key);itemForm(current);$('#restore-item-draft')?.click();
        }catch(error){notify(error.message);}
        return;
      }
      canPersist=true;
      const fields=saved.fields,kind=fields['name:kind'];
      if([...form.elements.kind.options].some(o=>o.value===kind))form.elements.kind.value=kind;
      // Build the category fields from recovered JSON before populating controls.
      for(const name of ['attributes','sources'])if(typeof fields['name:'+name]==='string')form.elements[name].value=fields['name:'+name];
      form.elements.kind.dispatchEvent(new Event('change'));
      for(const e of controls())if(typeof fields[identity(e)]==='string')e.value=fields[identity(e)];
      // Genre buttons use a closure: rebuild it from recovered attributes.
      form.elements.kind.dispatchEvent(new Event('change'));
      for(const e of controls())if(typeof fields[identity(e)]==='string')e.value=fields[identity(e)];
      persist();
    };
  }else if(saved){try{sessionStorage.removeItem(key);}catch{}}
  const unload=event=>{if(!finished&&form.isConnected&&(form.querySelector('#card-photo')?.files.length||storageFailed)){event.preventDefault();event.returnValue='';}};
  window.addEventListener('beforeunload',unload);
  const guard=()=>finished||!form.isConnected||(!(form.querySelector('#card-photo')?.files.length)&&!storageFailed)||confirm('Фото или текст не сохранены в черновике. Закрыть форму?');
  window.confirmItemClose=guard;
  const cancel=event=>{if(!guard())event.preventDefault();};dialog.addEventListener('cancel',cancel);
  form.addEventListener('item-record-persisted',event=>{persistedId=event.detail.id;savedRevision=event.detail.revision;canPersist=true;persist();});
  form.addEventListener('item-saved',()=>{finished=true;sessionStorage.removeItem(key);});
  dialog.addEventListener('close',()=>{dialog.removeEventListener('cancel',cancel);window.removeEventListener('beforeunload',unload);if(window.confirmItemClose===guard)window.confirmItemClose=null;},{once:true});
};
