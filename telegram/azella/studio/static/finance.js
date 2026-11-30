'use strict';
pages.push(['finance','€','Платежи и финансы']);
window.workspacePages.finance=financePage;
const financeAfterRender=window.afterStudioRender;
window.afterStudioRender=async key=>{
  await financeAfterRender?.(key);
  const link=document.querySelector('[data-page="finance"]');
  if(link)link.hidden=user?.role!=='admin';
};
async function financePage(){
  if(user.role!=='admin'){ $('#page').innerHTML=empty('Финансы доступны владельцу.');return; }
  $('#page').innerHTML=heading('Платежи и финансы','Учёт фактически полученных оплат. Суммы — в минимальных единицах указанной валюты; валюты не смешиваются.')+
    '<div class="notice">Платёжный провайдер не подключён. Эта страница не списывает деньги. Автоматические и повторные платежи выключены. Подтверждение означает ручную запись независимо проверенного поступления.</div>'+
    '<form id="finance-filter" class="toolbar"><label>С даты UTC<input name="start" type="date"></label><label>До даты UTC · не включая<input name="end" type="date"></label><button>Показать</button><button type="button" id="finance-csv">CSV</button></form>'+
    '<div class="actions"><button id="finance-donation">Записать ожидаемое пожертвование</button><button id="finance-subscription">Ожидаемая оплата тарифа</button><button id="finance-cost">Оценка расходов</button></div><div id="finance-result"></div>';
  let offset=0,last={};
  function query(){ const q=new URLSearchParams(formData($('#finance-filter')));q.set('offset',offset);return q; }
  async function refresh(){
    last=await api('finance?'+query());
    const aiCosts=last.ai_cost_estimates||[];
    $('#finance-result').innerHTML=(aiCosts.length?'<section class="panel"><h2>Оценка использования AI</h2><p>По фактическим токенам и сохранённым ценам: '+esc(aiCosts.reduce((a,r)=>a+(r.estimated_microusd||0),0)/1000000)+' USD. Не подтверждённый счёт провайдера. Оценка не вычитается повторно из финансовых итогов.</p><small>Запросов с неизвестной стоимостью: '+aiCosts.reduce((a,r)=>a+r.unknown_cost_requests,0)+'</small></section>':'')+'<section class="panel"><h2>Итоги по валютам</h2>'+last.profit_estimates.map(p=>`<p><strong>${esc(p.currency)}</strong> · подтверждённые поступления ${p.confirmed_revenue} · оценка расходов ${p.estimated_cost} · <strong>оценка прибыли ${p.estimated_profit}</strong></p>`).join('')+
      (!last.profit_estimates.length?'<p>Подтверждённых поступлений или оценок расходов в периоде нет.</p>':'')+
      '<small>Поступления считаются по дате подтверждения. Оценки расходов включаются только целиком внутри периода; частичное распределение не выполняется. Налоги, валютные курсы и задолженности автоматически не рассчитываются.</small></section>'+
      '<section class="panel"><h2>Статусы</h2>'+last.totals.map(t=>`<p>${esc(t.currency)} · ${t.purpose==='donation'?'Пожертвования':'Подписки'} · ${esc(t.status)}: ${t.amount} (${t.count})</p>`).join('')+'</section>'+
      '<section class="panel"><h2>Журнал</h2>'+last.rows.map(r=>`<article class="source-entry"><strong>${r.purpose==='donation'?'Пожертвование':'Подписка'} · ${r.amount} ${esc(r.currency)}</strong><p>${esc(r.subject_type)} ${r.subject_id} · ${esc(r.status)} · ${date(r.created*1000)}</p><small>${esc(r.id)} ${esc(r.transaction_ref||'')}</small>${r.status==='pending'?`<div class="actions"><button data-finance-confirm="${esc(r.id)}">Подтвердить поступление</button><button data-finance-cancel="${esc(r.id)}">Отменить ожидание</button></div>`:''}</article>`).join('')+
      (!last.rows.length?'<p>Записей нет.</p>':'')+`<div class="actions">${offset?'<button id="finance-prev">← Назад</button>':''}${last.has_more?'<button id="finance-next">Далее →</button>':''}</div></section>`+
      '<section class="panel"><h2>Подтверждённые поступления по пользователям и группам</h2>'+last.by_subject.map(r=>`<p>${esc(r.subject_type)} ${r.subject_id} · ${esc(r.purpose)} · ${r.amount} ${esc(r.currency)}</p>`).join('')+'</section>'+
      '<section class="panel"><h2>Поступления по версиям тарифов</h2>'+last.by_plan.map(r=>`<p>Тариф #${r.plan_id??'—'} · ${r.amount} ${esc(r.currency)} · оплат: ${r.count}</p>`).join('')+`<p>Истёкших неотозванных подписок сейчас: ${last.expired_subscriptions??'нет подключённой таблицы подписок'}</p></section>`+
      '<section class="panel"><h2>Оценки расходов</h2>'+last.estimates.map(r=>`<p>${esc(r.category)} · ${r.amount} ${esc(r.currency)} · ${esc(r.note)}</p>`).join('')+'</section>';
    document.querySelectorAll('[data-finance-confirm]').forEach(b=>b.addEventListener('click',()=>confirmation(b.dataset.financeConfirm)));
    document.querySelectorAll('[data-finance-cancel]').forEach(b=>b.addEventListener('click',()=>secureForm('Отменить ожидание платежа',`<p>Подтверждённые оплаты этим действием не изменяются.</p>`,{operation:'cancel',id:b.dataset.financeCancel})));
    bind('finance-prev','click',async()=>{offset=Math.max(0,offset-100);await refresh();});
    bind('finance-next','click',async()=>{offset+=100;await refresh();});
  }
  function secureForm(title,body,fixed,convert=d=>d){
    modal(title,`<form id="finance-change">${body}<label>Текущий пароль Studio<input name="password" type="password" autocomplete="current-password" required maxlength="256"></label><button class="primary">Сохранить</button></form>`);
    bind('finance-change','submit',async e=>{e.preventDefault();const button=e.target.querySelector('button');button.disabled=true;try{const data=convert(formData(e.target));await api('finance',{method:'POST',body:{...data,...fixed}});e.target.reset();closeModal();await refresh();notify('Запись сохранена');}finally{button.disabled=false;}});
  }
  function confirmation(id){secureForm('Подтвердить фактически полученную оплату',
    '<p>Сначала независимо проверь поступление. Номер транзакции должен быть уникальным. Запись подписки и подтверждение будут сохранены атомарно.</p><label>Реальный номер транзакции<input name="reference" required maxlength="160"></label><label>Введи CONFIRM<input name="confirmation" required pattern="CONFIRM"></label>',{operation:'confirm',id});}
  const subject='<label>Тип получателя<select name="subject_type"><option value="user">Пользователь</option><option value="group">Группа</option></select></label><label>Telegram ID · группы отрицательные<input name="subject_id" type="number" required></label>';
  bind('finance-donation','click',()=>secureForm('Ожидаемое пожертвование',subject+'<label>Сумма в минимальных единицах<input name="amount" type="number" min="1" max="1000000000000" required></label><label>Код валюты<input name="currency" value="XTR" pattern="[A-Z]{3}" required maxlength="3"></label>',{operation:'donation_intent',key:crypto.randomUUID()},d=>({...d,subject_id:Number(d.subject_id),amount:Number(d.amount)})));
  bind('finance-subscription','click',()=>secureForm('Ожидаемая оплата тарифа',subject+'<label>ID версии тарифа<input name="plan_id" type="number" min="1" required></label><p>Цена, валюта, срок и права берутся из выбранной версии тарифа. Ожидание оплаты не предоставляет доступ.</p>',{operation:'subscription_intent',key:crypto.randomUUID()},d=>({...d,subject_id:Number(d.subject_id),plan_id:Number(d.plan_id)})));
  bind('finance-cost','click',()=>secureForm('Оценка расходов','<label>Тип<select name="category"><option value="infrastructure">Инфраструктура</option><option value="ai">AI</option><option value="other">Другое</option></select></label><label>Сумма в минимальных единицах<input name="amount" type="number" min="0" max="1000000000000" required></label><label>Код валюты<input name="currency" value="EUR" pattern="[A-Z]{3}" maxlength="3" required></label><label>Начало периода UTC<input name="period_start" type="date" required></label><label>Конец периода UTC · не включая<input name="period_end" type="date" required></label><label>Основание оценки<input name="note" required maxlength="500"></label>',{operation:'estimate'},d=>({...d,amount:Number(d.amount)})));
  bind('finance-filter','submit',async e=>{e.preventDefault();offset=0;await refresh();});
  bind('finance-csv','click',async()=>{const r=await fetch('/api/finance/export?'+query()),body=await r.text();if(!r.ok)throw Error('Экспорт недоступен');const url=URL.createObjectURL(new Blob([body],{type:'text/csv;charset=utf-8'})),a=document.createElement('a');a.href=url;a.download='azella-finance.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
  await refresh();
}
