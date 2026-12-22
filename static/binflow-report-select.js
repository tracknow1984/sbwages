'use strict';
document.querySelectorAll('[data-check-table]').forEach(toggle=>{
  const boxes=Array.from(toggle.closest('table').querySelectorAll('input[name=selected]'));
  toggle.addEventListener('change',()=>boxes.forEach(box=>{box.checked=toggle.checked;}));
  boxes.forEach(box=>box.addEventListener('change',()=>{
    toggle.checked=boxes.every(item=>item.checked);
    toggle.indeterminate=!toggle.checked && boxes.some(item=>item.checked);
  }));
});

const selectionCount = document.querySelector('[data-selection-count]');
if (selectionCount) {
  const form = selectionCount.closest('form');
  function updateCount() {
    const count = Array.from(form.elements).filter(input => input.name === 'selected' && input.checked).length;
    selectionCount.textContent = count + ' selected';
    form.querySelectorAll('button[name="format"]').forEach(button => { button.disabled = count === 0; });
  }
  document.addEventListener('change', event => {
    if (event.target.matches('input[name="selected"], [data-check-table]')) updateCount();
  });
  window.addEventListener('pageshow', updateCount);
  updateCount();
}

(() => {
  const note = document.querySelector('[data-xero-sync]');
  if (!note) return;
  const filters = document.querySelector('.invoice-filters');
  const initial = new URLSearchParams(new FormData(filters)).toString();
  let busy = false;
  async function check() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(note.dataset.xeroSync, {cache:'no-store', redirect:'error'});
      if (!response.ok) throw Error();
      const state = await response.json();
      note.textContent = state.message;
      if (state.revision && state.revision !== note.dataset.revision) {
        const active = document.querySelector('.bf-invoice-register input:checked, dialog[open], .invoice-more-pods[open], .invoice-pop:popover-open')
          || filters.contains(document.activeElement) || new URLSearchParams(new FormData(filters)).toString() !== initial;
        if (active) note.textContent += ' · Updates available. Refresh when ready.';
        else if (!document.hidden) location.reload();
      }
    } catch {
      note.textContent = 'Status check unavailable · Showing saved statuses';
    } finally { busy = false; }
  }
  setInterval(check, 30000);
  document.addEventListener('visibilitychange', check);
  window.addEventListener('pageshow', event => { if (event.persisted) check(); });
})();
