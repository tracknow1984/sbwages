import json
import re
import sqlite3
import unittest
from datetime import timedelta

import test_binflow_rollout_scans as rollout
from binflow_helpers import RUN_DATE
from binflow_rollout_stock import pool, retained_balance
from binflow_stop_exceptions import ensure_day_open

class ManualCloseTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run'):
        locals()[method] = getattr(rollout.RolloutScanTests,method)

    def test_close_active_partial_rollout_and_reuse_empty_stock(self):
        self.prepare_run()
        for code in ('BF000005','BF000006','BF000007'):
            self.assertTrue(self.scan('load',code).json['ok'])
        self.action('depart')
        self.action('client-arrival',job_id=3)
        self.assertTrue(self.scan('deliver','BF000006').json['ok'])
        path='/binflow/collection-calendar/close-day'
        form=dict(state='QLD',date=RUN_DATE,decision='close')
        self.assertEqual(self.post(path,form,follow=False).status_code,403)
        self.post('/logout')
        self.login()
        self.assertIn('Close QLD day',self.client.get('/binflow/collection-calendar?state=QLD&date='+RUN_DATE).text)
        self.assertIn('Ready for rollout',self.client.get(path,query_string=form).text)
        self.assertIn('Day closed by',self.post(path,form).text)
        self.assertIn('Day closed by',self.post(path,form).text)
        logs=self.rows('SELECT * FROM bf_manual_day_closures')
        self.assertEqual(len(logs),1)
        report=json.loads(logs[0]['summary'])
        self.assertEqual(report['open'],0)
        self.assertEqual(sorted(code for group in report['inventory'] for code in group['codes']),['BF000005','BF000007'])
        self.assertEqual(self.rows("SELECT status FROM bf_jobs WHERE id=3")[0]['status'],'complete')
        self.assertIsNone(self.rows('SELECT pod_signed_at FROM bf_jobs WHERE id=3')[0]['pod_signed_at'])
        self.assertEqual(self.rows('SELECT truck_id,truck_load FROM bf_bins WHERE id=5')[0],dict(truck_id=1,truck_load='empty'))
        self.assertEqual(self.rows('SELECT location_id FROM bf_bins WHERE id=6')[0]['location_id'],3)
        self.assertIsNone(self.rows('SELECT finished_at FROM bf_workdays')[0]['finished_at'])
        with sqlite3.connect(self.path) as conn:
            conn.row_factory=sqlite3.Row
            with self.assertRaises(ValueError):
                ensure_day_open(conn,'QLD',RUN_DATE)
            ensure_day_open(conn,'NSW',RUN_DATE)
            self.assertEqual(pool(conn,1,RUN_DATE),[])
            next_day=(self.time+timedelta(days=1)).date().isoformat()
            from binflow_stop_exceptions import copy_stop
            source=conn.execute('SELECT * FROM bf_jobs WHERE id=4').fetchone()
            jid=copy_stop(conn,source,next_day,self.uid,RUN_DATE)
            conn.execute("UPDATE bf_jobs SET truck_id=1,schedule_live=1,approval_status='approved' WHERE id=?",(jid,))
            conn.execute('INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(?,1)',(jid,))
            self.assertIsNone(retained_balance(conn,1,next_day))
            conn.execute('INSERT INTO bf_runs(truck_id,run_date,driver_id,accepted_at) VALUES(1,?,?,?)',(next_day,self.uid,next_day))
            balance=retained_balance(conn,1,next_day)
            self.assertEqual({r['code'] for r in balance['loads']},{'BF000005','BF000007'})
            self.assertEqual(pool(conn,1,next_day),[])
        self.post('/logout')
        self.login('employee','phonedriver')
        self.assertEqual(self.stage(),'office_closed')

    def prepare_next_rollout(self,site,quantities):
        import secrets
        from test_binflow_workday import DriverWorkdayTests
        self.prepare_run()
        self.assertTrue(self.scan('load','BF000005').json['ok'])
        self.post('/logout')
        self.login()
        self.post('/binflow/collection-calendar/close-day',dict(state='QLD',date=RUN_DATE,decision='close'))
        self.post('/logout')
        self.login('employee','phonedriver')
        self.time+=timedelta(hours=8)
        DriverWorkdayTests.finish(self)
        self.assertIsNotNone(self.rows('SELECT finished_at FROM bf_workdays')[0]['finished_at'])
        self.time+=timedelta(hours=16)
        next_day=self.time.date().isoformat()
        self.post('/logout')
        self.login()
        booking=self.post('/binflow/pickups/new',dict(purpose='empty_delivery',site_id=site,warehouse_id=1,
            scheduled_date=next_day,truck_id=1,request_key=secrets.token_urlsafe(24),**quantities))
        self.assertIn('awaiting approval',booking.text)
        jid=self.rows('SELECT MAX(id) AS id FROM bf_jobs')[0]['id']
        self.assertIn('Allocation approved',self.post(f'/binflow/pickups/{jid}/review',dict(decision='approve')).text)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        day=self.rows('SELECT id FROM bf_workdays WHERE work_date=?',(next_day,))[0]
        self.assertIn('Vehicle prestart',self.post(f'/binflow/driver/my-day/{day["id"]}/vehicle',dict(state='QLD',truck_id=1)).text)
        url='/binflow/driver/1/day'
        self.assertNotIn('Use truck balance',self.client.get(url+'?date='+next_day).text)
        self.simple_prestart(run_date=next_day)
        return next_day,jid,url

    def test_next_driver_day_delivers_retained_bin_without_reloading(self):
        next_day,jid,url=self.prepare_next_rollout(4,dict(rollout_qty_1=1))
        page=self.client.get(url+'?date='+next_day).text
        self.assertIn('Use truck balance for today’s run',page)
        self.assertIn('1 empty bin',page)
        self.assertIn('Your scheduled load is ready',page)
        token=re.search(r'name="balance_version" value="([a-f0-9]+)"',page)[1]
        self.post(url+'/depart',dict(date=next_day))
        self.assertEqual(self.client.get(url+'/state?date='+next_day).json['stage'],'truck_balance')
        self.assertIn('balance changed',self.post(url+'/use-balance',dict(date=next_day,balance_version='stale')).text)
        for _ in range(2):
            self.post(url+'/use-balance',dict(date=next_day,balance_version=token))
        history=self.rows("SELECT * FROM bf_run_acceptance_history WHERE action='Truck balance confirmed'")
        self.assertEqual([(x['user_id'],x['run_date']) for x in history],[(self.uid,next_day)])
        self.assertEqual([r['code'] for r in json.loads(history[0]['manifest'])],['BF000005'])
        self.assertEqual(self.client.get(url+'/state?date='+next_day).json['stage'],'ready')
        self.post(url+'/depart',dict(date=next_day))
        self.post(url+'/client-arrival',dict(date=next_day,job_id=jid))
        self.assertTrue(self.post(url+'/scan-bin',dict(date=next_day,action='deliver',code='BF000005'),follow=False).json['ok'])
        self.assertEqual(self.rows('SELECT location_id FROM bf_bins WHERE id=5')[0]['location_id'],4)
        self.assertEqual(len(self.rows("SELECT * FROM bf_events WHERE bin_id=5 AND event='Empty bin scanned onto truck'")),1)

    def test_office_records_only_confirmed_bins_on_a_closed_rollout(self):
        self.prepare_run()
        for code in ('BF000005','BF000006','BF000007'):
            self.assertTrue(self.scan('load',code).json['ok'])
        self.post('/logout')
        self.login()
        path='/binflow/collection-calendar/close-day'
        form=dict(state='QLD',date=RUN_DATE)
        self.post(path,dict(**form,decision='close'))
        closing_record=self.rows('SELECT * FROM bf_manual_day_closures')
        correction=dict(**form,decision='delivery',job_id=3)
        for codes in ('BF000005,BF000002','BF000005,BF000006','BF000005,BF000005'):
            self.post(path,dict(**correction,codes=codes))
            self.assertEqual(self.rows('SELECT truck_id FROM bf_bins WHERE id=5'),[{'truck_id':1}])
            self.assertEqual(self.rows("SELECT status FROM bf_jobs WHERE id=3")[0]['status'],'cancelled')
        page=self.post(path,dict(**correction,codes='bf000005'))
        self.assertIn('Deliveries recorded after close',page.text)
        self.assertIn('BF000005',page.text)
        self.assertEqual(self.rows('SELECT location_id,status,truck_id FROM bf_bins WHERE id=5'),
                         [dict(location_id=3,status='at_client',truck_id=None)])
        self.assertEqual(self.rows('SELECT status,pod_signed_at FROM bf_jobs WHERE id=3'),[dict(status='complete',pod_signed_at=None)])
        pending=self.rows('SELECT * FROM bf_stop_exceptions WHERE original_id=3')[0]
        self.assertNotEqual(pending['job_id'],3)
        self.assertEqual(self.rows('SELECT size_id,item_id FROM bf_rollout_slots WHERE job_id=?',(pending['job_id'],)),
                         [dict(size_id=3,item_id=None)])
        self.post(path,dict(**correction,codes='BF000005'))
        self.assertEqual(len(self.rows("SELECT * FROM bf_events WHERE job_id=3 AND from_truck=1 AND to_location=3")),1)
        self.assertEqual(self.rows('SELECT * FROM bf_manual_day_closures'),closing_record)
        self.post(path,dict(**form,decision='delivery',job_id=pending['job_id'],codes='BF000007'))
        self.assertFalse(self.rows("SELECT * FROM bf_stop_exceptions WHERE original_id=3 AND decision='pending'"))
        self.assertEqual(self.rows('SELECT location_id FROM bf_bins WHERE id=7')[0]['location_id'],3)

    def test_carry_balance_with_shortfall_loads_only_additional_bin(self):
        day,jid,url=self.prepare_next_rollout(3,dict(rollout_qty_1=1,rollout_qty_3=1))
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_workdays SET flow_version=1 WHERE work_date=?',(day,))
        page=self.client.get(url+'?date='+day).text
        self.assertIn('scan 1 additional bin',page)
        self.assertIn('Use truck balance for today’s run',page)
        token=re.search(r'name="balance_version" value="([a-f0-9]+)"',page)[1]
        self.post(url+'/use-balance',dict(date=day,balance_version=token))
        self.assertEqual(self.client.get(url+'/state?date='+day).json['stage'],'load')
        self.assertTrue(self.post(url+'/scan-bin',dict(date=day,action='load',code='BF000007'),follow=False).json['ok'])
        self.assertEqual(self.client.get(url+'/state?date='+day).json['stage'],'ready')
