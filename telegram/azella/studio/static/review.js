'use strict';
pages.push(['review','✓','Модерация и качество']);
window.workspacePages.review=reviewPage;
async function reviewPage(){
  $('#page').innerHTML=heading('Модерация и качество','Изменения снимают согласование. Статус «Опубликовано» устанавливается только после подтверждённой доставки текущей версии.')+'<form id="review-filter" class="toolbar"><label>Статус<select name="state"><option value="">Все</option><option value="draft">Черновик</option><option value="pending_review">На проверке</option><option value="approved">Согласовано</option><option value="published">Опубликовано</option><option value="archived">Архив</option></select></label><button>Обновить</button></form><div id="review-results"></div><section class="panel"><h2>Проверки ссылок</h2><p>Только разрешённые администратором домены; запрос HEAD без переходов и загрузки содержимого. Недоступность не означает, что ссылка удалена.</p><div id="link-results"></div></section>';
  const labels={draft:'Черновик',pending_review:'На проверке',approved:'Согласовано',published:'Опубликовано',archived:'Архив'};
  async function refresh(){
    const data=await api('content/review?'+new URLSearchParams(formData($('#review-filter'))));
    $('#review-results').innerHTML=`<p>Карточек: ${data.total}</p>`+data.rows.map(r=>`<article class="panel"><strong>${esc(r.title)}</strong><p>${esc(labels[r.lifecycle])} · версия ${r.revision}</p><div class="toolbar">${r.lifecycle==='draft'?`<button data-review="submit" data-id="${r.id}" data-revision="${r.revision}">На проверку</button>`:''}${r.lifecycle==='pending_review'&&can('publish')?`<button data-review="approve" data-id="${r.id}" data-revision="${r.revision}">Согласовать</button><button data-review="reject" data-id="${r.id}" data-revision="${r.revision}">Вернуть</button>`:''}${r.lifecycle!=='archived'?`<button data-review="archive" data-id="${r.id}" data-revision="${r.revision}">Архивировать</button>`:`<button data-review="draft" data-id="${r.id}" data-revision="${r.revision}">В черновики</button>`}<button data-fix="${r.id}" data-revision="${r.revision}">Предпросмотр безопасных исправлений</button><button data-links="${r.id}" data-revision="${r.revision}">Проверить ссылки</button></div></article>`).join('');
    document.querySelectorAll('[data-review]').forEach(b=>b.onclick=async()=>{await api('content/review',{method:'POST',body:{id:Number(b.dataset.id),revision:Number(b.dataset.revision),operation:b.dataset.review}});await refresh();});
    document.querySelectorAll('[data-fix]').forEach(b=>b.onclick=async()=>{const plan=await api('content/review/repair-preview',{method:'POST',body:{items:[{id:Number(b.dataset.fix),revision:Number(b.dataset.revision)}]}});modal('Предпросмотр исправлений',`<pre>${esc(JSON.stringify(plan.rows,null,2))}</pre><button id="apply-quality-fix" class="primary">Применить</button>`);bind('apply-quality-fix','click',async()=>{await api('content/batches/'+plan.id,{method:'POST',body:{operation:'apply'}});closeModal();await refresh();});});
    document.querySelectorAll('[data-links]').forEach(b=>b.onclick=()=>{modal('Проверка ссылок','<p>Разрешённые домены получат сетевые запросы HEAD. Проверка не использует платные API.</p><button id="confirm-link-check" class="primary">Разрешить проверку</button>');bind('confirm-link-check','click',async()=>{await api('content/review/links',{method:'POST',body:{id:Number(b.dataset.links),revision:Number(b.dataset.revision),consent:true}});closeModal();await refresh();});});
    const checks=await api('content/review/links');$('#link-results').innerHTML=checks.rows.map(r=>`<article><strong>#${r.item_id} · ${esc(r.status)}</strong>${r.result.map(x=>`<p>${esc(x.status)} ${esc(x.url)} ${x.http_status||''}</p>`).join('')}</article>`).join('')||empty('Проверок пока нет');
  }
  bind('review-filter','submit',async e=>{e.preventDefault();await refresh();});await refresh();
}
pages.push(['library-quality','◉','Качество моих библиотек']);
window.workspacePages['library-quality']=libraryQualityPage;
async function libraryQualityPage(){
  const libraries=(await api('library-quality')).libraries;
  $('#page').innerHTML=heading('Качество библиотек','Локальная проверка без сетевых запросов. Объединение требует сверки и сохраняет исходные версии.')+'<form id="library-quality-form" class="toolbar"><label>Библиотека<select name="library">'+libraries.map((x,i)=>`<option value="${i}">${esc(x.kind==='personal'?'Личная':x.kind==='global'?'Общая':'Группа '+x.group_id)}</option>`).join('')+'</select></label><button>Проверить</button></form><div id="library-quality-results"></div>';
  let offset=0;
  async function scan(){
    const library=libraries[Number($('#library-quality-form').elements.library.value)];
    if(library.kind==='global'){location.hash='quality';return;}
    const result=await api('library-quality',{method:'POST',body:{operation:'scan',library,offset}});
    $('#library-quality-results').innerHTML=`<p>Проверено: ${result.scanned||0} из ${result.total} · страница от ${result.offset||0}</p><div class="actions"><button id="quality-previous" ${offset===0?'disabled':''}>Назад</button><button id="quality-next" ${result.has_more?'':'disabled'}>Далее</button></div>`+result.rows.map(r=>`<article class="panel"><strong>${esc(r.title)}</strong><p>Качество: ${r.score}/100</p><ul>${r.issues.map(i=>`<li>${esc(i.message)}</li>`).join('')}</ul><button data-normalize="${r.id}">Предпросмотр безопасных исправлений</button></article>`).join('')+'<section class="panel"><h2>Возможные дубликаты</h2>'+result.duplicates.map(r=>`<p>#${r.first} и #${r.second} · ${esc(r.reason)} <button data-merge="${r.first},${r.second}">Сверить и объединить</button></p>`).join('')+'</section>';
    bind('quality-previous','click',async()=>{offset=Math.max(0,offset-500);await scan();});
    bind('quality-next','click',async()=>{offset+=500;await scan();});
    async function prepare(operation,ids){const plan=await api('library-quality',{method:'POST',body:{operation,ids,library}});modal('Предпросмотр изменений',`<p>Основная запись сохранится. Вторая карточка при объединении будет архивирована, её история сохранится.</p><pre>${esc(JSON.stringify(plan.rows,null,2))}</pre><button id="confirm-library-repair" class="primary">Применить</button>`);bind('confirm-library-repair','click',async()=>{await api('library-quality',{method:'POST',body:{operation:'apply',token:plan.token}});closeModal();await scan();});}
    document.querySelectorAll('[data-normalize]').forEach(b=>b.onclick=()=>prepare('normalize',[Number(b.dataset.normalize)]));
    document.querySelectorAll('[data-merge]').forEach(b=>b.onclick=()=>prepare('merge',b.dataset.merge.split(',').map(Number)));
  }
  bind('library-quality-form','submit',async e=>{e.preventDefault();offset=0;await scan();});
}
