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
  const driverDay = /^\/binflow\/driver\/\d+\/day$/.test(location.pathname);
  const runScanner = /^\/binflow\/driver\/\d+\/day\/scan-bin$/.test(form?.getAttribute('action'));
  const source = location.pathname + location.search;
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('binflow-scan-updates') : null;
  // Keep only this tab's active scanning context, never its session token or client address.
  if (!offlineDay) {
    try { sessionStorage.removeItem('binflow.activeScan'); } catch (_) {}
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
    const errors = [], earlier = [];
    for (const row of rows.filter(r => r.error)) {
      (driverDay && !sameScreen(row.path, row.fields) ? earlier : errors).push(row);
    }
    if (!panel && !form && !rows.length) return;
    if (!panel) createPanel();
    panel.hidden = !form && !rows.length;
    let label = navigator.onLine ? 'All scans uploaded' : 'Offline · Ready to scan';
    if (earlier.length && navigator.onLine) label = form ? 'Ready to scan this step' : '';
    if (errors.length) label = '';
    if (pending) label = pending + (pending === 1 ? ' scan' : ' scans') + ' waiting to upload';
    panel.firstChild.textContent = [label, errors.length ? errors.length + ' to review' : '',
      pending && !navigator.onLine ? 'Offline' : '', pending && notice ? notice : ''].filter(Boolean).join(' · ');
    const details = panel.lastChild;
    const expanded = details.querySelector('details')?.open;
    details.replaceChildren();
    function showError(row, parent, canRetry) {
      const line = document.createElement('p');
      const movement = row.fields.action === 'load' && /\/day\/scan-bin$/.test(row.path) ? 'Warehouse load' : row.fields.action || 'QR scan';
      line.textContent = [movement, row.fields.date, row.label, row.error].filter(Boolean).join(' · ') + ' ';
      for (const action of canRetry ? ['Retry', 'Dismiss'] : ['Dismiss']) {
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
      parent.append(line);
    }
    errors.forEach(row => showError(row, details, true));
    if (earlier.length) {
      const group = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Other scans to review (' + earlier.length + ')';
      group.open = Boolean(expanded);
      group.append(summary);
      earlier.forEach(row => showError(row, group, false));
      details.append(group);
    }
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
      if (result.version != null) document.querySelectorAll('[data-transfer-version]').forEach(el => { el.value = result.version; });
    }
  }
  function sameScreen(path, fields) {
    if (!form || path !== form.getAttribute('action')) return false;
    // All stops on one truck post to the same URL. Match the captured movement
    // before offering a retry or applying a background response to this page.
    const keys = runScanner ? ['truck_id', 'date', 'action', 'stop_id', 'scan_step'] : ['job_id', 'date'];
    return keys.every(key => (fields[key] || '') === (form.elements.namedItem(key)?.value || ''));
  }
  function receive(row, result) {
    const callback = awaiting.get(row.id);
    if (callback) callback(result);
    else if (sameScreen(row.path, row.fields) && result.ok) backgroundResult = result;
    channel?.postMessage(outbox.notification(row, result));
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
      const {path, fields, ok} = e.data;
      if (!pending && ok && fields && sameScreen(path, fields) && navigator.onLine &&
          !form.hasAttribute('aria-busy')) location.reload();
    }).catch(reportStorage);
  });
  window.setInterval(resume, 15000);
  if ((form || document.querySelector('[data-dropoff-plan]')) && 'serviceWorker' in navigator) {
    navigator.serviceWorker.register('/binflow/driver/lunch-worker.js').catch(() => {});
  }
  resume();
})();
