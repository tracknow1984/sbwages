'use strict';
// Shared by the scanner page and the service worker. A row leaves the outbox only
// after acknowledgement, a confirmed matching movement or explicit dismissal.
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
          if (!existing.error) { done({row: existing, duplicate: true}); return; }
          // A deliberate rescan must revalidate a rejection. Keep its original
          // receipt ID and capture time so a replay can never move stock twice.
          existing.error = '';
          store.put(existing);
          done({row: existing, duplicate: false});
          return;
        }
        const row = {owner, path, fields, asset, label: label || 'QR confirmation', fingerprint,
          id: crypto.randomUUID(), time: new Date().toISOString()};
        const added = store.add(row);
        added.onsuccess = () => { row.seq = added.result; done({row, duplicate: false}); };
      };
    });
  }
  function change(seq, owner, action, reason, expectedId) {
    return transaction('readwrite', (store, done) => {
      const req = store.get(seq);
      req.onsuccess = () => {
        const row = req.result;
        if (!row || row.owner !== owner || (expectedId && row.id !== expectedId)) return;
        if (action === 'accepted' || (action === 'dismiss' && row.error)) store.delete(seq);
        else if (action === 'reject' || action === 'retry') {
          row.error = reason || '';
          store.put(row);
        }
        done(true);
      };
    });
  }
  function describe(row) {
    const f = row.fields;
    const qr = row.path.match(/^\/binflow\/qr\/([\w-]+)\/driver\/(pickup|delivery|load)$/);
    const action = qr ? {pickup:'collect', delivery:'deliver', load:'load'}[qr[2]] : f.action;
    return {seq:row.seq, path:row.path, code:qr ? qr[1] : row.label,
      action, date:f.date || f.target, truck_id:f.truck_id, job_id:f.job_id, stop_id:f.stop_id};
  }
  async function review(owner, errors) {
    if (!errors.length) return;
    const session = await request('/binflow/driver/scan-session');
    if (session.json?.owner !== owner || !session.json.csrf) return;
    let today;
    for (let start = 0; start < errors.length; start += 40) {
      const batch = errors.slice(start, start + 40);
      const body = new URLSearchParams({device_owner:owner, csrf:session.json.csrf,
        rows:JSON.stringify(batch.map(describe))});
      const {response, json} = await request('/binflow/driver/scan-review', {method:'POST', body});
      if (!response.ok || json?.owner !== owner || !Array.isArray(json.results)) return;
      today = json.today;
      const results = new Map(json.results.map(result => [result.seq, result]));
      await transaction('readwrite', store => {
        for (const original of batch) {
          const result = results.get(original.seq);
          if (!/^BF\d+$/i.test(result?.code)) continue;
          const req = store.get(original.seq);
          req.onsuccess = () => {
            const row = req.result;
            // A retry, upload or account change may have won the race.
            if (!row?.error || row.owner !== owner || row.id !== original.id || row.error !== original.error) return;
            if (result.confirmed === true) store.delete(row.seq);
            else if (row.binCode !== result.code) {
              row.binCode = result.code;
              store.put(row);
            }
          };
        }
      });
    }
    return today;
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
  self.binflowOutbox = {list, enqueue, change, flush, describe, review};
})();
