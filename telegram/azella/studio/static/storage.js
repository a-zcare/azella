'use strict';
pages.push(['storage','▧','Хранилище'],['stickers','✦','Стикеры']);
window.workspacePages.storage=async()=>{
 const version=renderVersion,data=await api('storage');if(version!==renderVersion)return;
 $('#page').innerHTML=heading('Хранилище','Файлы, квоты и безопасная очистка')+`<section class="panel"><p>Использовано ${(data.bytes/1048576).toFixed(2)} МБ · квота ${(data.quota_bytes/1048576).toFixed(0)} МБ</p><p>Зарегистрировано ${data.registered}, отсутствуют ${data.missing.length}, без регистрации ${data.orphaned.length}</p><button id="storage-preview">Проверить очистку</button><div id="storage-plan"></div></section>`;
 bind('storage-preview','click',async()=>{
  const plan=await api('storage/preview',{method:'POST',body:{}});if(version!==renderVersion)return;
  $('#storage-plan').innerHTML=`<p>Можно удалить ${plan.candidates.length} незарегистрированных файлов старше суток, ${plan.bytes} байт. Зарегистрированные файлы защищены.</p><button id="storage-apply">Подтвердить удаление</button>`;
  bind('storage-apply','click',async()=>{if(!confirm('Удалить проверенные незарегистрированные файлы?'))return;const done=await api('storage/apply',{method:'POST',body:{token:plan.token,confirmed:true}});notify(`Удалено ${done.removed.length}, пропущено ${done.skipped.length}`);if(version===renderVersion)await window.workspacePages.storage();});
 });
};
window.workspacePages.stickers=async()=>{
 const version=renderVersion,data=await api('stickers');if(version!==renderVersion)return;
 $('#page').innerHTML=heading('Мои стикеры','В Studio сохраняются идентификаторы и состояние. Управление загрузкой — командой /stickers в Telegram.')+'<section class="panel">'+(data.packs.map(p=>`<p>${esc(p.title)} · ${p.item_count} · ${esc(p.name)}</p>`).join('')||empty('Наборов пока нет.'))+'</section><section class="panel"><h2>Задания</h2>'+data.jobs.map(j=>`<p>${esc(j.title)} · ${esc(j.status)} · ${j.total}</p>`).join('')+'</section>';
};
