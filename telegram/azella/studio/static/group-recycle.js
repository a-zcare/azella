pages['group-recycle']=async function(offset=0){
  const initial=Number(window.groupRecycleScope||user.group_scopes?.[0]||0),workspace=await api('universal/state?scope='+initial);
  const scope=workspace.groups.some(g=>g.scope===initial)?initial:Number(workspace.groups[0]?.scope||0);
  if(scope>=0){$('#page').innerHTML=heading('Корзина группы','Сначала подключи группу.')+'<a href="#setup">Подключить группу →</a>';return;}
  const suffix='?scope='+scope,data=await api('recycle/groups'+suffix+'&offset='+offset);
  $('#page').innerHTML=heading('Корзина группы','Удалённые карточки хранятся 30 дней. Связанные материалы защищены от окончательного удаления.')+`<section class="panel"><label>Группа <select id="group-recycle-scope">${workspace.groups.map(g=>`<option value="${g.scope}" ${g.scope===scope?'selected':''}>${esc(g.document.title)} · ${g.scope}</option>`).join('')}</select></label>${data.rows.map(r=>`<article class="panel"><strong>${esc(r.title)}</strong><p>#${r.id} · ${esc(r.category)}</p><button data-group-restore="${r.id}">Восстановить</button><button data-group-history="${r.id}">История и сравнение</button></article>`).join('')||empty('Корзина пуста.')}${offset?'<button id="group-recycle-prev">← Предыдущие</button>':''}${data.has_more?'<button id="group-recycle-next">Следующие →</button>':''}</section>`;
  bind('group-recycle-scope','change',async e=>{window.groupRecycleScope=Number(e.target.value);await pages['group-recycle']();});
  bind('group-recycle-prev','click',()=>pages['group-recycle'](Math.max(0,offset-100)));
  bind('group-recycle-next','click',()=>pages['group-recycle'](offset+100));
  clickAll('[data-group-restore]',b=>{const row=data.rows.find(r=>r.id===Number(b.dataset.groupRestore));modal('Восстановить карточку',`<p>${esc(row.title)}. Отменённые публикации повторно не запускаются.</p><button id="group-restore-confirm">Подтвердить</button>`);bind('group-restore-confirm','click',async()=>{await api('recycle/groups'+suffix,{method:'POST',body:{id:row.id,operation:'restore',fingerprint:row.fingerprint,confirm:true}});closeModal();await pages['group-recycle']();});});
  clickAll('[data-group-history]',b=>groupRecycleHistory(Number(b.dataset.groupHistory),scope));
};
async function groupRecycleHistory(id,scope){
  const suffix='?scope='+scope,data=await api('recycle/groups/history/'+id+suffix);
  modal('История карточки #'+id,data.versions.map(v=>`<article class="panel"><strong>Версия #${v.id}</strong><p>${esc(v.created_at)} · автор #${v.actor_id||'система'}</p>${v.changes.map(c=>`<p><strong>${esc(c.field)}</strong><br>${esc(JSON.stringify(c.before))} → ${esc(JSON.stringify(c.after))}</p>`).join('')}<button data-group-version="${v.id}">Восстановить эту версию</button></article>`).join('')||empty('Предыдущих версий нет.'));
  clickAll('[data-group-version]',b=>{const version=Number(b.dataset.groupVersion);closeModal();modal('Восстановить версию',`<p>Текущие поля заменятся выбранной версией. Статус корзины и идентификаторы сохранятся.</p><button id="group-version-confirm">Подтвердить</button>`);bind('group-version-confirm','click',async()=>{await api('recycle/groups'+suffix,{method:'POST',body:{id,operation:'restore_version',version,fingerprint:data.item.fingerprint,confirm:true}});closeModal();await groupRecycleHistory(id,scope);});});
}
