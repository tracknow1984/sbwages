'use strict';
const form=document.getElementById('pod-filters');
if(form){
  const period=form.elements.period, date=form.elements.date, month=form.elements.month;
  const dateField=document.getElementById('pod-date-field'), monthField=document.getElementById('pod-month-field');
  function sync(){
    const monthly=period.value==='month';
    dateField.hidden=monthly; monthField.hidden=!monthly;
    date.disabled=monthly; month.disabled=!monthly;
    date.required=!monthly; month.required=monthly;
  }
  period.addEventListener('change',()=>{
    if(period.value==='month' && date.value) month.value=date.value.slice(0,7);
    else if(month.value && date.disabled) date.value=month.value+'-01';
    sync();
  });
  sync();
}
function revealWarehouse(){
  if(['#pending-weigh-ins','#weekly-pods'].includes(location.hash)){
    const details=document.getElementById('pod-warehouse-tools');
    if(details){details.open=true;document.querySelector(location.hash)?.scrollIntoView({block:'start'});}
  }
}
window.addEventListener('hashchange',revealWarehouse);revealWarehouse();
