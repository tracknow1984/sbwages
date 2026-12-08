'use strict';
(() => {
  const rows = [...document.querySelectorAll('[data-hours-row]')].map(row => {
    const closed = row.querySelector('input[type=checkbox]');
    const times = [...row.querySelectorAll('input[type=time]')];
    const update = () => {
      const partial = !closed.checked && times.some(field => field.value);
      times.forEach(field => {
        field.disabled = closed.checked;
        field.required = partial;
      });
    };
    closed.addEventListener('change',update);
    times.forEach(field => field.addEventListener('input',update));
    const clear = row.querySelector('[data-clear-day]');
    clear.hidden = false;
    clear.addEventListener('click', () => {
      closed.checked = false;
      times.forEach(field => { field.value = ''; });
      update();
    });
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
