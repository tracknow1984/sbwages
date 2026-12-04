'use strict';
(() => {
  const labels={moving:'Moving',stopped:'Stopped',current:'Current position',stale:'Awaiting GPS update',unavailable:'GPS position unavailable',unlinked:'GPS unit not linked'};
  const colours={moving:'#225bc0',stopped:'#168253',current:'#225bc0',stale:'#b7791f',unavailable:'#718096',unlinked:'#718096'};
  function hasPosition(unit) {
    return Number.isFinite(unit.latitude) && Number.isFinite(unit.longitude) && Math.abs(unit.latitude)<=90 && Math.abs(unit.longitude)<=180 && Number.isFinite(unit.position_time);
  }
  function addressLabel(unit) {
    if (!hasPosition(unit)) return '';
    return unit.address || (unit.addressPending ? 'Looking up street address…' : 'Street address unavailable');
  }
  function statusFor(unit,epoch,offline=false,staleSeconds=300) {
    if (!hasPosition(unit)) return unit.status==='unlinked'?'unlinked':'unavailable';
    if (offline || !unit.fresh || epoch-unit.position_time>staleSeconds || unit.position_time-epoch>60) return 'stale';
    return unit.speed===null || !Number.isFinite(unit.speed)?'current':unit.speed>0?'moving':'stopped';
  }
  // Test the age/offline rules independently of a browser or live tracking account.
  if (typeof module!=='undefined' && module.exports) module.exports={hasPosition,statusFor,addressLabel};
  if (typeof document==='undefined') return;
  const root=document.querySelector('[data-fleet-tracking]');
  if (!root) return;
  const find=selector=>root.querySelector(selector);
  const message=find('[data-tracking-message]'),content=find('[data-tracking-content]'),empty=find('[data-tracking-empty]');
  const note=find('[data-tracking-note]'),list=find('[data-fleet-list]'),updated=find('[data-tracking-updated]');
  const refreshButton=find('[data-tracking-refresh]'),fitButton=find('[data-tracking-fit]'),fenceToggle=find('[data-tracking-fences]');
  const mapElement=find('[data-fleet-map]');
  const googleFrame=find('[data-google-truck-map]');
  const addressCache=new Map();
  let googleTiles=false, streetView=false, baseLayer, viewportVersion=0;
  const centres={QLD:[-22.4,144.7,5],NSW:[-32.2,147,6],VIC:[-37,144.5,6],SA:[-30.5,135,5],WA:[-25.5,122,4],TAS:[-42,146.5,7],ACT:[-35.4,149.1,10],NT:[-19.5,133.5,5]};
  let map,markers=new Map(),cards=new Map(),fences,firstFit=true,selected=null,snapshot=null,receivedAt=0,offline=false,busy=false,sessionEnded=false,tileFailed=false,lastStates='';
  const element=(tag,text,className)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(className)node.className=className;return node;};
  const formatted=epoch=>new Date(epoch*1000).toLocaleString('en-AU',{timeZone:'Australia/Brisbane',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})+' AEST';
  function showNote() {
    const notes=[];
    if(tileFailed) notes.push('Map background is unavailable. Vehicle positions remain available in the list.');
    if(snapshot?.unlinked_count) notes.push(`${snapshot.unlinked_count} Wialon units need a truck link for state filtering and staff tracking. Use GPS settings to match them.`);
    note.textContent=notes.join(' ');note.hidden=!notes.length;
  }
  async function updateAttribution() {
    if(!googleTiles || !map) return;
    const version=++viewportVersion;
    const b=map.getBounds(),longitude=x=>((x+540)%360+360)%360-180;
    const args=new URLSearchParams({zoom:map.getZoom(),north:b.getNorth(),south:b.getSouth(),west:longitude(b.getWest()),east:longitude(b.getEast())});
    try {
      const r=await fetch(root.dataset.googleMap+'?'+args);
      if(!r.ok) return;
      const result=await r.json();
      if(version!==viewportVersion || !googleTiles || !baseLayer) return;
      const encoded=element('span',result.copyright || '').innerHTML;
      map.attributionControl.removeAttribution(baseLayer.options.attribution);
      baseLayer.options.attribution='Google Maps'+(encoded?' · '+encoded:'');
      map.attributionControl.addAttribution(baseLayer.options.attribution);
    } catch(_) {}
  }
  function showGoogleTruck(unit) {
    if(!unit || !hasPosition(unit)) return;
    const url='https://maps.google.com/maps?q='+encodeURIComponent(unit.latitude+','+unit.longitude)+'&z=17&output=embed';
    googleFrame.title=unit.name+' on Google Maps';
    if(googleFrame.getAttribute('src')!==url) googleFrame.src=url;
    googleFrame.hidden=false;mapElement.hidden=true;streetView=true;
  }
  function showOverview() {
    googleFrame.hidden=true;googleFrame.removeAttribute('src');mapElement.hidden=false;streetView=false;
    map?.invalidateSize();
  }
  function fallbackMap() {
    googleTiles=false;
    if(baseLayer) baseLayer.remove();
    baseLayer=window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{
      maxZoom:19,referrerPolicy:'origin',attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).on('tileerror',()=>{tileFailed=true;showNote();}).addTo(map);
    const unit=snapshot?.units.filter(hasPosition).sort((a,b)=>b.position_time-a.position_time)[0];
    if(unit) {select(unit.key);showGoogleTruck(unit);}
  }
  async function createMap() {
    if(map || !window.L) return;
    const centre=centres[root.dataset.state]||[-25.5,134,4];
    map=window.L.map(mapElement,{scrollWheelZoom:false}).setView(centre.slice(0,2),centre[2]);
    try {
      const r=await fetch(root.dataset.googleMap,{redirect:'error'});
      googleTiles=r.ok && (await r.json()).available;
    } catch(_) {googleTiles=false;}
    if(googleTiles) {
      baseLayer=window.L.tileLayer(root.dataset.googleMap+'/{z}/{x}/{y}',{maxZoom:20,attribution:'Google Maps'}).addTo(map);
      let failures=0,loaded=false;
      baseLayer.on('tileload',()=>{loaded=true;});
      baseLayer.on('tileerror',()=>{if(googleTiles && !loaded && ++failures>=3) fallbackMap();});
      map.on('moveend',updateAttribution);updateAttribution();
    } else {fallbackMap();}
    fences=window.L.layerGroup().addTo(map);
    new ResizeObserver(()=>map.invalidateSize()).observe(mapElement);
  }
  function fitFleet() {
    if(!map) return;
    const points=Array.from(markers.values()).map(marker=>marker.getLatLng());
    if(points.length) map.fitBounds(window.L.latLngBounds(points),{padding:[40,40],maxZoom:14});
  }
  function select(key,focusMap=false) {
    selected=key;
    cards.forEach((row,id)=>row.node.classList.toggle('is-selected',id===key));
    const marker=markers.get(key);
    if(focusMap && marker && !googleTiles){
      showGoogleTruck(snapshot.units.find(unit=>unit.key===key));return;
    }
    if(focusMap && marker) {map.setView(marker.getLatLng(),Math.max(map.getZoom(),13));marker.openPopup();}
  }
  function popup(unit,status) {
    const node=element('div',undefined,'bf-map-popup');
    node.append(element('strong',unit.name),element('span',labels[status]),element('span',unit.state||(root.hasAttribute('data-all-assets')?'Wialon asset':'Wialon unit · truck link needed')));
    node.append(element('strong',addressLabel(unit)));
    if(unit.speed!==null) node.append(element('span',(status==='stale'?'Last reported speed: ':'Speed: ')+Math.round(unit.speed)+' km/h'));
    if(unit.position_time) node.append(element('span','GPS '+formatted(unit.position_time)));
    if(status!=='stale' && unit.places.length) node.append(element('span',unit.places.join(' / ')));
    const link=element('a','Open location ↗');link.href='https://www.google.com/maps/search/?api=1&query='+encodeURIComponent(unit.latitude+','+unit.longitude);link.target='_blank';link.rel='noopener noreferrer';node.append(link);
    return node;
  }
  function clearFleet() {
    addressCache.clear();showOverview();markers.forEach(marker=>marker.remove());markers.clear();fences?.clearLayers();cards.clear();list.replaceChildren();selected=null;firstFit=true;
  }
  function showFences() {
    if(!fences || !snapshot) return;
    fences.clearLayers();
    if(!fenceToggle.checked) return;
    snapshot.geofences.forEach(fence=>{
      const colour=fence.kind==='warehouse'?'#7544a3':'#537a9c';
      const label=(fence.client_name?fence.client_name+' · ':'')+fence.name+' · '+fence.radius_m+' m';
      window.L.circle([fence.latitude,fence.longitude],{radius:fence.radius_m,color:colour,weight:1,fillOpacity:.09})
        .bindTooltip(element('span',label)).addTo(fences);
    });
  }
  function resolveAddresses(units) {
    const active=new Set();
    units.filter(hasPosition).forEach(unit=>{
      const point=unit.key+'|'+unit.latitude+','+unit.longitude;
      active.add(point);
      if(unit.address) return;
      const entry=addressCache.get(point);
      if(entry && entry.expires>Date.now()){unit.address=entry.address;unit.addressPending=entry.pending;return;}
      const pending={address:'',pending:true,expires:Date.now()+30000};
      addressCache.set(point,pending);unit.addressPending=true;
      const url=root.dataset.addressUrl.replace(/0$/,String(unit.unit_id))+(root.hasAttribute('data-all-assets')?'?all_assets=1':'');
      fetch(url,{redirect:'error',cache:'no-store'}).then(r=>r.ok?r.json():null).then(data=>{
        if(data && data.latitude===unit.latitude && data.longitude===unit.longitude) pending.address=data.address;
      }).catch(()=>{}).finally(()=>{
        if(addressCache.get(point)!==pending) return;
        pending.pending=false;pending.expires=Date.now()+(pending.address?3600000:120000);
        const current=snapshot?.units.find(u=>u.key===unit.key && u.latitude===unit.latitude && u.longitude===unit.longitude);
        if(current){current.address=current.address || pending.address;current.addressPending=false;renderUnits();}
      });
    });
    addressCache.forEach((_,point)=>{if(!active.has(point))addressCache.delete(point);});
  }
  function renderUnits() {
    if(!snapshot?.connected) return;
    const epoch=snapshot.server_time+(performance.now()-receivedAt)/1000;
    const seen=new Set();let live=0,stale=0;
    snapshot.units.forEach(unit=>{
      seen.add(unit.key);
      const status=statusFor(unit,epoch,offline,snapshot.stale_seconds);
      if(['moving','stopped','current'].includes(status)) live++;if(status==='stale')stale++;
      let row=cards.get(unit.key);
      if(!row) {
        row={node:element('article',undefined,'bf-fleet-card'),name:element('strong'),meta:element('small'),status:element('span'),address:element('span',undefined,'bf-fleet-address'),place:element('small'),time:element('small'),button:element('button','Show on map','secondary compact')};
        row.button.type='button';row.button.addEventListener('click',()=>select(unit.key,true));
        row.node.append(row.name,row.address,row.meta,row.status,row.place,row.time,row.button);list.append(row.node);cards.set(unit.key,row);
      }
      row.name.textContent=unit.name;row.address.textContent=addressLabel(unit);
      row.button.textContent=googleTiles?'Show on map':'Show on Google Maps';
      row.meta.textContent=unit.truck_id?unit.state+(unit.unit_name?' · '+unit.unit_name:''):(root.hasAttribute('data-all-assets')?'Wialon asset':'Wialon unit · truck link needed');
      row.status.className='bf-map-status '+status;
      row.status.textContent=labels[status]+(status==='moving'?' · '+Math.round(unit.speed)+' km/h':'');
      row.time.textContent=unit.position_time?'GPS '+formatted(unit.position_time):'No GPS timestamp available';
      row.place.textContent=status!=='stale'&&unit.places.length?unit.places.join(' / '):'';
      row.button.hidden=!map||!hasPosition(unit);
      row.node.classList.toggle('is-selected',selected===unit.key);
      if(map && hasPosition(unit)) {
        let marker=markers.get(unit.key);
        if(!marker) {
          marker=window.L.circleMarker([unit.latitude,unit.longitude],{radius:9,weight:3,fillOpacity:.95}).addTo(map);
          marker.bindTooltip(element('span',unit.name));marker.bindPopup(popup(unit,status));
          marker.on('click',()=>select(unit.key));markers.set(unit.key,marker);
        } else {marker.setLatLng([unit.latitude,unit.longitude]);marker.setTooltipContent(element('span',unit.name));marker.setPopupContent(popup(unit,status));}
        marker.setStyle({color:status==='stale'?'#805619':'#ffffff',fillColor:colours[status],dashArray:status==='stale'?'3 2':null});
      } else if(markers.has(unit.key)) {markers.get(unit.key).remove();markers.delete(unit.key);}
    });
    cards.forEach((row,key)=>{if(!seen.has(key)){row.node.remove();cards.delete(key);}});
    markers.forEach((marker,key)=>{if(!seen.has(key)){marker.remove();markers.delete(key);}});
    if(!snapshot.units.length && !list.querySelector('[data-empty-fleet]')) {const msg=element('p',root.dataset.state?'No linked trucks in this state yet.':'No vehicles available yet.', 'bf-pad');msg.dataset.emptyFleet='true';list.append(msg);}
    if(snapshot.units.length) list.querySelector('[data-empty-fleet]')?.remove();
    const error=offline?'Connection interrupted — showing last known positions.':snapshot.error;
    message.textContent=error || `${live} current · ${stale} stale · ${snapshot.units.length} ${root.hasAttribute('data-all-assets')?'assets':'vehicles'}`;
    updated.textContent=snapshot.last_success?'Last successful sync '+formatted(snapshot.last_success):'Waiting for the first GPS sync';
    if(streetView) {
      const unit=snapshot.units.find(u=>u.key===selected && hasPosition(u));
      if(unit) showGoogleTruck(unit);else showOverview();
    }
    fitButton.textContent=googleTiles?'Show fleet':'Fleet overview';
    fitButton.hidden=!map||!markers.size;
    if(firstFit && markers.size){fitFleet();firstFit=false;}
    lastStates=snapshot.units.map(unit=>statusFor(unit,epoch,offline,snapshot.stale_seconds)).join('|');
  }
  async function refresh() {
    if(busy || document.hidden || sessionEnded) return;
    busy=true;refreshButton.disabled=true;
    const controller=new AbortController(),timeout=window.setTimeout(()=>controller.abort(),28000);
    try {
      const response=await fetch(root.dataset.trackingUrl,{headers:{Accept:'application/json'},cache:'no-store',redirect:'manual',signal:controller.signal});
      if(response.status===401 || response.status===403 || response.type==='opaqueredirect') {
        clearFleet();snapshot=null;content.hidden=true;empty.hidden=true;sessionEnded=true;message.textContent='Sign in again to view fleet tracking.';return;
      }
      if(!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw new Error('Tracking unavailable');
      const data=await response.json();
      if(!Array.isArray(data.units)||!Array.isArray(data.geofences)||!Number.isFinite(data.server_time)) throw new Error('Invalid tracking data');
      snapshot=data;receivedAt=performance.now();offline=false;
      content.hidden=!data.connected;empty.hidden=data.connected;
      if(!data.connected) {clearFleet();message.textContent='Wialon is not connected yet.';fitButton.hidden=true;return;}
      await createMap();
      resolveAddresses(data.units);
      if(!map) {tileFailed=true;mapElement.textContent='Map unavailable. Use the vehicle list to check positions.';}
      showNote();showFences();renderUnits();map?.invalidateSize();
    } catch(_) {
      offline=true;
      if(snapshot?.connected) renderUnits();else message.textContent='Unable to load tracking. Check your connection and tap Refresh.';
    } finally {window.clearTimeout(timeout);busy=false;refreshButton.disabled=sessionEnded;}
  }
  refreshButton.addEventListener('click',refresh);fitButton.addEventListener('click',()=>{showOverview();fitFleet();});fenceToggle.addEventListener('change',()=>{if(streetView){showOverview();fitFleet();}showFences();});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden) refresh();});
  window.setInterval(refresh,30000);
  window.setInterval(()=>{
    if(!snapshot?.connected||document.hidden) return;
    const epoch=snapshot.server_time+(performance.now()-receivedAt)/1000;
    if(snapshot.units.map(unit=>statusFor(unit,epoch,offline,snapshot.stale_seconds)).join('|')!==lastStates) renderUnits();
  },5000);
  refresh();
})();
