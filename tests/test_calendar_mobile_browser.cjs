// Start tests/browser_calendar_fixture.py and point SBWAGES_TEST_URL at localhost.
const {chromium, webkit, devices} = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');

(async () => {
  const base = process.env.SBWAGES_TEST_URL;
  if (!base || !/^http:\/\/(127\.0\.0\.1|localhost):/.test(base)) throw Error('Local test URL required');
  const useWebKit = process.env.CALENDAR_BROWSER === 'webkit';
  const browser = useWebKit ? await webkit.launch() :
    await chromium.launch({executablePath:process.env.CHROMIUM_PATH || undefined,args:['--no-sandbox']});
  try {
    const phones = useWebKit ? ['iPhone SE', 'iPhone 13'] : ['iPhone SE', 'Pixel 7'];
    for (const phone of phones) {
      const settings = {...devices[phone]};
      delete settings.defaultBrowserType;
      const page = await browser.newPage(settings);
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(base+'/admin/login');
      await page.locator('[name=username]').fill('admin');
      await page.locator('[name=password]').fill('test-admin-password');
      await page.getByRole('button',{name:'Sign in',exact:true}).click();
      await page.goto(base+'/binflow/collection-calendar?state=NSW&date=2026-12-07&view=week');
      await page.locator('td[data-date="2026-12-07"] .bf-cal-mobile-open').tap();
      const rollout=page.locator('.bf-expanded-stop').filter({hasText:'Alpha NSW'}).locator('.bf-stop-bins');
      await rollout.getByText('Drop off · 5 bins',{exact:true}).waitFor();
      assert.match(await rollout.innerText(),/3 × 240 L · 2 × 1100 L/);
      assert(await rollout.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      if(process.env.SBWAGES_SCREENSHOT_DIR)await rollout.locator('..').screenshot({path:path.join(process.env.SBWAGES_SCREENSHOT_DIR,phone.replaceAll(' ','-')+'-bins.png')});
      await page.goto(base+'/binflow/collection-calendar?view=week&state=QLD&date=2026-11-09');

      const root = page.locator('[data-mobile-calendar]');
      const cell = key => root.locator('td[data-date="'+key+'"]');
      const date = key => root.locator('[data-mobile-date="'+key+'"]');
      const panel = page.locator('#calendar-expanded-day');
      const move = page.locator('#calendar-stop-move');
      assert.equal(await root.locator('[data-mobile-date]').count(),7);
      assert.equal(await root.locator('td[data-date]:visible').count(),1);
      assert.equal(await date('2026-11-09').getAttribute('aria-current'),'date');
      assert.equal(await date('2026-11-09').evaluate(el => el.classList.contains('has-work')),true);
      if (process.env.SBWAGES_SCREENSHOT_DIR) {
        await root.screenshot({path:path.join(process.env.SBWAGES_SCREENSHOT_DIR,phone.replaceAll(' ','-')+'.png')});
      }
      const card = cell('2026-11-09').locator('.bf-cal-event[data-state=QLD]');
      assert((await card.boundingBox()).height >= 44);
      await card.tap();
      await panel.locator('.bf-expanded-stop').filter({hasText:'Alpha QLD'}).waitFor();
      const panelBounds = await panel.boundingBox();
      assert(panelBounds.x >= 0 && panelBounds.x+panelBounds.width <= settings.viewport.width+.5);
      await panel.getByRole('button',{name:'Close expanded day'}).tap();
      await cell('2026-11-09').getByRole('button',{name:'Move a job',exact:true}).tap();
      await move.locator('[data-move-item]').selectOption('job-1');
      await move.getByRole('button',{name:'Cancel',exact:true}).tap();
      await cell('2026-11-09').getByRole('button',{name:'Summary for Monday 09 November'}).tap();
      const summary = page.locator('[data-summary-dialog]');
      await summary.getByText('2 sites · 2 stops',{exact:true}).waitFor();
      await summary.locator('[data-summary-close]').tap();

      await date('2026-11-10').tap();
      assert.equal(new URL(page.url()).searchParams.get('date'),'2026-11-10');
      assert.equal(await root.locator('td[data-date]:visible').count(),1);
      assert.equal(await cell('2026-11-09').isVisible(),false);
      assert.equal(await cell('2026-11-10').isVisible(),true);
      await cell('2026-11-10').getByText('Nothing scheduled for this date.').waitFor();
      await page.reload();
      assert.equal(await cell('2026-11-10').isVisible(),true);
      await root.getByRole('link',{name:'Month',exact:true}).tap();
      await page.waitForURL(url => url.searchParams.get('view')==='month');
      await date('2026-11-02').waitFor();
      assert((await root.locator('[data-mobile-date]').count())>=28);
      assert.equal(await root.locator('td[data-date]:visible').count(),1);
      await date('2026-11-02').tap();
      await page.locator('.bf-calendar-state-tabs').getByRole('link',{name:/NSW/}).tap();
      await page.waitForURL(url => url.searchParams.get('state')==='NSW');
      assert.equal(new URL(page.url()).searchParams.get('date'),'2026-11-02');
      assert.equal(new URL(page.url()).searchParams.get('state'),'NSW');
      assert.equal(await cell('2026-11-02').isVisible(),true);
      await root.getByRole('link',{name:'Next month',exact:true}).tap();
      await page.waitForURL(url => url.searchParams.get('date') === '2026-12-01');
      assert.equal(await cell('2026-12-01').isVisible(),true);
      const dimensions = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
      assert(dimensions[0] <= dimensions[1]+1, 'Calendar page overflows: '+dimensions.join(' / '));
      assert.deepEqual(errors,[]);
      await page.close();
    }
    const desktop = await browser.newPage({viewport:{width:1440,height:900}});
    await desktop.goto(base+'/admin/login');
    await desktop.locator('[name=username]').fill('admin');
    await desktop.locator('[name=password]').fill('test-admin-password');
    await desktop.getByRole('button',{name:'Sign in',exact:true}).click();
    await desktop.goto(base+'/binflow/collection-calendar?view=week&state=QLD&date=2026-11-09');
    assert.equal(await desktop.locator('.bf-cal-mobile-picker').isVisible(),false);
    assert.equal(await desktop.locator('td[data-date]:visible').count(),7);
    assert.equal(await desktop.locator('td[data-date="2026-11-09"] .bf-day-grip').isVisible(),true);
    await desktop.close();
    console.log('PASS: '+phones.join(', ')+' viewport layouts, date and state navigation, job/summary controls, desktop grid');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
