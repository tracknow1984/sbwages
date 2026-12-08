import re
import secrets
import sqlite3
import unittest
from datetime import timedelta

import test_binflow_schedule as schedule
import test_binflow_rollout_scans as rollout
import test_binflow_workday as wd
from pod_helpers import SIGNATURE, SIGNING_PLACE
from binflow_driver_calendar import local_date


class DriverCalendarTests(unittest.TestCase):
    for method in ('setUp','tearDown','rows','post','login','job','connection','user','as_user',
                   'plan','save','visit_plan','prepare_job'):
        locals()[method] = getattr(schedule.WeeklyScheduleTests,method)

    def test_private_read_only_assignment_and_live_changes(self):
        driver, other = self.user(), self.user('Bob')
        plan = self.prepare_job()
        url = '/binflow/driver/calendar?date=2026-10-27'
        self.assertEqual(self.client.get(url).status_code,403)
        self.save(plan)
        self.as_user(driver)
        self.assertNotIn('Weekly truck',self.client.get(url).text)
        self.as_user(1)
        self.assertEqual(self.save(plan,1,'approve',driver).status_code,200)
        self.as_user(other)
        self.assertNotIn('Weekly truck',self.client.get(url+'&driver_id='+str(driver)).text)
        self.as_user(driver)
        self.assertIn('My calendar',self.client.get('/binflow/driver/my-day').text)
        page = self.client.get(url)
        self.assertEqual(page.status_code,200)
        self.assertIn('no-store',page.headers['Cache-Control'])
        for label in ['Weekly truck','BF-000001','08:00','Drop off (1)','3 Client Road','Monday 26 October','Next week']:
            self.assertIn(label,page.text)
        self.assertNotIn('start-day',page.text)
        self.assertEqual(self.client.get('/binflow/driver/calendar?date=bad').status_code,400)
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='complete' WHERE id=1")
        self.assertIn('✓ Done', self.client.get(url).text)
        with self.connection() as conn:
            conn.execute('UPDATE bf_jobs SET driver_id=NULL WHERE id=1')
            conn.execute('UPDATE bf_runs SET driver_id=NULL')
        self.assertNotIn('Weekly truck',self.client.get(url).text)
        for table in ('bf_workdays','bf_workday_entries','bf_run_inspections'):
            self.assertFalse(self.rows('SELECT * FROM '+table))

    def test_published_visit_and_week_navigation(self):
        driver = self.user()
        self.save(self.visit_plan(),action='approve',driver=driver)
        self.as_user(driver)
        page = self.client.get('/binflow/driver/calendar?date=2026-10-26')
        self.assertIn('Front gate',page.text)
        self.assertIn('Planned visit',page.text)
        self.assertIn('2026-11-02',page.text)
        self.assertNotIn('Front gate',self.client.get('/binflow/driver/calendar').text)
        self.assertEqual(local_date('2026-12-08T23:30:00+10:00','NSW').isoformat(),'2026-12-09')
        self.assertEqual(local_date('2026-12-08T23:30:00+10:00','QLD').isoformat(),'2026-12-08')


class PreloadTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run'):
        locals()[method] = getattr(rollout.RolloutScanTests,method)
    preload_url = '/binflow/driver/preload'
    target = '2026-10-20'

    def returned(self):
        self.prepare_run()
        self.assertNotIn('data-scan-form',self.client.get(self.preload_url).text)
        for code in ['BF000005','BF000006','BF000007']:
            self.assertTrue(self.scan('load',code).json['ok'])
        self.action('depart')
        for job_id, codes in [(3,['BF000006','BF000007']),(4,['BF000005'])]:
            self.action('client-arrival',job_id=job_id)
            for code in codes:
                self.assertTrue(self.scan('deliver',code).json['ok'])
        self.action('depot-arrival',warehouse_id=1)
        self.post('/logout')
        self.login()
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=1,quantity=2))
        self.post('/binflow/locations/4/requirements',dict(version=1,quantity_1=2,quantity_2=0,quantity_3=0))
        booking=self.post('/binflow/pickups/new',dict(purpose='empty_delivery',site_id=4,warehouse_id=1,
            scheduled_date=self.target,truck_id=1,driver_id=self.uid,request_key=secrets.token_urlsafe(24),rollout_qty_1=1))
        self.assertIn('awaiting approval',booking.text)
        self.assertIn('Allocation approved',self.post('/binflow/pickups/5/review',dict(decision='approve')).text)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.assertIn('Load for tomorrow',self.client.get('/binflow/driver/my-day',follow_redirects=True).text)
        self.assertIn('data-scan-form',self.client.get(self.preload_url).text)
        self.day_id=self.rows('SELECT id FROM bf_workdays')[0]['id']

    def preload(self, code='BF000010', **extra):
        with self.client.session_transaction() as session:
            token = session['csrf']
        data=dict(code=code,csrf=token,day_id=self.day_id,target=self.target,truck_id=1,action='load')
        data.update(extra)
        return self.client.post(self.preload_url,data=data,headers={'Accept':'application/json'}).json

    def test_return_then_load_and_next_day_confirm(self):
        self.returned()
        self.assertFalse(self.preload('BF000009')['ok'])
        self.assertFalse(self.preload('BF000008')['ok'])
        self.assertFalse(self.preload('BF000003')['ok'])
        self.assertFalse(self.preload(target='2026-10-21')['ok'])
        self.assertIn('1 of 1 on board',self.preload()['html'])
        self.assertTrue(self.preload()['duplicate'])
        self.assertFalse(self.preload('BF000011')['ok'])
        self.assertEqual(len(self.rows('SELECT * FROM bf_workdays')),1)
        self.assertFalse(self.rows("SELECT * FROM bf_runs WHERE run_date=? AND accepted_at IS NOT NULL",(self.target,)))
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id=5'))
        self.time += timedelta(hours=8)
        url='/binflow/driver/pods?date=2026-10-19'
        version=re.search('name="version" value="([^"]+)"',self.client.get(url).text)[1]
        self.post(url,dict(version=version,confirm='yes',signature=SIGNATURE,pod=['3','4'],**SIGNING_PLACE))
        self.assertIn('Your work is saved',wd.DriverWorkdayTests.finish(self).text)
        self.assertFalse(self.preload()['ok'])
        self.time += timedelta(hours=16)
        self.start()
        self.accept_overview()
        day=self.rows('SELECT id FROM bf_workdays WHERE work_date=?',(self.target,))[0]
        self.post(f'/binflow/driver/my-day/{day["id"]}/vehicle',dict(state='QLD',truck_id=1))
        url='/binflow/driver/1/day'
        self.assertNotIn('Use truck balance',self.client.get(url+'?date='+self.target).text)
        self.simple_prestart(run_date=self.target)
        page=self.client.get(url+'?date='+self.target).text
        token=re.search(r'name="balance_version" value="([a-f0-9]+)"',page)[1]
        self.post(url+'/use-balance',dict(date=self.target,balance_version=token))
        self.assertEqual(self.client.get(url+'/state?date='+self.target).json['stage'],'ready')

    def test_changed_dispatch_blocks_scans_but_allows_return(self):
        self.returned()
        device = dict(device_owner=str(self.uid),device_scan_id='e7a8cba1-3cc9-42ca-9100-cebdee2a9f08',
                      device_captured_at='2026-10-19T10:35:01+10:00')
        self.assertTrue(self.preload(**device)['ok'])
        self.assertTrue(self.preload(**device)['replayed'])
        load=self.rows('SELECT id FROM bf_rollout_loads WHERE bin_id=10')[0]
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_jobs SET schedule_live=0 WHERE id=5')
        self.assertNotIn('data-scan-form',self.client.get(self.preload_url).text)
        self.assertFalse(self.preload('BF000011')['ok'])
        self.assertTrue(self.preload(action='undo',load_id=load['id'])['ok'])
        self.assertFalse(self.preload(action='undo',load_id=load['id'])['ok'])
        self.assertTrue(self.preload(**device)['replayed'])
        self.assertEqual(self.rows('SELECT location_id,truck_id FROM bf_bins WHERE id=10'),[dict(location_id=1,truck_id=None)])
