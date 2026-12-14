'use strict';
// Shared by the scanner page and the service worker. A row leaves the outbox only
// after an acknowledgement or after the driver explicitly dismisses a rejected scan.
(() => {
  let database;
  function open() {
    if (!database) database = new Promise((resolve, reject) => {
      const req = indexedDB.open('binflow-device-scans', 1);
      req.onupgradeneeded = () => {
        const store = req.result.createObjectStore('scans', {keyPath: 'seq', autoIncrement: true});
        store.createIndex('owner', 'owner');
        store.createIndex('asset', 'asset');
      };
      req.onerror = () => reject(req.error);
      req.onsuccess = () => resolve(req.result);
    }).catch(e => { database = null; throw e; });
    return database;
  }
  async function transaction(mode, action) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const tx = db.transaction('scans', mode, mode === 'readwrite' ? {durability: 'strict'} : {});
      let result;
      action(tx.objectStore('scans'), value => { result = value; });
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(tx.error || new Error('Device storage unavailable.'));
    });
  }
  function list(owner) {
    return transaction('readonly', (store, done) => {
      const req = store.index('owner').getAll(owner);
      req.onsuccess = () => done(req.result);
    });
  }
  function enqueue(owner, path, fields) {
    const code = (fields.code || '').trim();
    let label = code;
    if (/^https?:\/\//i.test(code)) {
      try { label = new URL(code).pathname.split('/').filter(Boolean).pop(); } catch (_) {}
    }
    if (/^(bf|ba)\d+$/i.test(label)) label = label.toUpperCase();
    const asset = JSON.stringify([owner, label || path]);
    const normalized = {...fields, code: label};
    const fingerprint = JSON.stringify([path, Object.keys(normalized).sort().map(k => [k, normalized[k]])]);
    return transaction('readwrite', (store, done) => {
      const req = store.index('asset').openCursor(IDBKeyRange.only(asset), 'prev');
      req.onsuccess = () => {
        const existing = req.result?.value;
        if (existing?.fingerprint === fingerprint) {
          // A fresh physical scan on the same run step can retry a rejected
          // movement after the driver or office has corrected the problem.
          if (existing.error && /^\/binflow\/driver\/\d+\/day\/scan-bin$/.test(path)) {
            existing.error = '';
            store.put(existing);
            done({row: existing, duplicate: false});
          } else done({row: existing, duplicate: true});
          return;
        }
        const row = {owner, path, fields, asset, label: label || 'QR confirmation', fingerprint,
          id: crypto.randomUUID(), time: new Date().toISOString()};
        const added = store.add(row);
        added.onsuccess = () => { row.seq = added.result; done({row, duplicate: false}); };
      };
    });
  }
  function change(seq, owner, action, reason) {
    return transaction('readwrite', (store, done) => {
      const req = store.get(seq);
      req.onsuccess = () => {
        const row = req.result;
        if (!row || row.owner !== owner) return;
        if (action === 'accepted' || (action === 'dismiss' && row.error)) store.delete(seq);
        else if (action === 'reject' || action === 'retry') {
          row.error = reason || '';
          store.put(row);
        }
        done(true);
      };
    });
  }
  async function request(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(path, {credentials: 'same-origin', cache: 'no-store', ...options,
        signal: controller.signal, headers: {Accept: 'application/json'}});
      const json = response.headers.get('content-type')?.includes('application/json') ? await response.json() : null;
      return {response, json};
    } finally { clearTimeout(timer); }
  }
  async function send(owner, onResult) {
    let csrf;
    while (true) {
      const row = (await list(owner)).find(r => !r.error);
      if (!row) return;
      if (!csrf) {
        const session = await request('/binflow/driver/scan-session');
        if (session.json?.owner !== owner || !session.json?.csrf) {
          throw new Error('Sign in to BinFlow with the account that captured these scans.');
        }
        csrf = session.json.csrf;
      }
      const body = new URLSearchParams({...row.fields, device_scan_id: row.id, device_owner: owner,
        device_captured_at: row.time, csrf});
      const {response, json} = await request(row.path, {method: 'POST', body});
      let result = json;
      if (response.ok && json?.ok === true) {
        await change(row.seq, owner, 'accepted');
      } else if ([404, 410].includes(response.status) || ([409, 422].includes(response.status) && json?.ok === false)) {
        result = {ok: false, message: json?.message || 'This job or label is no longer available. Review this scan.'};
        await change(row.seq, owner, 'reject', result.message);
      } else {
        throw new Error(response.status === 401 || response.status === 403 || response.redirected ?
          'Sign in with the scanning account or check your BinFlow access.' : 'Waiting for a connection to BinFlow.');
      }
      onResult(row, result);
    }
  }
  function flush(owner, onResult) {
    // Serialize tabs and the background worker. On older browsers server receipts
    // make simultaneous attempts for the oldest row safe.
    const run = () => send(owner, onResult);
    return navigator.locks ? navigator.locks.request('binflow-scan-upload-' + owner, run) : run();
  }
  function notification(row, result) {
    const {truck_id, job_id, date, action, stop_id, scan_step} = row.fields;
    return {owner: row.owner, path: row.path, fields: {truck_id, job_id, date, action, stop_id, scan_step}, ok: result.ok};
  }
  self.binflowOutbox = {list, enqueue, change, flush, notification};
})();
