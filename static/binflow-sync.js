'use strict';
(() => {
  const owner = document.querySelector('meta[name="bf-scan-owner"]')?.content;
  if (!owner) return;
  const outbox = window.binflowOutbox;
  const form = document.querySelector('[data-scan-form]:not([data-lookup])');
  let panel, notice = '', draining, pending = 0, revision = 0, backgroundResult;
  const awaiting = new Map();
  let newScans = false;
  const offlineDay = document.documentElement.hasAttribute('data-offline-day');
  const guided = form?.dataset.guided;
  const source = location.pathname + location.search;
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('binflow-scan-updates') : null;
  // Keep only this tab's active scanning context, never its session token or client address.
  if (!offlineDay) {
    try { sessionStorage.removeItem('binflow.activeScan'); } catch (_) {}
    const driverDay = /^\/binflow\/driver\/\d+\/day$/.test(location.pathname);
    const dropoffPlan = Array.from(document.querySelectorAll('[data-dropoff-plan] tbody tr'),
      row => [row.cells[0].textContent, row.cells[1].textContent]);
    const remember = step => {
      try { sessionStorage.setItem('binflow.activeScan', JSON.stringify(step)); } catch (_) {}
    };
    if (driverDay && form) {
      const saveStep = () => {
        const fields = {};
        for (const key of ['truck_id', 'action', 'stop_id', 'date', 'scan_step']) {
          const value = form.elements.namedItem(key)?.value;
          if (value) fields[key] = value;
        }
        const material = form.querySelector('[data-pickup-material]');
        const step = {page: source, path: form.getAttribute('action'), owner, guided, fields,
          title: document.querySelector('.bf-action-card h1')?.textContent || fields.action,
          dropoffPlan: fields.action === 'deliver' ? dropoffPlan : [],
          materials: material && Array.from(material.options, opt => [opt.value, opt.text]),
          material: material?.value};
        remember(step);
      };
      saveStep();
      form.addEventListener('change', saveStep);
    } else if (driverDay && dropoffPlan.length && document.querySelector('[data-run-stage="navigate"]')) {
      remember({page: source, owner, arrivalPending: true, dropoffPlan});
    }
    document.addEventListener('submit', e => {
      if (e.target.getAttribute('action') === '/logout') {
        try { sessionStorage.removeItem('binflow.activeScan'); } catch (_) {}
      }
    });
  }
  if (form && navigator.storage?.persist) {
    form.addEventListener('submit', () => navigator.storage.persist().catch(() => {}), {once: true});
    form.querySelector('[data-camera-start]')?.addEventListener('click', () => navigator.storage.persist().catch(() => {}), {once: true});
  }
  function createPanel() {
    panel = document.createElement('section');
    panel.className = 'bf-panel bf-pad';
    panel.setAttribute('aria-label', 'Device scans');
    const status = document.createElement('strong');
    status.setAttribute('role', 'status');
    const details = document.createElement('div');
    panel.append(status, details);
    if (form) form.after(panel);
    else (document.querySelector('main') || document.body).prepend(panel);
  }
  async function render() {
    const version = ++revision;
    const rows = await outbox.list(owner);
    if (version !== revision) return;
    pending = rows.filter(r => !r.error).length;
    const errors = rows.filter(r => r.error);
    if (!panel && !form && !rows.length) return;
    if (!panel) createPanel();
    panel.hidden = !form && !rows.length;
    const label = pending ? pending + (pending === 1 ? ' scan' : ' scans') + ' waiting to upload' :
      errors.length ? '' : navigator.onLine ? 'All scans uploaded' : 'Offline · Ready to scan';
    panel.firstChild.textContent = [label, errors.length ? errors.length + ' to review' : '',
      pending && !navigator.onLine ? 'Offline' : '', pending && notice ? notice : ''].filter(Boolean).join(' · ');
    const details = panel.lastChild;
    details.replaceChildren();
    errors.forEach(row => {
      const line = document.createElement('p');
      line.textContent = row.label + ' · ' + (row.fields.action || 'QR scan') + ' · ' + row.error + ' ';
      for (const action of ['Retry', 'Dismiss']) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'secondary';
        button.textContent = action;
        button.onclick = async () => {
          if (action === 'Dismiss' && !confirm('Remove this rejected scan from this device?')) return;
          await outbox.change(row.seq, owner, action.toLowerCase());
          render(); wake();
        };
        line.append(button);
      }
      details.append(line);
    });
  }
  function reportStorage() {
    if (!form) return;
    if (!panel) createPanel();
    panel.firstChild.textContent = 'Device storage unavailable. Keep this screen open and restore device storage before scanning.';
  }
  function changedStep(result) {
    return guided && !result.replayed && (guided.includes(':') ? result.step_key : result.stage) !== guided;
  }
  async function afterDrain() {
    await render();
    if (pending || !backgroundResult || !navigator.onLine) return;
    const result = backgroundResult;
    backgroundResult = null;
    if (form && (offlineDay || result.replayed || changedStep(result) || form.hasAttribute('data-qr-confirm'))) {
      location.assign(result.redirect || location.href);
    } else if (result.html) {
      const feedback = form?.querySelector('[data-scan-feedback]');
      if (feedback) feedback.textContent = result.message;
      const stock = document.querySelector('[data-driver-stock]');
      if (stock) stock.innerHTML = result.html;
      const day = form?.closest('[data-run-version]');
      if (day && result.version) day.dataset.runVersion = result.version;
      if (result.version != null) document.querySelectorAll('[data-transfer-version]').forEach(el => { el.value = result.version; });
    }
  }
  function sameScreen(path, job, date) {
    return form && path === form.getAttribute('action') &&
      (!job || form.elements.namedItem('job_id')?.value === job) &&
      (!date || form.elements.namedItem('date')?.value === date);
  }
  function receive(row, result) {
    const callback = awaiting.get(row.id);
    if (callback) callback(result);
    else if (sameScreen(row.path, row.fields.job_id, row.fields.date) && result.ok) backgroundResult = result;
    channel?.postMessage({owner, path: row.path, job: row.fields.job_id, date: row.fields.date, ok: result.ok});
  }
  function wake(justCaptured = false) {
    if (!navigator.onLine) return;
    if (draining) { if (justCaptured) newScans = true; return; }
    newScans = false;
    notice = '';
    draining = outbox.flush(owner, receive).catch(error => {
      notice = error instanceof TypeError || error.name === 'AbortError' ? 'Waiting for signal' : error.message;
    }).finally(async () => {
      draining = null;
      try { await afterDrain(); } catch (_) { reportStorage(); }
      if (newScans && !notice) wake();
    });
  }
  async function registerBackground() {
    try {
      const registration = await navigator.serviceWorker?.getRegistration('/binflow/driver/');
      if (registration?.sync) await registration.sync.register('binflow-device-scans');
    } catch (_) { /* Reopening the page also resumes the upload. */ }
  }
  async function capture(data) {
    const fields = Object.fromEntries([...data].filter(([key]) => key !== 'csrf'));
    let saved;
    try { saved = await outbox.enqueue(owner, form.getAttribute('action'), fields); }
    catch (_) { throw new Error('Scan was not saved. Check available device storage and scan this label again.'); }
    const {row, duplicate} = saved;
    if (duplicate) {
      if (row.error) throw new Error(row.error);
      return {ok: true, local: true, duplicate: true, message: 'Already saved on this device · waiting to upload.'};
    }
    pending++;
    const local = {ok: true, local: true, message: 'Saved on this device · waiting to upload.'};
    let timeout;
    const answer = await new Promise(resolve => {
      awaiting.set(row.id, resolve);
      timeout = setTimeout(() => resolve(local), navigator.onLine ? 850 : 0);
      wake(true);
    });
    clearTimeout(timeout);
    awaiting.delete(row.id);
    if (answer.local) {
      registerBackground();
      render().catch(reportStorage);
    }
    if (!answer.ok) throw new Error(answer.message);
    return answer;
  }
  window.binflowDevice = {capture, get pending() { return pending; }};
  function resume() {
    render().catch(reportStorage);
    wake();
  }
  window.addEventListener('online', resume);
  window.addEventListener('offline', () => render().catch(reportStorage));
  window.addEventListener('pageshow', resume);
  window.addEventListener('focus', resume);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) resume(); });
  channel?.addEventListener('message', e => {
    if (e.data?.owner !== owner) return;
    render().then(() => {
      const {path, job, date, ok} = e.data;
      if (!pending && ok && sameScreen(path, job, date) && navigator.onLine &&
          !form.hasAttribute('aria-busy')) location.reload();
    }).catch(reportStorage);
  });
  window.setInterval(resume, 15000);
  if ((form || document.querySelector('[data-dropoff-plan]')) && 'serviceWorker' in navigator) {
    navigator.serviceWorker.register('/binflow/driver/lunch-worker.js').catch(() => {});
  }
  resume();
})();
