'use strict';
// One renderer preserves grouped navigation after legacy page callbacks.
if(!pages.some(p=>p[0]==='import'))pages.push(['import','↥','Импорт']);
const navigationGroups=[
 ['Моё пространство',['home','find','organizer','private-library','personal','collections','assistant','scoped-automation','recommendations']],
 ['Контент',['automation-center','library2','library','taxonomy','table','edit-table','media','covers','content','quality','library-quality','review','transfers','recycle','group-recycle','sources','import','ai','stickers']],
 ['Публикации',['catalog-publishing','publication-history','publication-versions','planner','history']],
 ['Управление',['group-avatar','release-center','release-quality','owner-alerts','admin','access','finance','storage','jobs','operations','privacy','settings']]
];
const groupedAfterRender=window.afterStudioRender;
const groupAdminPages=new Set(['admin','find','organizer','personal','settings','privacy','private-library','library2','assistant','scoped-automation','recommendations','transfers','library-quality','group-recycle','stickers']);
function navLink([key,icon,label],active){return `<a href="#${key}" data-page="${key}" class="${active===key?'active':''}"><span>${icon}</span>${esc(label)}</a>`;}
window.renderStudioNavigation=active=>{
 const assigned=new Set(navigationGroups.flatMap(([,keys])=>keys));
 const groups=[...navigationGroups,['Другие разделы',pages.filter(([key])=>!assigned.has(key)).map(([key])=>key)]];
 const visible=key=>{
  if(user?.role==='group_admin'&&!groupAdminPages.has(key))return false;
  if(['group-avatar','publication-versions','owner-alerts','release-quality','publication-history','release-center','access','finance','storage','jobs','operations'].includes(key)&&user?.role!=='admin')return false;
  if(key==='catalog-publishing'&&!can('publish'))return false;
  if(key==='admin'&&!['admin','group_admin'].includes(user?.role))return false;
  if(['automation-center','library','taxonomy','table','edit-table','media','covers','content','quality','review','recycle','sources','import'].includes(key)&&!can('library'))return false;
  const modulesFor={...modulePages,'catalog-publishing':'publishing','automation-center':'enrichment',assistant:'library','scoped-automation':'enrichment',recommendations:'personal',library2:'library',transfers:'library','group-recycle':'library','library-quality':'library',review:'library','library-quality':'quality',stickers:'stickers',storage:'media'};
  return !modulesFor[key]||liveModules[modulesFor[key]]!==false;
 };
 $('#nav').innerHTML=groups.map(([label,keys])=>{
  const links=keys.map(key=>pages.find(p=>p[0]===key)).filter(p=>p&&visible(p[0]));
  return links.length?`<section class="nav-group"><h2>${esc(label)}</h2>${links.map(p=>navLink(p,active)).join('')}</section>`:'';
 }).join('');
};
window.afterStudioRender=async key=>{await groupedAfterRender?.(key);window.renderStudioNavigation(key);};
window.renderStudioNavigation(location.hash.slice(1)||'home');
