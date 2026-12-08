'use strict';
(()=>{
 const root=document.querySelector('[data-progress-url]');if(!root)return;
 const labels={needs_allocation:'Needs bin allocation',booked:'Booked',on_route:'On route',completed:'Completed',cancelled:'Cancelled'};
 const symbols={needs_allocation:'◇',booked:'○',on_route:'➜',completed:'✓',cancelled:'×'};
 const updated=root.querySelector('[data-progress-updated]');
 const panel=document.getElementById('calendar-expanded-day');
 let data={},busy=false,refreshAgain=false;
 function showResults(){
  const results=new Map();
  for(const day of Object.values(data))for(const entry of day.entries){
   if(entry.job_id)results.set(String(entry.job_id),entry.status);
  }
  for(const badge of document.querySelectorAll('[data-result-job]')){
   const status=results.get(badge.dataset.resultJob) || badge.dataset.outcome;
   const done=status==='completed',cancelled=status==='cancelled';
   badge.hidden=!(done||cancelled);
   badge.classList.toggle('is-completed',done);
   badge.classList.toggle('is-cancelled',cancelled);
   badge.textContent=badge.hidden?'':symbols[status]+' '+labels[status];
   badge.closest('.bf-expanded-stop')?.classList.toggle('is-completed',done);
  }
 }
 const node=(tag,text,css)=>{const n=document.createElement(tag);n.textContent=text;if(css)n.className=css;return n;};
 function draw(){
  showResults();
  const opened=new Set([...root.querySelectorAll('[data-progress-key][open]')].map(n=>n.dataset.progressKey));
  root.querySelectorAll('[data-progress-key]').forEach(n=>n.remove());
  if(root.hasAttribute('data-calendar-editor'))root.querySelectorAll('[data-closed-state]').forEach(n=>n.remove());
  for(const [key,day] of Object.entries(data)){
   const cell=root.querySelector('td[data-date="'+day.date+'"] .bf-date-events');if(!cell)continue;
   if(day.closed && root.hasAttribute('data-calendar-editor')){
    const lock=node('div','','bf-note');lock.dataset.closedState=day.state;
    const link=node('a','Completed PODs ('+day.closed.pods+')');
    link.href='/binflow/pods?'+new URLSearchParams({view:'signed',state:day.state,date:day.date});
    lock.append(node('strong',day.state+' · Day locked'),document.createElement('br'),link);
    if(root.hasAttribute('data-admin-transfers')) lock.append(node('br',''), 'Admin can move outstanding jobs.');
    cell.before(lock);
    cell.querySelectorAll('[data-drag-state="'+day.state+'"]').forEach(n=>n.remove());
   }
   const details=node('details','','bf-calendar-progress');details.dataset.progressKey=key;details.open=opened.has(key);
   const summary=node('summary','');
   summary.append(node('span',(root.dataset.state?'':day.state+' · ')+day.entries.length+(day.entries.every(entry=>entry.bin_rollout)?(day.entries.length===1?' bin roll-out stop':' bin roll-out stops'):' pickups'),'bf-progress-total'));
   const counts=node('span','','bf-progress-counts');
   for(const status of Object.keys(labels)){
    const count=day.counts[status] || 0;
    if(status==='needs_allocation' && !count)continue;
    const badge=node('span',symbols[status]+' '+count,'bf-progress-chip is-'+status+(count?'':' is-zero'));
    badge.title=count+' '+labels[status].toLowerCase();badge.setAttribute('aria-label',badge.title);counts.append(badge);
   }
   summary.append(counts);details.append(summary);
   const list=node('ul','');
   for(const entry of day.entries){
    const row=node('li',''),icon=node('span',symbols[entry.status],'bf-progress-chip is-'+entry.status);
    icon.title=labels[entry.status];icon.setAttribute('aria-label',labels[entry.status]);row.append(icon);
    const link=entry.job_id && !root.hasAttribute('data-calendar-readonly');
    const name=node(link?'a':'span',(entry.calendar_label || entry.title)+(entry.driver_name?' · Driver · '+entry.driver_name:''));name.dataset.recordText='';name.title=labels[entry.status]+' · '+entry.note;
    if(link)name.href='/binflow/pickups/'+entry.job_id;
    name.dataset.noIcon='';
    if(entry.status==='completed'||entry.status==='cancelled'){
     const outcome=node('span',labels[entry.status],'bf-stop-result is-'+entry.status);
     name.prepend(outcome);
    }
    if(entry.bin_lines || (root.hasAttribute('data-calendar-editor') && entry.status!=='cancelled')){
     const info=node('div','','bf-progress-client');info.append(name);
     for(const line of entry.bin_lines || [])info.append(node('span',line.label+' · '+line.detail));
     if(!entry.bin_lines?.length)info.append(node('span','Bin quantities to confirm'));
     row.append(info);
    }else row.append(name);
    list.append(row);
   }
   details.append(list);
   const card=[...cell.querySelectorAll('.bf-cal-event')].find(n=>n.dataset.state===day.state);
   if(card)card.after(details);else cell.append(details);
  }
 }
 async function readDays(first,last){
  const url=new URL(root.dataset.progressUrl,location.origin);
  url.searchParams.set('first',first);url.searchParams.set('last',last);
  url.searchParams.set('state',root.dataset.state||'');
  const response=await fetch(url,{headers:{Accept:'application/json'},cache:'no-store'});
  if(!response.ok)throw Error();
  return (await response.json()).days;
 }
 async function refresh(){
  if(document.hidden)return;
  if(busy){refreshAgain=true;return;}
  busy=true;
  try{
   const {first,last}=root.dataset;
   const extra=panel && !panel.hidden && panel.dataset.progressDate;
   // Previous/next inside the open panel can navigate outside the displayed week.
   const [grid,other]=await Promise.all([readDays(first,last),
    extra && (extra<first||extra>last) ? readDays(extra,extra) : {}]);
   data={...grid,...other};draw();
   updated.textContent='Live · '+new Date().toLocaleTimeString('en-AU',{hour:'2-digit',minute:'2-digit'});
  }catch(_){updated.textContent='Progress unavailable — retrying';}
  finally{busy=false;if(refreshAgain){refreshAgain=false;refresh();}}
 }
 root.addEventListener('calendar-progress-redraw',draw);
 root.addEventListener('calendar-progress-refresh',refresh);
 document.addEventListener('visibilitychange',refresh);window.addEventListener('focus',refresh);
 setInterval(refresh,20000);refresh();
})();
