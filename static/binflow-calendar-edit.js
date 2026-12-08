'use strict';
(() => {
  const root = document.querySelector('[data-calendar-editor], [data-calendar-readonly]');
  if (!root) return;
  const editable = root.hasAttribute('data-calendar-editor');
  const adminTransfers = editable && root.hasAttribute('data-admin-transfers');
  let opener = null;
  const panel = document.getElementById('calendar-expanded-day');
  const moveDialog = document.getElementById('calendar-stop-move');
  const message = root.querySelector('[data-calendar-message]');
  const weeks = new Map(), loading = new Map();
  let moves = [], dragged = null, expanded = null, movingStop = null, saving = false;
  let openSequence = 0, actionPending = false;
  const el = (tag, text, css) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (css) node.className = css;
    return node;
  };
  const button = (text, action, css = 'secondary') => {
    const node = el('button', text, css); node.type = 'button';
    node.addEventListener('click', action); return node;
  };
  const stopTitle = item => [item.calendar_label || item.title, item.calendar_reference, item.driver_name && 'Driver · '+item.driver_name].filter(Boolean).join(' · ');
  const iso = date => date.toISOString().slice(0, 10);
  const shift = (day, count) => { const d = new Date(day + 'T12:00:00Z'); d.setUTCDate(d.getUTCDate() + count); return iso(d); };
  const monday = day => { const d = new Date(day + 'T12:00:00Z'); return shift(day, -((d.getUTCDay() + 6) % 7)); };
  const identity = (state, day) => state + ':' + monday(day);
  const dateLabel = day => new Intl.DateTimeFormat('en-AU', {weekday:'long',day:'numeric',month:'short',timeZone:'UTC'}).format(new Date(day+'T12:00:00Z'));
  const dayAt = (state, day) => weeks.get(identity(state,day))?.plan.days.find(d => d.date === day);
  const outstanding = (week, day) => {
    const scheduled = new Set(week.plan.days.flatMap(d=>d.items).map(i=>i.profile_id).filter(Boolean));
    return (week.plan.backlog||[]).filter(item=>item.date===day&&!scheduled.has(item.profile_id));
  };
  const say = (text, error = false) => {
    message.textContent = text; message.classList.toggle('is-error', error);
    const panelError = panel.querySelector('[data-expanded-error]');
    panelError.hidden = !error; panelError.textContent = error ? text : '';
  };
  const changed = () => {
    if (!editable) return;
    const optimise = panel.querySelector('[data-day-optimise]');
    if (expanded && optimise) {
      const day = dayAt(expanded.state, expanded.day);
      optimise.title = moves.length ? 'Save or undo your manual moves before optimising.' : 'Optimise and save this day';
      optimise.disabled = saving || actionPending || Boolean(moves.length) || lockedDay(expanded.state, expanded.day)
        || !day || day.items.filter(i => i.kind === 'job' || i.kind === 'visit').length < 2;
    }
    panel.querySelectorAll('[data-whole-day-move] button, [data-whole-day-target]').forEach(control => {
      control.disabled = saving || actionPending;
    });
    moveDialog.querySelectorAll('select,input,button').forEach(control => { control.disabled = saving; });
    if(moveDialog.open && !moveDialog.querySelector('[data-stop-position]').dataset.ready){
      moveDialog.querySelector('[type=submit]').disabled=true;
    }
    document.querySelectorAll('[data-calendar-save]').forEach(b => { b.disabled = saving || actionPending || !moves.length; });
    root.querySelector('[data-calendar-undo]').disabled = saving || actionPending || !moves.length;
  };
  async function ensure(state, day) {
    if (weeks.has(identity(state, day))) return;
    const first = day >= root.dataset.first && day <= root.dataset.last ? root.dataset.first : day;
    const last = first === root.dataset.first ? root.dataset.last : day;
    const cacheKey = state + ':' + first + ':' + last;
    if (!loading.has(cacheKey)) {
      const url = new URL(root.dataset.loadUrl, location.origin);
      url.searchParams.set('state', state); url.searchParams.set('first', first); url.searchParams.set('last', last);
      loading.set(cacheKey, (async () => {
        const response = await fetch(url, {headers:{Accept:'application/json'}});
        const result = await response.json().catch(() => ({error:'Your session expired. Reload the calendar.'}));
        if (!response.ok) throw Error(result.error || 'Unable to load the calendar.');
        for (const week of result.weeks) if (!weeks.has(week.key)) {
          if (editable) week.original = structuredClone(week.plan);
          weeks.set(week.key, week);
        }
      })().finally(() => loading.delete(cacheKey)));
    }
    await loading.get(cacheKey);
    if (!weeks.has(identity(state,day))) throw Error('Choose a date from 26 October 2026 onwards.');
  }
  function lockedDay(state,day){
    return Boolean(weeks.get(identity(state,day))?.closed?.[day] ||
      root.querySelector('td[data-date="'+day+'"] [data-closed-state="'+state+'"]'));
  }
  function apply(op) {
    const a = dayAt(op.state,op.source), b = dayAt(op.state,op.target);
    if ((lockedDay(op.state,op.source) || lockedDay(op.state,op.target)) &&
        (!adminTransfers || op.source===op.target)) throw Error('This day is completed and locked. Choose another date.');
    if (!a || !b) throw Error('Load both dates before moving work.');
    const crossWeek = monday(op.source) !== monday(op.target);
    if (op.kind === 'day') {
      [a.items,b.items] = [b.items,a.items]; [a.notes,b.notes] = [b.notes,a.notes];
      if (crossWeek) for (const [label,day] of [['a',a],['b',b]]) day.items.forEach((item,n) => {item.id='cal-'+op.uid+'-'+label+n;});
    } else {
      const index = a.items.findIndex(i => i.id === op.item_id);
      if (index < 0) throw Error('That stop has changed. Reopen the day.');
      const [item] = a.items.splice(index,1);
      if (op.kind === "cancel") { a.estimate_valid=false; return; }
      const before = b.items.findIndex(i => i.id === op.before);
      if (crossWeek) item.id='cal-'+op.uid+'-item';
      b.items.splice(before < 0 ? b.items.length : before,0,item);
    }
    a.estimate_valid = b.estimate_valid = false;
  }
  function validateDay(day) {
    const visits = new Set(), jobs = new Set(); let baling = 0;
    for (const i of day.items) {
      if (i.kind === 'visit') {
        if (visits.has(i.profile_id)) throw Error('This client already has a visit on that date. Choose another day.');
        visits.add(i.profile_id);
      }
      if (i.kind === 'job') jobs.add(i.site_id);
      if (i.kind === 'baling' && ++baling > 1) throw Error('That day already has a baling block. Swap the whole days instead.');
    }
    if (day.items.some(i => i.kind === 'visit' && jobs.has(i.site_id))) throw Error('That date already has a job for this client. Expand that day to review its existing stop.');
    if (day.items.length > 100) throw Error('A day can contain at most 100 stops.');
  }
  function rebuild() {
    for (const week of weeks.values()) week.plan=structuredClone(week.original);
    moves.forEach(apply);
  }
  async function stage(op) {
    if (saving || actionPending) return false;
    if (op.source === op.target && (op.kind === 'day' || op.item_id === op.before)) return false;
    if (moves.length >= 200) {say('Save your current changes before making more moves.', true); return false;}
    actionPending=true;changed();
    try {
      await ensure(op.state, op.source); await ensure(op.state, op.target);
      op.uid=crypto.randomUUID().replaceAll('-','');
      const wed=d=>dayAt(op.state,d)?.baling_reserved;
      const sourceItem=dayAt(op.state,op.source).items.find(i=>i.id===op.item_id);
      if(op.source!==op.target && ((op.kind==='day' && (wed(op.source)||wed(op.target))) || (sourceItem?.kind==='baling' && wed(op.source)) || wed(op.target))) throw Error('Wednesday is reserved for mandatory Warehouse baling day. Choose another date.');
      apply(op);
      if (op.source !== op.target) {
        validateDay(dayAt(op.state,op.source)); validateDay(dayAt(op.state,op.target));
      }
      moves.push(op);draw();
      say(moves.length+' unsaved '+(moves.length===1?'move':'moves')+'. Review the dates, then Save changes.');
      return true;
    } catch (error) { rebuild();draw();say(error.message || 'Unable to move this work.',true);return false; }
    finally {actionPending=false;changed();}
  }
  function grip(state,day,item) {
    const node=button(item?'⠿ Drag stop':'⠿ Move '+state+' day',()=>item?openMove(state,day,item.id):openDay(state,day),item?'bf-stop-grip':'bf-day-grip');
    node.draggable=true;node.dataset.dragState=state;node.dataset.dragDate=day;
    if(item)node.dataset.dragItem=item.id;
    node.setAttribute('aria-label',item?'Move '+stopTitle(item):'Move whole '+state+' day '+day);
    return node;
  }
  function draw() {
    const dirtyDates=new Set(moves.flatMap(op=>[op.state+':'+op.source,op.state+':'+op.target]));
    for(const week of weeks.values()) for(const day of week.plan.days) {
      const cell=root.querySelector('td[data-date="'+day.date+'"]');if(!cell)continue;
      const list=cell.querySelector('.bf-date-events');
      list.querySelectorAll('[data-state="'+week.state+'"], [data-drag-state="'+week.state+'"]').forEach(n=>n.remove());
      const pending=outstanding(week,day.date);
      if(!day.items.length&&!pending.length)continue;
      const card=button('',()=>openDay(week.state,day.date),'bf-cal-event');
      card.dataset.state=week.state;card.setAttribute('aria-controls',panel.id);
      card.setAttribute('aria-label','Expand '+week.state+' '+dateLabel(day.date));
      card.classList.toggle('is-baling',day.items.every(i=>i.kind==='baling'));
      card.classList.toggle('bf-calendar-dirty',dirtyDates.has(week.state+':'+day.date));
      const top=el('span',undefined,'bf-cal-event-top');top.append(el('strong',week.state),el('span',dirtyDates.has(week.state+':'+day.date)?'Unsaved':week.status==='published'?'Published':'Draft','bf-cal-event-hours'));
      card.append(top,el('span',stopCount(day.items),'bf-cal-event-title'));
      const preview = el('span', undefined, 'bf-calendar-items-preview');
      preview.dataset.recordText = '';
      for (const [index, item] of day.items.slice(0, 3).entries()) {
        if(item.job_id)preview.append(resultBadge(item));
        preview.append(document.createTextNode(item.calendar_label || item.title));
        if (index + 1 < day.items.length) preview.append(el('br'));
      }
      if (day.items.length > 3) preview.append(el('small', '+' + (day.items.length - 3) + ' more'));
      card.append(preview);
      if(pending.length){card.classList.add('needs-attention');card.append(el('span',pending.length+' fixed visits need arrangement','bf-cal-event-warning'));}
      if(editable && (adminTransfers || !lockedDay(week.state,day.date))) {
        if(day.items.some(item=>item.kind!=='baling' && movable(item))){
          const move=el('button',root.dataset.state?'Move a job':'Move a job · '+week.state,'secondary bf-move-one');
          move.type='button';move.dataset.state=week.state;move.dataset.moveOne=day.date;
          move.setAttribute('aria-haspopup','dialog');list.append(move);
        }
        if(day.items.length && !day.baling_reserved && !lockedDay(week.state,day.date))list.append(grip(week.state,day.date));
      }
      list.append(card);
    }
    if(expanded)drawPanel();changed();
    root.dispatchEvent(new Event('calendar-progress-redraw'));
  }
  async function openDay(state,day) {
    if(saving || actionPending)return;
    if(panel.hidden) opener = document.activeElement;
    const sequence=++openSequence;
    try {
      say('Loading '+state+' day…');await ensure(state,day);
      if(sequence!==openSequence)return;
      if (expanded?.state !== state || expanded?.day !== day) {
        const result = panel.querySelector('[data-optimise-result]');
        if (result) result.hidden = true;
        const first = panel.querySelector('[data-keep-first]');
        if (first) first.checked = false;
      }
      expanded={state,day};panel.hidden=false;root.classList.add('has-expanded-day');root.classList.toggle('has-expanded-wide',panel.classList.contains('is-wide'));
      draw();say(!editable?'':moves.length?'Unsaved moves — Save changes when ready.':'Drag stops onto a date, or use Move to choose another date.');
      root.dispatchEvent(new Event('calendar-progress-refresh'));
      panel.querySelector('[data-expanded-close]').focus({preventScroll:true});
    } catch(error){say(error.message||'Unable to open this day.',true);}
  }
  function resultBadge(item) {
    const badge=el('span',undefined,'bf-stop-result');
    badge.dataset.resultJob=item.job_id;
    badge.dataset.outcome=item.calendar_outcome || '';
    badge.hidden=true;
    return badge;
  }
  function stopCount(items) {
    if(items.length && items.every(item=>item.bin_rollout)) return items.length+' bin roll-out '+(items.length===1?'stop':'stops');
    return items.length+' scheduled '+(items.length===1?'item':'items');
  }
  function showBins(card,lines) {
    const group=el('div',undefined,'bf-stop-bins');
    for(const line of lines){
      const row=el('div',undefined,'bf-stop-bins-row');
      row.dataset.binDirection=line.kind;
      row.append(el('span',line.label+' · '+line.total+(line.total===1?' bin':' bins')),
                 el('strong',line.detail));
      group.append(row);
    }
    if(!lines.length)group.append(el('span','Bin quantities to confirm','bf-muted'));
    card.append(group);
  }
  function drawPanel() {
    const {state,day:date}=expanded, day=dayAt(state,date), week=weeks.get(identity(state,date));
    panel.dataset.progressDate=date;
    document.getElementById('calendar-expanded-title').textContent=dateLabel(date);
    panel.querySelector('[data-expanded-state]').textContent=state+' · '+stopCount(day.items);
    panel.querySelector('[data-expanded-region]').value=state;
    panel.querySelector('[data-expanded-status]').textContent=(week.status==='published'?'Published to '+week.driver:'Draft · approval required')+' · '+(day.estimate_valid&&day.estimate_minutes?(day.estimate_minutes/60).toFixed(1)+'h original estimate':'Review route and working hours after changes');
    const hours = panel.querySelector('[data-expanded-hours]');
    if (hours) {
      const depots = week.hours?.[date] || [];
      hours.replaceChildren(...depots.map(h => {
        const row = el('div', undefined, 'bf-calendar-hours' + (h.heading ? '' : ' is-closed'));
        row.append(el('strong', h.heading || h.name), el('br'), h.label);
        if (h.heading) row.append(el('br'), el('small', h.name));
        if (h.override) row.append(el('small', ' · This week only'));
        return row;
      }));
      hours.hidden = !depots.length;
    }
    const closeDay = panel.querySelector('[data-close-state-day]');
    if (closeDay) {
      const link = new URL(closeDay.href);
      link.searchParams.set('state',state);
      link.searchParams.set('date',date);
      closeDay.href = link;
      closeDay.textContent = 'Close ' + state + ' day';
    }
    const locked=lockedDay(state,date);
    if(editable) {
      panel.querySelector('[data-whole-day-target]').value=date;
      panel.querySelector('[data-whole-day-move]').hidden=locked && (!adminTransfers || !day.items.every(movable));
      panel.querySelectorAll('[data-day-action]').forEach(control=>control.disabled=locked);
      if(locked) panel.querySelector('[data-expanded-status]').textContent=adminTransfers
        ? 'Day locked · Admin can transfer outstanding jobs. Work moved here stays off the finished run.'
        : 'Completed · Day locked';
    }
    panel.querySelector('[data-expanded-notes]').textContent=day.notes||'';
    const list=panel.querySelector('[data-expanded-stops]');list.replaceChildren();
    day.items.forEach((item,n)=>{
      const card=el('article',undefined,'bf-expanded-stop');card.dataset.stopId=item.id;card.dataset.recordText='';
      if (editable && (!locked || adminTransfers) && movable(item) && !(day.baling_reserved && item.kind==='baling')) card.append(grip(state,date,item));
      const heading=el('small','Stop '+(n+1)+(item.time?' · '+item.time:''));
      if(item.job_id)heading.append(resultBadge(item));
      const title=el('strong',stopTitle(item));
      if(editable && item.job_id) {
        const link=el('a',stopTitle(item));
        link.href='/binflow/pickups/'+item.job_id;
        link.dataset.noIcon='';
        title.replaceChildren(link);
      }
      card.append(heading,title,el('p',item.address));
      if(item.bin_lines)showBins(card,item.bin_lines);
      else if(editable && item.kind==='visit' && !item.detail && item.status!=='cancelled')showBins(card,[]);
      if(item.kind!=='visit' || !item.bin_lines)card.append(el('p',item.detail));
      if(item.notes)card.append(el('p',item.notes));
      list.append(card);
      if (!editable || (day.baling_reserved && item.kind==='baling')) return;
      if (item.calendar_outcome==='cancelled' && item.can_rebook) {
        const link=el('a','Reschedule cancelled job','button secondary');
        link.href='/binflow/cancelled-jobs?state='+state+'#cancelled-'+item.job_id;
        card.append(link);
      }
      if (!movable(item)) return;
      if (locked) {
        if (adminTransfers) card.append(button('Move job',()=>openMove(state,date,item.id),'primary'));
        return;
      }
      const actions=el('div',undefined,'bf-expanded-stop-actions');
      if(item.kind==='visit'){
        card.append(el('p','Needs bin allocation before this stop can be scanned.','bf-note'));
        const rollout=el('a','Book empty-bin delivery','button secondary');
        rollout.href='/binflow/pickups/new?'+new URLSearchParams({purpose:'empty_delivery',site:item.site_id,date,
          register_state:state,register_date:date});
        const pickup=el('a','Allocate collection','button secondary');
        pickup.href='/binflow/pickups/new?'+new URLSearchParams({purpose:'scheduled_pickup',site:item.site_id,date,state,calendar:'1'});
        if(!moves.length)actions.append(rollout,pickup);
      }
      const up=button('↑',()=>stage({kind:'item',state,source:date,target:date,item_id:item.id,before:day.items[n-1]?.id}));
      up.disabled=n===0;up.setAttribute('aria-label','Move '+stopTitle(item)+' earlier');
      const down=button('↓',()=>stage({kind:'item',state,source:date,target:date,item_id:item.id,before:day.items[n+2]?.id||null}));
      down.disabled=n===day.items.length-1;down.setAttribute('aria-label','Move '+stopTitle(item)+' later');
      if(movable(item)) actions.prepend(button(item.kind==='baling'?'Move block':'Move job',()=>openMove(state,date,item.id),'primary'));
      actions.append(up,down,button('Edit',()=>requestAction('edit',item.id)));actions.append(button('Cancel item',()=>{
        const reason=window.prompt('Cancel '+stopTitle(item)+' on '+date+'? Enter a reason, then Save changes.');
        if(reason===null)return;
        if(!reason.trim() || reason.trim().length>500){say('Enter a reason of 1–500 characters.',true);return;}
        stage({kind:'cancel',state,source:date,target:date,item_id:item.id,reason:reason.trim()});
      }));card.append(actions);
    });
    if(!day.items.length)list.append(el('p',editable?'No work scheduled. Drop a stop here or choose Add work.':'No work scheduled.','bf-muted'));
    const loads=panel.querySelector('[data-expanded-loads]');loads.replaceChildren();
    if(day.estimate_valid&&day.loads?.length){
      const details=el('details',undefined,'bf-week-loads');details.append(el('summary','Depot loads · '+day.loads.length));
      day.loads.forEach((load,n)=>{details.append(el('p','Load '+(n+1)+' · '+load.start+'–'+load.end));const stops=el('ul');load.stops.forEach(s=>stops.append(el('li',s.title+' · '+s.large+' × 1100L / '+s.small+' × 240L')));details.append(stops,el('p','Return to depot after this load.'));});loads.append(details);
    }
    for(const pending of outstanding(week,date))loads.append(el('p',pending.title+' · Needs arrangement: '+pending.reason,'bf-note'));
  }
  function movable(item) {
    return item.kind!=='job' || (!item.calendar_outcome && item.status==='scheduled');
  }
  async function openMove(state,source,item_id) {
    if(saving||actionPending)return;
    if(moves.length)return say('Save or undo your other changes before moving a job.',true);
    actionPending=true;changed();
    try {
      await ensure(state,source);
      if(!adminTransfers && lockedDay(state,source))throw Error('This day is completed and locked.');
      const day=dayAt(state,source);
      const choices=day.items.flatMap((item,n)=>movable(item) && (item.kind!=='baling' || item.id===item_id && !day.baling_reserved)
        ? [new Option([n+1,item.calendar_reference,item.calendar_label||item.title].filter(Boolean).join(' · '),item.id)] : []);
      if(!choices.length)throw Error('There are no movable jobs on this day.');
      movingStop={state,source};
      moveDialog.querySelector('[data-move-source]').textContent=state+' · From '+dateLabel(source)+' '+source.slice(0,4);
      const select=moveDialog.querySelector('[data-move-item]');
      select.replaceChildren(new Option('Choose a job',''),...choices);
      select.value=item_id || (choices.length===1?choices[0].value:'');
      moveDialog.querySelector('[data-stop-target]').value=source;
      moveDialog.showModal();
      updatePositions();
    } catch(error){say(error.message,true);}
    finally{actionPending=false;changed();}
  }
  let positionRequest=0;
  async function updatePositions() {
    const version=++positionRequest;
    const {state,source}=movingStop;
    const selected=moveDialog.querySelector('[data-move-item]').value;
    const item=dayAt(state,source).items.find(i=>i.id===selected);
    const input=moveDialog.querySelector('[data-stop-target]');
    const target=input.value;
    const position=moveDialog.querySelector('[data-stop-position]');
    const status=moveDialog.querySelector('[data-move-status]');
    const error=moveDialog.querySelector('[data-move-error]');
    const submit=moveDialog.querySelector('[type=submit]');
    moveDialog.querySelector('[data-move-title]').textContent=item?[stopTitle(item),item.address].filter(Boolean).join(' · '):'';
    position.replaceChildren();delete position.dataset.ready;
    submit.disabled=true;submit.textContent='Move job';error.textContent='';status.textContent='';
    if(!input.validity.valid || !item)return;
    status.textContent='Checking destination…';
    try{
      await ensure(state,target);
      if(version!==positionRequest)return;
      const day=dayAt(state,target),sameDay=source===target;
      if(lockedDay(state,target) && (!adminTransfers || sameDay))throw Error('Choose a different date to transfer this job.');
      if(!sameDay && day.baling_reserved)throw Error('Wednesday is reserved for warehouse baling. Choose another date.');
      const others=day.items.filter(i=>!sameDay || i.id!==selected);
      position.replaceChildren(...others.map((i,n)=>new Option((n+1)+' · Before '+stopTitle(i),i.id)),
        new Option((others.length+1)+' · '+(others.length?'Last stop':'First stop'),''));
      position.selectedIndex=sameDay?day.items.indexOf(item):others.length;
      position.dataset.ready=target;submit.disabled=false;
      const week=weeks.get(identity(state,target));
      const destination=dateLabel(target)+' '+target.slice(0,4)+' · ';
      if(lockedDay(state,target)){
        status.textContent=destination+'Admin transfer to a locked day. Saved for planning only. The finished run stays closed.';
        submit.textContent='Move to locked day';
      }else if(week.status==='published'){
        status.textContent=destination+'Published week. Saving updates the run for '+(week.driver||'the assigned driver')+' immediately.';
        if(weeks.get(identity(state,source)).status!=='published')submit.textContent='Move and publish';
      }else status.textContent=destination+'Only the selected job moves. The week stays in draft.';
    }catch(e){
      if(version===positionRequest){status.textContent='';error.textContent=e.message;}
    }
  }
  function requestAction(action,item) {
    document.dispatchEvent(new CustomEvent('bf-calendar-action',{detail:{action,item,state:expanded.state,date:expanded.day,fromDay:true}}));
  }
  root.addEventListener('click',event=>{
    const one=event.target.closest('[data-move-one]');
    if(one && editable)return openMove(one.dataset.state,one.dataset.moveOne);
    const expand=event.target.closest('[data-expand-date]');
    if(expand)openDay(expand.dataset.expandState||root.dataset.state||expanded?.state||'QLD',expand.dataset.expandDate);
    const handle=event.target.closest('[data-drag-date]');
    // Server-rendered day handles do not yet have a direct click listener.
    if(handle&&!weeks.has(identity(handle.dataset.dragState,handle.dataset.dragDate)))openDay(handle.dataset.dragState,handle.dataset.dragDate);
  });
  panel.querySelector('[data-expanded-close]').addEventListener('click',()=>{
    openSequence++;expanded=null;panel.hidden=true;root.classList.remove('has-expanded-day','has-expanded-wide');
    const focusTarget = opener?.isConnected ? opener : root.querySelector('[data-expand-date]');
    focusTarget?.focus({preventScroll:true});
  });
  panel.querySelector('[data-expanded-wide]').addEventListener('click',event=>{
    const wide=panel.classList.toggle('is-wide');event.currentTarget.setAttribute('aria-pressed',String(wide));event.currentTarget.textContent=wide?'Compact':'Expand';root.classList.toggle('has-expanded-wide',wide);
  });
  panel.querySelector('[data-expanded-previous]').addEventListener('click',()=>openDay(expanded.state,shift(expanded.day,-1)));
  panel.querySelector('[data-expanded-next]').addEventListener('click',()=>openDay(expanded.state,shift(expanded.day,1)));
  panel.querySelector('[data-expanded-region]').addEventListener('change',event=>openDay(event.target.value,expanded.day));
  const loadSelectedState = () => {
    if(root.dataset.state && root.dataset.last >= '2026-10-26') {
      ensure(root.dataset.state,root.dataset.last).then(draw).catch(error=>say(error.message,true));
    }
  };
  if (!editable) {
    loadSelectedState();
    return;
  }
  const summary = document.querySelector('[data-summary-dialog]');
  const region = summary.querySelector('[data-summary-state]');
  const content = summary.querySelector('[data-summary-body]');
  const status = summary.querySelector('[data-summary-status]');
  let summaryRequest;
  async function showSummary() {
    summaryRequest?.abort();
    content.replaceChildren();
    if (!region.value) {
      status.textContent = 'Select a state to see its truck runs and the time left in the day.';
      return;
    }
    const controller = new AbortController();
    summaryRequest = controller;
    status.textContent = 'Checking bookings and estimating depot round trips…';
    const form = new FormData();
    form.set('csrf',root.querySelector('[data-calendar-csrf]').value);
    form.set('date',summary.dataset.date);
    form.set('state',region.value);
    try {
      const response = await fetch(summary.dataset.url,{method:'POST',body:form,signal:controller.signal,headers:{Accept:'application/json'}});
      const result = await response.json();
      if (controller.signal.aborted) return;
      if (!response.ok || !result.html) throw Error(result.error || 'Summary unavailable.');
      status.textContent = '';
      content.innerHTML = result.html;
    } catch (error) {
      if (!controller.signal.aborted) status.textContent = 'Could not load the summary. Close and retry or refresh the calendar.';
    }
  }
  document.querySelectorAll('[data-day-summary]').forEach(button=>button.addEventListener('click',()=>{
    if (saving || actionPending || moves.length) return say('Save or undo your changes before checking the day summary.',true);
    const day = button.dataset.daySummary || expanded.day;
    summary.dataset.date = day;
    region.value = button.dataset.daySummary ? root.dataset.state : expanded.state;
    summary.querySelector('h2').textContent = dateLabel(day) + ' ' + day.slice(0,4);
    summary.showModal();
    showSummary();
  }));
  region.addEventListener('change',showSummary);
  summary.querySelector('[data-summary-close]').addEventListener('click',()=>summary.close());
  summary.addEventListener('close',()=>summaryRequest?.abort());
  const optimiseButton = panel.querySelector('[data-day-optimise]');
  optimiseButton.addEventListener('click', async () => {
    if (saving || actionPending || moves.length || !expanded) return;
    const {state, day} = expanded;
    const form = new FormData();
    form.set('csrf', root.querySelector('[data-calendar-csrf]').value);
    form.set('state', state);
    form.set('date', day);
    form.set('token', weeks.get(identity(state, day)).token);
    form.set('keep_first', panel.querySelector('[data-keep-first]').checked ? '1' : '0');
    const status = panel.querySelector('[data-optimise-result]');
    status.hidden = false;
    status.textContent = 'Calculating the stop order…';
    saving = true;
    changed();
    try {
      const response = await fetch(optimiseButton.dataset.url, {method:'POST',body:form,headers:{Accept:'application/json'}});
      const result = await response.json().catch(() => ({error:'Refresh the calendar to check the saved order.'}));
      if (!response.ok || result.error) throw Error(result.error || 'The day could not be optimised.');
      status.textContent = result.message;
      if (result.changed) {
        sessionStorage.setItem('bf-calendar-saved', result.message);
        sessionStorage.setItem('bf-calendar-expanded', JSON.stringify({state,day,optimised:true,
          keepFirst:panel.querySelector('[data-keep-first]').checked}));
        location.reload();
      }
    } catch (error) {
      status.textContent = error.message || 'Connection failed. Refresh the day to check the saved order.';
    } finally {
      saving = false;
      changed();
    }
  });
  panel.querySelectorAll('[data-day-action]').forEach(b=>b.addEventListener('click',()=>requestAction(b.dataset.dayAction)));
  document.addEventListener('bf-calendar-before-action',event=>{
    if(saving||actionPending||moves.length){event.preventDefault();say('Save or undo your calendar moves before editing work or using Calendar options.',true);}
  });
  document.addEventListener('dragstart',event=>{
    const handle=event.target.closest('[data-drag-state]');
    if(!handle||saving||actionPending){if(handle)event.preventDefault();return;}
    dragged={state:handle.dataset.dragState,source:handle.dataset.dragDate,kind:handle.dataset.dragItem?'item':'day'};
    if(handle.dataset.dragItem)dragged.item_id=handle.dataset.dragItem;
    event.dataTransfer.setData('text/plain',JSON.stringify(dragged));event.dataTransfer.effectAllowed='move';
  });
  const clearDrop=()=>document.querySelectorAll('.bf-calendar-drop,.bf-stop-drop').forEach(n=>n.classList.remove('bf-calendar-drop','bf-stop-drop'));
  document.addEventListener('dragend',()=>{dragged=null;clearDrop();});
  root.addEventListener('dragover',event=>{
    const cell=event.target.closest('td[data-date]');
    if(!dragged||!cell||cell.dataset.date<'2026-10-26')return;
    event.preventDefault();event.dataTransfer.dropEffect='move';clearDrop();cell.classList.add('bf-calendar-drop');
  });
  root.addEventListener('dragleave',event=>{if(!root.contains(event.relatedTarget))clearDrop();});
  root.addEventListener('drop',event=>{
    const cell=event.target.closest('td[data-date]');if(!dragged||!cell)return;
    event.preventDefault();const op={...dragged,target:cell.dataset.date};dragged=null;clearDrop();stage(op);
  });
  const stopList=panel.querySelector('[data-expanded-stops]');
  stopList.addEventListener('dragover',event=>{
    if(!dragged||dragged.kind!=='item'||dragged.state!==expanded.state)return;
    event.preventDefault();clearDrop();event.target.closest('[data-stop-id]')?.classList.add('bf-stop-drop');
  });
  stopList.addEventListener('drop',event=>{
    if(!dragged||dragged.kind!=='item'||dragged.state!==expanded.state)return;
    event.preventDefault();const op={...dragged,target:expanded.day,before:event.target.closest('[data-stop-id]')?.dataset.stopId||null};
    dragged=null;clearDrop();stage(op);
  });
  panel.querySelector('[data-whole-day-move]').addEventListener('submit',async event=>{
    event.preventDefault();
    if (!expanded || saving || actionPending) return;
    if (moves.length) return say('Save or undo your other changes before moving a whole day.',true);
    const {state,day:source}=expanded;
    const target=panel.querySelector('[data-whole-day-target]').value;
    if (source===target) return say('Choose a different destination date.',true);
    const kind=event.submitter?.value==='day'?'day':'move_day';
    await save({kind,state,source,target,uid:crypto.randomUUID().replaceAll('-','')});
  });
  moveDialog.querySelector('[data-stop-target]').addEventListener('input',updatePositions);
  moveDialog.querySelector('[data-stop-target]').addEventListener('change',event=>{
    if(moveDialog.querySelector('[data-stop-position]').dataset.ready!==event.target.value)updatePositions();
  });
  moveDialog.querySelector('[data-move-item]').addEventListener('change',updatePositions);
  moveDialog.addEventListener('cancel',event=>{if(saving)event.preventDefault();});
  moveDialog.querySelector('[data-stop-move-form]').addEventListener('submit',async event=>{
    event.preventDefault();
    if(saving||actionPending||!movingStop)return;
    const {state,source}=movingStop;
    const item_id=moveDialog.querySelector('[data-move-item]').value;
    const target=moveDialog.querySelector('[data-stop-target]').value;
    const position=moveDialog.querySelector('[data-stop-position]');
    const error=moveDialog.querySelector('[data-move-error]');
    if(!item_id || position.dataset.ready!==target){
      if(!error.textContent)error.textContent='Wait for the destination to load, then try again.';
      return;
    }
    if(source===target && dayAt(state,source).items[position.selectedIndex]?.id===item_id){
      error.textContent='Choose another date or a different stop position.';return;
    }
    error.textContent='';
    await save({kind:'item',state,source,target,item_id,before:position.value||null,uid:crypto.randomUUID().replaceAll('-','')});
  });
  root.querySelector('[data-calendar-undo]').addEventListener('click',()=>{
    if(saving||actionPending)return;moves.pop();rebuild();draw();say(moves.length?'Last move undone. Remaining changes are unsaved.':'All moves undone. The saved schedule is unchanged.');
  });
  async function save(directMove=null) {
    if(saving||actionPending||(!directMove&&!moves.length))return;
    saving=true;changed();root.setAttribute('aria-busy','true');panel.classList.add('is-saving');
    say(directMove?'Saving the new date…':'Saving all calendar moves…');
    try{
      // A direct move never changes the preview until the server commits both weeks.
      if(directMove) await ensure(directMove.state,directMove.target);
      const operations=directMove?[directMove]:moves;
      const tokens={};
      for(const op of operations)for(const day of [op.source,op.target]){
        const key=identity(op.state,day);
        tokens[key]=weeks.get(key).token;
      }
      const form=new FormData();
      form.set('csrf',root.querySelector('[data-calendar-csrf]').value);
      form.set('moves',JSON.stringify(operations));form.set('tokens',JSON.stringify(tokens));
      const response=await fetch(root.dataset.saveUrl,{method:'POST',body:form,headers:{Accept:'application/json'}});
      const result=await response.json().catch(()=>({error:'Your session expired or the server could not save. Reload to check the schedule.'}));
      if(!response.ok||!result.message)throw Error(result.error||'The calendar could not be saved.');
      moves=[];
      const focus=directMove?{state:directMove.state,day:directMove.target,moved:true}:expanded;
      if(directMove?.kind==='item'){
        focus.stop=monday(directMove.source)===monday(directMove.target)?directMove.item_id:'cal-'+directMove.uid+'-item';
      }
      sessionStorage.setItem('bf-calendar-saved',result.message);
      if(focus)sessionStorage.setItem('bf-calendar-expanded',JSON.stringify(focus));
      if(directMove){
        const url=new URL(location.href);
        url.searchParams.set('date',directMove.target);
        if(root.dataset.state)url.searchParams.set('state',directMove.state);
        location.assign(url.href);
      }else location.reload();
    }catch(error){
      const reason=error instanceof TypeError?'Connection lost. Reload to check whether the change was saved.':error.message;
      say(reason,true);
      if(moveDialog.open)moveDialog.querySelector('[data-move-error]').textContent=reason;
    }finally{saving=false;changed();root.removeAttribute('aria-busy');panel.classList.remove('is-saving');}
  }
  document.querySelectorAll('[data-calendar-save]').forEach(b=>b.addEventListener('click',()=>save()));
  window.addEventListener('beforeunload',event=>{if(moves.length){event.preventDefault();event.returnValue='';}});
  const saved=sessionStorage.getItem('bf-calendar-saved');if(saved){say(saved);sessionStorage.removeItem('bf-calendar-saved');}
  const restore=sessionStorage.getItem('bf-calendar-expanded');sessionStorage.removeItem('bf-calendar-expanded');
  if (restore) {
    try {
      const value = JSON.parse(restore);
      openDay(value.state,value.day).then(() => {
        if (saved) say(saved);
        if (value.stop) {
          const card=[...panel.querySelectorAll('[data-stop-id]')].find(n=>n.dataset.stopId===value.stop);
          if(card){card.classList.add('is-moved');card.scrollIntoView({block:'nearest'});}
        }
        if ((value.optimised || value.moved) && saved) {
          const status = panel.querySelector('[data-optimise-result]');
          status.textContent = saved;
          status.hidden = false;
          panel.querySelector('[data-keep-first]').checked = Boolean(value.keepFirst);
        }
      });
    } catch (_) { /* Ignore an obsolete view preference. */ }
  }
  else {
    const query = new URLSearchParams(location.search);
    const day = query.get('date') || '';
    if (editable && query.get('open_day') === '1' && root.dataset.state && /^\d{4}-\d{2}-\d{2}$/.test(day)) {
      openDay(root.dataset.state,day).then(() => { if (!panel.hidden) panel.scrollIntoView({block:'start'}); });
    } else loadSelectedState();
  }
})();
