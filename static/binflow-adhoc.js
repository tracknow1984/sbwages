'use strict';
(() => {
  const form = document.querySelector('[data-adhoc]');
  const items = form.querySelector('[data-items]');
  function refresh() {
    const rows = items.querySelectorAll('[data-item]');
    rows.forEach((row, index) => {
      row.querySelector('legend').textContent = 'Item ' + (index + 1);
      const bin = row.querySelector('[name=kind]').value === 'Bin';
      const size = row.querySelector('[name=size]');
      row.querySelector('[data-size]').hidden = !bin;
      size.required = bin;
      if (!bin) size.value = '';
      row.querySelector('[data-remove]').hidden = rows.length === 1;
    });
  }
  items.addEventListener('change', refresh);
  items.addEventListener('click', event => {
    if (event.target.matches('[data-remove]') && items.children.length > 1) {
      event.target.closest('[data-item]').remove();
      refresh();
    }
  });
  form.querySelector('[data-add]').addEventListener('click', () => {
    items.append(form.querySelector('template').content.cloneNode(true));
    refresh();
    items.lastElementChild.querySelector('select').focus();
  });
  refresh();
})();
