'use strict';
(() => {
  const rows = [...document.querySelectorAll('[data-hours-row]')].map(row => {
    const closed = row.querySelector('input[type=checkbox]');
    const times = [...row.querySelectorAll('input[type=time]')];
    const update = () => times.forEach(field => {
      field.disabled = closed.checked;
      field.required = !closed.checked;
    });
    closed.addEventListener('change',update);
    update();
    return {closed, times, update};
  });
  const copy = document.querySelector('[data-copy-hours]');
  if (!copy) return;
  copy.hidden = false;
  copy.addEventListener('click', () => {
    rows.slice(1,5).forEach(row => {
      row.closed.checked = rows[0].closed.checked;
      row.times.forEach((field,i) => { field.value = rows[0].times[i].value; });
      row.update();
    });
  });
})();
