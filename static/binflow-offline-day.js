'use strict';
(() => {
  let step;
  try { step = JSON.parse(sessionStorage.getItem('binflow.activeScan')); } catch (_) {}
  if (!step || step.page !== location.pathname + location.search ||
      !/^\/binflow\/driver\/\d+\/day$/.test(location.pathname)) return;
  if (step.dropoffPlan?.length) {
    const plan = document.querySelector('#offline-dropoff-plan');
    for (const [size, booked] of step.dropoffPlan) {
      const row = document.createElement('li');
      row.textContent = booked + ' × ' + size;
      plan.querySelector('ul').append(row);
    }
    plan.hidden = false;
  }
  if (step.arrivalPending) {
    document.querySelector('#instructions').textContent = 'Reconnect to confirm arrival and start scanning this stop.';
    window.addEventListener('online', () => location.reload());
    return;
  }
  if (step.path !== location.pathname + '/scan-bin') return;
  const form = document.querySelector('#offline-form');
  const meta = document.createElement('meta');
  meta.name = 'bf-scan-owner';
  meta.content = step.owner;
  document.head.append(meta);
  form.setAttribute('action', step.path);
  form.method = 'post';
  form.dataset.scanForm = '';
  form.dataset.guided = step.guided;
  for (const [name, value] of Object.entries(step.fields)) {
    const input = document.createElement('input');
    input.type = 'hidden'; input.name = name; input.value = value;
    form.append(input);
  }
  if (step.materials) {
    const label = document.querySelector('#materials');
    const select = label.querySelector('select');
    for (const [value, text] of step.materials) select.add(new Option(text, value));
    select.value = step.material || '';
    select.required = true; select.disabled = false; select.dataset.pickupMaterial = '';
    label.hidden = false;
  }
  form.hidden = false;
  document.querySelector('#instructions').textContent =
    step.title + ' · ' + step.fields.date + '. Keep scanning this step. Reconnect to advance your run.';
  window.addEventListener('online', () => {
    // Give queued uploads priority. An empty scanner can return straight to the live day.
    setTimeout(() => {
      window.binflowOutbox.list(step.owner).then(rows => {
        if (!rows.some(row => !row.error) && navigator.onLine) location.reload();
      }).catch(() => {});
    }, 500);
  });
})();
