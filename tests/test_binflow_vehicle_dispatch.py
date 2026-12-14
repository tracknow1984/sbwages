"""Approved driver work must reach the truck without changing custody or the clock."""
import json
import re
import secrets
import sqlite3
import unittest

import test_binflow_journey as journey
from binflow_helpers import RUN_DATE


class VehicleDispatchTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','login','rows','initial_delivery','exchange','job',
                   'stamp','start','choose','accept_overview','simple_prestart','scan','stage'):
        locals()[method] = getattr(journey.DriverJourneyTests,method)

    def test_publish_six_nsw_rollouts_without_a_truck_then_choose_and_scan(self):
        self.post('/logout')
        self.login()
        self.time = self.time.replace(month=12,day=15)
        date = '2026-12-15'
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE users SET working_state='NSW' WHERE id=?", (self.uid,))
            conn.execute("UPDATE bf_trucks SET name='SB002' WHERE id=2")
        for size, count in [(1,8),(3,2)]:
            self.post('/binflow/bins',dict(warehouse_id=2,size_id=size,quantity=count))
        for n,(small,large) in enumerate([(2,0),(0,1),(1,0),(0,1),(3,0),(2,0)]):
            self.post('/binflow/setup',dict(action='site',name=f'Stop {n}',state='NSW',
                                            client_id=1,address=f'{n} Test Street'))
            site = self.rows('SELECT MAX(id) id FROM bf_locations')[0]['id']
            self.post(f'/binflow/locations/{site}/requirements',
                      dict(version=0,quantity_1=small,quantity_2=0,quantity_3=large))
            page = self.post('/binflow/pickups/new',dict(purpose='empty_delivery',site_id=site,warehouse_id=2,
                scheduled_date=date,request_key=secrets.token_urlsafe(24),rollout_qty_1=small,rollout_qty_3=large))
            self.assertIn('awaiting approval',page.text)
        options = self.client.get('/binflow/schedule/options?state=NSW&date='+date).json
        plan = options['plan']
        for day in plan['days']:
            day['items'] = []
        plan['days'][1]['items'] = list(reversed(options['jobs']))
        saved = self.post('/binflow/schedule/save',dict(state='NSW',week=options['start'],revision=options['revision'],
            action='approve',driver_id=self.uid,reviewed='yes',plan_token=options['plan_token'],plan=json.dumps(plan)))
        self.assertEqual(saved.status_code,200,saved.json)
        self.assertEqual(len(self.rows("SELECT id FROM bf_jobs WHERE driver_id=? AND truck_id IS NULL AND approval_status='approved'",(self.uid,))),6)
        self.assertIn('6 approved stops without a truck',self.client.get('/binflow/dispatch/driver-status?state=NSW').text)
        self.post('/logout')
        self.login('employee','phonedriver')
        page = self.post('/binflow/driver/start-day',dict(flow_version='2',**self.stamp('Australia/Sydney')))
        self.assertIn('6 approved stops awaiting a truck',page.text)
        self.assertNotIn('No stops scheduled',page.text)
        self.assertIn('3 × 240 L',page.text)
        self.assertIn('1 × 1100 L',page.text)
        self.assertLess(page.text.index('Stop 5'),page.text.index('Stop 0'))
        self.accept_overview(state='NSW')
        self.assertIn('Vehicle prestart',self.choose(2,'NSW').text)
        self.choose(2,'NSW')
        self.assertEqual(len(self.rows("SELECT id FROM bf_jobs WHERE truck_id=2 AND vehicle='SB002' AND driver_id=?",(self.uid,))),6)
        self.assertEqual(len(self.rows("SELECT id FROM bf_allocation_history WHERE action='Truck assigned'")),6)
        self.assertEqual(len(self.rows('SELECT id FROM bf_run_acceptance_history WHERE truck_id=2')),1)
        self.assertFalse(self.rows('SELECT id FROM bf_bins WHERE truck_id=2'))
        self.truck_id = 2
        self.simple_prestart(run_date=date)
        path = '/binflow/driver/2/day'
        self.assertIn('10 empty bins · 6 client stops',self.client.get(path+'?date='+date).text)
        self.assertEqual(self.client.get(path+'/state?date='+date).json['remaining'],10)
        result = self.post(path+'/scan-bin',dict(date=date,action='load',code='BF000007'),follow=False)
        self.assertTrue(result.json['ok'], result.json)
        self.assertEqual(result.json['remaining'],9)

    def unassign(self, live=1):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_jobs SET driver_id=?,truck_id=NULL,vehicle='',schedule_live=? WHERE id=2",
                         (self.uid,live))

    def test_late_publication_is_reviewed_without_reset_or_implicit_acceptance(self):
        self.unassign(0)
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        self.assertEqual(self.stage(),'empty')
        day = self.rows('SELECT * FROM bf_workdays')[0]
        path = '/binflow/driver/1/day'
        self.assertEqual(self.client.get(path+'/state').json['pending_version'],'')
        self.unassign()
        version = self.client.get(path+'/state').json['pending_version']
        self.assertTrue(version)
        page = self.client.get(path).text
        self.assertIn('Add approved stops to QLD day truck',page)
        self.assertNotIn('No stops ready to scan',page)
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_jobs WHERE id=2')[0]['truck_id'])
        attach = f"/binflow/driver/my-day/{day['id']}/vehicle"
        fields = dict(truck_id=1,state='QLD',attach_version=version)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_jobs SET notes='Use gate B' WHERE id=2")
        self.assertIn('Your stops changed',self.post(attach,fields).text)
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_jobs WHERE id=2')[0]['truck_id'])
        fields['attach_version'] = self.client.get(path+'/state').json['pending_version']
        review = self.post(attach,fields).text
        self.assertIn('Accept updated day',review)
        self.assertEqual(self.stage(),'acceptance')
        self.assertFalse(self.rows('SELECT id FROM bf_run_acceptance_history'))
        manifest = re.search(r'name="manifest_version" value="([^"]+)"',review)[1]
        self.post('/binflow/driver/1/accept',dict(date=RUN_DATE,manifest_version=manifest))
        self.assertEqual(self.stage(),'load')
        self.assertEqual(self.rows('SELECT * FROM bf_workdays'),[day])
        self.assertEqual(len(self.rows('SELECT id FROM bf_run_inspections')),1)

    def test_partial_assignment_keeps_order_and_audits_only_the_missing_link(self):
        self.post('/logout')
        self.login()
        self.job(deliver=(5,),site=4,legacy=False)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_jobs SET driver_id=?,run_order=4-id WHERE id IN (2,3)',(self.uid,))
        self.assertIn('Awaiting acceptance by Phone Driver on QLD day truck',
                      self.client.get('/binflow/driver/1/day').text)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        self.choose()
        self.assertEqual(self.rows("SELECT id FROM bf_jobs WHERE truck_id=1 ORDER BY run_order"),[dict(id=3),dict(id=2)])
        self.assertEqual(self.rows("SELECT job_id FROM bf_allocation_history WHERE action='Truck assigned'"),[dict(job_id=3)])
        self.assertEqual(len(self.rows('SELECT id FROM bf_run_acceptance_history')),1)

    def test_a_closed_day_or_conflicting_truck_cannot_take_approved_stops(self):
        self.unassign()
        self.start()
        self.accept_overview()
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO bf_manual_day_closures VALUES('QLD',?,?,1,'Admin','{}')",
                         (RUN_DATE,self.time.isoformat()))
        self.assertIn('closed by admin',self.choose().text)
        with sqlite3.connect(self.path) as conn:
            conn.execute('DELETE FROM bf_manual_day_closures')
            conn.execute('INSERT OR REPLACE INTO bf_runs(truck_id,run_date,driver_id) VALUES(1,?,1)',(RUN_DATE,))
        self.assertIn('vehicle is unavailable',self.choose().text)
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_jobs WHERE id=2')[0]['truck_id'])
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_workdays')[0]['truck_id'])
        self.assertFalse(self.rows('SELECT * FROM bf_run_acceptance_history'))

    def test_changed_bins_invalidate_review_and_foreign_or_unpublished_stops_stay_out(self):
        self.unassign()
        self.start()
        self.accept_overview()
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_job_bins SET bin_id=5,bin_code='BF000005' WHERE job_id=2 AND bin_id=3")
        self.assertIn('Review and accept the current daily overview',self.choose().text)
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_jobs WHERE id=2')[0]['truck_id'])
        for clause in ("driver_id=1","driver_id=NULL","state='NSW'","approval_status='pending'",
                       "schedule_live=0","status='cancelled'","scheduled_date='2026-10-20'"):
            with sqlite3.connect(self.path) as conn:
                conn.execute("UPDATE bf_jobs SET driver_id=?,state='QLD',approval_status='approved',schedule_live=1,"
                             "status='scheduled',scheduled_date=?, "+clause+" WHERE id=2",(self.uid,RUN_DATE))
            self.assertNotIn('BF-000002',self.client.get('/binflow/driver/my-day').text,clause)

    def test_late_stop_cannot_change_a_truck_after_loading_starts(self):
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        self.post('/logout')
        self.login()
        self.job(deliver=(5,),site=4,legacy=False)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_jobs SET driver_id=? WHERE id=3',(self.uid,))
        self.post('/logout')
        self.login('employee','phonedriver')
        version = self.client.get('/binflow/driver/1/day/state').json['pending_version']
        self.assertTrue(version)
        self.assertTrue(self.scan('load','BF000003').json['ok'])
        day = self.rows('SELECT id FROM bf_workdays')[0]['id']
        self.post(f'/binflow/driver/my-day/{day}/vehicle',dict(state='QLD',truck_id=1,attach_version=version))
        self.assertIsNone(self.rows('SELECT truck_id FROM bf_jobs WHERE id=3')[0]['truck_id'])
        self.assertTrue(self.rows('SELECT loaded_at FROM bf_job_bins WHERE bin_id=3')[0]['loaded_at'])
        self.assertNotIn('Add approved stops',self.client.get('/binflow/driver/1/day').text)
