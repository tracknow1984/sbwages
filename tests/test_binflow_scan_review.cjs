'use strict';
// Local test only. Install Playwright and its Chromium, then run node --test tests/test_binflow_scan_review.cjs.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {join} = require('node:path');
const {chromium} = require('playwright');

test('BinFlow reconciles device rejections without losing pending or unrelated scans', async t => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_PATH});
  t.after(() => browser.close());
  const page = await browser.newPage({timezoneId:'Australia/Melbourne', serviceWorkers:'block'});
  page.setDefaultTimeout(3500);
  const errors = [], posts = [], reviews = [];
  page.on('pageerror', error => errors.push(error.message));
  const day = '2026-12-16', driver = '/binflow/driver/', scan = driver+'4/day/scan-bin';
  const host = 'http://localhost:22582', qr = host+'/binflow/qr/fixture_qr_for_unresolved_431_xyz';
  const resolved = host+'/binflow/qr/fixture_qr_for_resolved_428_xyz';
  const fields = {date:day, action:'load', truck_id:'4', scan_step:'load:run'};
  const script = name => page.addScriptTag({path:join(process.env.SCAN_STATIC || join(__dirname,'../static'),name)});
  const confirmed = new Set(['BF000428']);
  let accept = false;
  await page.route('**/*', route => {
    const req = route.request(), {pathname} = new URL(req.url());
    if (pathname === driver+'4/day') return route.fulfill({contentType:'text/html',body:`
      <!DOCTYPE html><meta name="bf-scan-owner" content="9"><main>
      <div data-run-date="${day}" data-run-stage="load" data-run-truck="4">
      <form data-guided="load:run" data-scan-form action="${scan}">
      ${Object.entries(fields).map(([k,v])=>`<input name="${k}" value="${v}">`).join('')}
      <input name="code" data-scan-code><p data-scan-feedback></p></form></div></main>`});
    const session = {owner:'9', csrf:'fixture'};
    if (pathname === driver+'scan-session') return route.fulfill({json:session});
    const data = Object.fromEntries(new URLSearchParams(req.postData()));
    if (data.csrf !== session.csrf || data.device_owner !== session.owner) {
      errors.push('Unexpected owner/CSRF on '+pathname);
      return route.fulfill({status:403,json:{ok:false}});
    }
    if (pathname === driver+'scan-review') {
      const rows = JSON.parse(data.rows);
      reviews.push(...rows);
      const results = rows.map(r => {
        const code = r.code === qr.split('/').at(-1) ? 'BF000431' : r.code === resolved.split('/').at(-1) ? 'BF000428' : r.code;
        return {seq:r.seq, code, confirmed:r.action === 'load' && r.date === day &&
          String(r.truck_id) === '4' && confirmed.has(code)};
      });
      return route.fulfill({json:{owner:session.owner,today:day,results}});
    }
    if (pathname === scan) {
      posts.push(data);
      if (!accept) return route.fulfill({status:409,json:{ok:false,message:'Fresh rejection'}});
      confirmed.add(data.code);
      return route.fulfill({json:{ok:true,stage:'load',step_key:'load:run',message:'Loaded'}});
    }
    errors.push('Unexpected request '+pathname);
    return route.abort();
  });
  await page.goto(host+driver+'4/day?date='+day);
  await page.context().setOffline(true);
  await script('binflow-outbox.js');
  const list = (owner='9') => page.evaluate(id=>binflowOutbox.list(id), owner);
  async function waitUntilDrained() {
    const end = Date.now()+3000;
    while ((await list()).some(row=>!row.error)) {
      assert.ok(Date.now()<end,'Pending scans did not drain');
      await new Promise(resolve=>setTimeout(resolve,10));
    }
  }
  const capture = code => page.evaluate(async payload => {
    try { return await binflowDevice.capture(new URLSearchParams(payload)); }
    catch(e) { return {error:e.message}; }
  }, {...fields,code});
  await page.evaluate(async ({scan, fields, qr, resolved}) => {
    const add = async (code,error,changes={},user='9') => {
      const {row} = await binflowOutbox.enqueue(user,scan,{...fields,...changes,code});
      if (error) await binflowOutbox.change(row.seq,user,'reject',error);
    };
    await add('BF000428','Resolved manual');
    await add(resolved,'Resolved QR');
    await add('BF000429','Rejected today');
    await add('BF000430','Old failure',{date:'2026-12-15',scan_step:'load:121'});
    await add(qr,'Unresolved QR');
    await add('BF000428','Delivery failure',{action:'deliver',stop_id:'151',scan_step:'deliver:151'});
    await add('BF000432');
    await add('BF000428','Other account',{},'10');
  }, {scan, fields, qr, resolved});
  const untouched = await list('10'), pending = (await list()).find(r=>!r.error);
  await script('binflow-sync.js');
  const panel = page.locator('[aria-label="Device scans"]');
  await panel.waitFor();
  assert.doesNotMatch(await panel.textContent(), /fixture_qr|Other account/);
  const old = panel.locator('details').filter({hasText:'Old failure'});
  assert.equal(await old.count(), 1);
  assert.equal(await old.getAttribute('open'), null);
  assert.doesNotMatch(await old.textContent(), /Retry/);
  assert.equal(posts.length, 0);
  assert.equal((await list()).length, 7);
  await page.context().setOffline(false);
  await page.waitForFunction(()=>document.querySelector('[aria-label="Device scans"]').textContent.includes('BF000431'));
  await waitUntilDrained();
  assert.deepEqual(posts.map(r=>r.device_scan_id), [pending.id]);
  assert.equal(reviews.some(r=>r.seq === untouched[0].seq), false);
  assert.doesNotMatch(await panel.textContent(), /fixture_qr|Resolved manual|Resolved QR/);
  assert.equal((await list()).some(r=>r.error==='Delivery failure'),true);
  assert.equal((await list()).some(r=>r.error==='Old failure'),true);
  assert.equal((await capture('BF000429')).error, 'Fresh rejection');
  assert.equal(posts.length, 2);
  assert.equal((await list()).filter(r=>r.fields.code==='BF000429').length, 1);
  accept = true;
  assert.equal((await capture('BF000429')).ok, true);
  await page.waitForFunction(()=>!document.querySelector('[aria-label="Device scans"]').textContent.includes('BF000429'));
  assert.equal((await list()).some(r=>r.fields.code==='BF000429'),false);
  await page.context().setOffline(true);
  assert.equal((await capture('BF000444')).local, true);
  assert.equal((await capture('BF000444')).duplicate, true);
  const queued = (await list()).filter(r=>r.fields.code==='BF000444');
  assert.equal(queued.length,1);
  assert.equal(posts.length,3);
  await page.context().setOffline(false);
  await waitUntilDrained();
  assert.equal((await list()).some(row=>row.fields.code==='BF000444'),false);
  assert.equal(posts.length,4);
  assert.equal(posts.at(-1).device_scan_id,queued[0].id);
  assert.deepEqual(await list('10'),untouched);
  assert.deepEqual(errors,[]);
});
