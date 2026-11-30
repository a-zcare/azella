'use strict';
pages.push(['jobs','◷','Фоновые задания']);
window.workspacePages.jobs=jobsPage;
$('#nav').innerHTML=pages.map(([key,icon,name])=>`<a href="#${key}" data-page="${key}"><span>${icon}</span>${name}</a>`).join('');
const jobsAfterRender=window.afterStudioRender;
window.afterStudioRender=async key=>{await jobsAfterRender?.(key);const link=$('[data-page="jobs"]');if(link)link.hidden=user?.role!=='admin';};
async function jobsPage(){
  if(user.role!=='admin'){$('#page').innerHTML=empty('Раздел доступен владельцу.');return;}
  $('#page').innerHTML=heading('Фоновые задания','Долговечная очередь служебных задач. Полезная нагрузка и секреты здесь не отображаются.')+
    '<div class="notice">Отмена ожидающего задания действует сразу. Для выполняющегося задания отправляется запрос отмены: уже начатое действие может завершиться. Неопределённые внешние операции не повторяются автоматически. Специализированные очереди публикаций, импорта и обложек пока показаны в соответствующих разделах.</div>'+
    '<form id="jobs-filter" class="toolbar"><label>Статус<select name="status"><option value="">Все</option><option value="queued">Ожидают</option><option value="running">Выполняются</option><option value="succeeded">Выполнены</option><option value="failed">Ошибка</option><option value="uncertain">Требуют сверки</option><option value="cancelled">Отменены</option></select></label><button>Обновить</button></form><div id="jobs-results"></div>';
  async function refresh(){
    const data=await api('operations/jobs?'+new URLSearchParams(formData($('#jobs-filter'))));
    $('#jobs-results').innerHTML='<section class="panel"><h2>Состояние очереди</h2>'+Object.entries(data.counts).map(([key,count])=>`<p>${esc(key)}: ${count}</p>`).join('')+(!data.connected?'<p>Очередь будет создана при первом служебном задании.</p>':'')+'</section>'+
      data.rows.map(r=>`<article class="panel"><strong>#${r.id} · ${esc(r.kind)}</strong><p>${esc(r.status)} · попыток ${r.attempts}/${r.max_attempts} · ${date(r.updated*1000)}</p>${r.error?`<p>${esc(r.error)}</p>`:''}${r.cancel_requested?'<p>Запрошена отмена</p>':''}${['queued','running'].includes(r.status)&&!r.cancel_requested?`<button data-cancel-job="${r.id}">Запросить отмену</button>`:''}</article>`).join('');
    document.querySelectorAll('[data-cancel-job]').forEach(button=>button.addEventListener('click',()=>{
      const id=Number(button.dataset.cancelJob);
      modal('Отменить задание #'+id,'<form id="job-cancel"><p>Уже начатые внешние действия нельзя отменить задним числом.</p><label>Текущий пароль Studio<input type="password" name="password" autocomplete="current-password" required maxlength="256"></label><button class="primary">Подтвердить запрос отмены</button></form>');
      bind('job-cancel','submit',async e=>{e.preventDefault();const submit=e.target.querySelector('button');submit.disabled=true;try{const result=await api('operations/jobs/cancel',{method:'POST',body:{id,password:e.target.password.value}});e.target.reset();closeModal();await refresh();notify(result.changed?'Запрос отмены сохранён':'Задание уже завершено');}finally{submit.disabled=false;}});
    }));
  }
  bind('jobs-filter','submit',async e=>{e.preventDefault();await refresh();});
  await refresh();
}
