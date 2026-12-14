"""Loading controls across staff profiles, multiple runs and physical bin IDs."""
import sqlite3
import unittest
from uuid import uuid4

import test_binflow_rollout_scans as rollout
import test_binflow_journey as journey
import test_binflow_driver_calendar as calendar
from binflow_acceptance import manifest
from binflow_helpers import RUN_DATE


class BookingTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run'):
        locals()[method] = getattr(rollout.RolloutScanTests,method)

    def reserve(self, *bids):
        self.post('/logout')
        self.login()
        self.post('/binflow/setup',dict(action='site',name='Another booking',state='QLD',client_id=2,address='4 Client Road'))
        self.job(deliver=bids,site=6,legacy=False)
        self.assertEqual(len(self.rows('SELECT id FROM bf_job_bins WHERE job_id=5 AND active=1')),len(bids))
        self.post('/logout')
        self.login('employee','phonedriver')

    def test_reserved_qr_and_guided_scan_keep_future_approval_and_driver(self):
        self.prepare_run()
        self.reserve(5)
        future = '2026-10-23'
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('UPDATE bf_jobs SET scheduled_date=?,driver_id=?,truck_id=1,schedule_live=1 WHERE id=5',(future,self.uid))
            signature = manifest(conn,1,future)[2]
            conn.execute("""INSERT INTO bf_runs(truck_id,run_date,driver_id,accepted_at,accepted_by,accepted_manifest)
                         VALUES(1,?,?,'original',?,?)""",(future,self.uid,self.uid,signature))
            conn.execute("UPDATE bf_bins SET tare_g=7300 WHERE id=4")
        route='/binflow/qr/'+self.rows('SELECT token FROM bf_bins WHERE id=5')[0]['token']+'/driver/load'
        page=self.client.get(route)
        self.assertIn('Allocate this bin to truck',page.text)
        self.assertNotIn('Another booking',page.text)
        self.assertIn('Truck loading recorded',self.post(route,dict(job_id=3)).text)
        self.assertTrue(self.scan('load','BF000005').json['duplicate'])
        self.assertEqual(self.rows('SELECT bin_id,bin_code,tare_g FROM bf_job_bins WHERE job_id=5 AND active=1'),
                         [dict(bin_id=4,bin_code='BF000004',tare_g=7300)])
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            updated = manifest(conn,1,future)[2]
        self.assertNotEqual(signature,updated)
        self.assertEqual(self.rows('SELECT accepted_by,accepted_at,accepted_manifest FROM bf_runs WHERE run_date=?',(future,)),
                         [dict(accepted_by=self.uid,accepted_at='original',accepted_manifest=updated)])
        # Subsequent stock changes must never legitimise a separate, unreviewed route edit.
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_jobs SET notes='Unreviewed change' WHERE id=5")
        self.assertTrue(self.scan('load','BF000004').json['ok'])
        self.assertEqual(self.rows('SELECT accepted_manifest FROM bf_runs WHERE run_date=?',(future,)),
                         [dict(accepted_manifest=updated)])
        self.assertEqual(self.rows('SELECT bin_id FROM bf_job_bins WHERE job_id=5'),[dict(bin_id=6)])
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id IN (3,4)'))
        self.assertTrue(self.scan('load','BF000007').json['ok'])
        self.assertEqual(self.stage(),'ready')

    def test_shortage_keeps_booking_and_custody_intact(self):
        self.prepare_run()
        self.reserve(4,5,6)
        before=self.rows('SELECT * FROM bf_job_bins ORDER BY id')
        result=self.scan('load','BF000005')
        self.assertEqual(result.status_code,409)
        self.assertIn('No spare empty',result.json['message'])
        self.assertEqual(self.rows('SELECT * FROM bf_job_bins ORDER BY id'),before)
        self.assertFalse(self.rows('SELECT * FROM bf_rollout_loads'))
        self.assertFalse(self.rows('SELECT id FROM bf_bins WHERE truck_id=1'))

    def test_protect_movements_and_closed_bookings(self):
        self.prepare_run()
        self.reserve(5)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_job_bins SET loaded_at='saved' WHERE job_id=5")
        self.assertEqual(self.scan('load','BF000005').status_code,409)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_job_bins SET loaded_at=NULL WHERE job_id=5")
            conn.execute("UPDATE bf_jobs SET status='complete' WHERE id=5")
        self.assertEqual(self.scan('load','BF000005').status_code,409)
        self.assertEqual(self.rows('SELECT bin_id FROM bf_job_bins WHERE job_id=5'),[dict(bin_id=5)])
        self.assertFalse(self.rows('SELECT * FROM bf_rollout_loads'))


class StaffTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan'):
        locals()[method] = getattr(journey.DriverJourneyTests,method)
    url = '/binflow/load-truck'

    def helper(self, role='warehouse', state='QLD'):
        with sqlite3.connect(self.path) as conn:
            self.loader = conn.execute("""INSERT INTO users(role,first_name,last_name,email,username,password_hash,
                    business_role,extra_business_roles,working_state) SELECT 'employee','Warehouse','Helper','loader@example.com',
                    'helper',password_hash,?,?,? FROM users WHERE id=?""",
                    ('' if role=='warehouse' else role,'warehouse' if role=='warehouse' else '',state,self.uid)).lastrowid
        self.post('/logout')
        self.login('employee','helper')
        self.target = self.url+'/'+str(self.rows('SELECT id FROM bf_workdays WHERE user_id=?',(self.uid,))[0]['id'])

    def save(self, code, **values):
        with self.client.session_transaction() as s:
            fields = dict(csrf=s['csrf'],truck_id=1,date=RUN_DATE,code=code,action='load')
        fields.update(values)
        return self.client.post(self.target,data=fields,headers={'Accept':'application/json'})

    def test_load_only_warehouse_access_with_driver_controls_and_replay(self):
        self.post('/logout')
        self.login()
        self.job(deliver=(5,),site=4,legacy=False)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        self.choose()
        self.assertNotIn('QLD day truck',self.client.get(self.url).text)
        self.simple_prestart()
        owner=self.rows('SELECT driver_id,accepted_at,accepted_by FROM bf_runs WHERE truck_id=1')
        self.helper()
        self.assertIn('QLD day truck',self.client.get(self.url).text)
        page=self.client.get(self.target).text
        self.assertIn('2 still to load',page)
        self.assertNotIn('Alpha QLD',page)
        self.assertNotIn('Client Beta',page)
        self.assertIn('data-camera-start',page)
        self.assertEqual(self.client.get('/binflow/driver/1/day?date='+RUN_DATE).status_code,403)
        for override in [dict(action='deliver'),dict(action='unload'),dict(date='2026-10-21'),dict(truck_id=2)]:
            self.assertEqual(self.save('BF000005',**override).status_code,409)
        self.assertFalse(self.rows('SELECT * FROM bf_bins WHERE truck_id=1'))
        receipt=dict(device_owner=self.loader,device_scan_id=str(uuid4()),device_captured_at=RUN_DATE+'T00:30:00Z')
        result=self.save('BF000005',**receipt)
        self.assertTrue(result.json['ok'],result.json)
        self.assertIn('1 still to load',result.json['html'])
        self.assertTrue(self.save('BF000005',**receipt).json['replayed'])
        self.assertTrue(self.save('BF000005').json['duplicate'])
        self.assertEqual(self.rows("SELECT actor FROM bf_events WHERE event='Empty bin scanned onto truck' AND bin_id=5"),
                         [dict(actor='Warehouse Helper')])
        self.assertEqual(self.rows("SELECT actor,user_id FROM bf_run_acceptance_history WHERE action='Empty bin substituted'"),
                         [dict(actor='Warehouse Helper',user_id=self.loader)])
        self.assertEqual(self.rows('SELECT driver_id,accepted_at,accepted_by FROM bf_runs WHERE truck_id=1'),owner)
        self.assertEqual(self.rows('SELECT user_id FROM bf_workdays'),[dict(user_id=self.uid)])
        self.post('/logout')
        self.login('employee','phonedriver')
        state=self.client.get('/binflow/driver/1/day/state?date='+RUN_DATE+'&load_count=2').json
        self.assertIn('1 × 240 L',state['loading_html'])
        self.assertTrue(self.scan('load','BF000005').json['duplicate'])
        self.assertTrue(self.scan('load','BF000004').json['ok'])
        self.assertEqual(self.stage(),'ready')

    def test_four_small_loaded_then_three_reserved_small_and_four_large(self):
        # Reproduce the VIC load mix with two fixed stops and a quantity-based rollout.
        self.post('/logout')
        self.login()
        self.job(deliver=(5,6),site=4,legacy=False)
        self.post('/binflow/pickups/3/truck',dict(truck_id=1))
        for name in ('Rollout','Separate booking'):
            self.post('/binflow/setup',dict(action='site',name=name,state='QLD',client_id=2,address='4 Client Road'))
        self.post('/binflow/locations/6/requirements',dict(version=0,quantity_1=3,quantity_2=0,quantity_3=4))
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=1,quantity=6))
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=3,quantity=4))
        self.post('/binflow/pickups/new',dict(purpose='empty_delivery',site_id=6,warehouse_id=1,
            scheduled_date=RUN_DATE,request_key=uuid4().hex,rollout_qty_1=3,rollout_qty_3=4))
        self.post('/binflow/pickups/4/review',dict(decision='approve'))
        self.post('/binflow/pickups/4/truck',dict(truck_id=1))
        self.job(deliver=(7,8,9),site=7,legacy=False)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        for bid in (3,4,5,6):
            self.assertTrue(self.scan('load',f'BF{bid:06d}').json['ok'])
        saved=self.rows('SELECT id,bin_id,loaded_at FROM bf_job_bins WHERE loaded_at IS NOT NULL ORDER BY id')
        self.helper('contractor')
        page=self.client.get(self.target).text
        self.assertIn('3 × 240 L',page)
        self.assertIn('4 × 1100 L',page)
        for bid in (7,13,9,15,8,14,16):
            result=self.save(f'BF{bid:06d}')
            self.assertTrue(result.json['ok'],result.json)
        self.assertIn('All scheduled empties loaded',result.json['html'])
        self.assertEqual(self.save('BF000010').status_code,409)
        self.assertEqual(self.rows('SELECT id,bin_id,loaded_at FROM bf_job_bins WHERE loaded_at IS NOT NULL ORDER BY id'),saved)
        self.assertEqual(self.rows('SELECT bin_id FROM bf_job_bins WHERE job_id=5 AND active=1 ORDER BY bin_id'),
                         [dict(bin_id=x) for x in (10,11,12)])
        self.assertEqual(len(self.rows('SELECT * FROM bf_bins WHERE truck_id=1')),11)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.assertEqual(self.stage(),'ready')

    def test_simultaneous_driver_and_warehouse_scans_swap_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.post('/logout')
        self.login()
        self.job(deliver=(5,),site=4,legacy=False)
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        with self.client.session_transaction() as session:
            driver=dict(session)
        self.helper()
        with self.client.session_transaction() as session:
            staff=dict(session)

        def scan_both(pair):
            url,account=pair
            client=self.app.test_client()
            with client.session_transaction() as session:
                session.update(account)
            return client.post(url,data=dict(date=RUN_DATE,code='BF000005',truck_id=1,
                               action='load',csrf=account['csrf']),headers={'Accept':'application/json'})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses=list(pool.map(scan_both,[('/binflow/driver/1/day/scan-bin',driver),(self.target,staff)]))
        self.assertEqual([r.status_code for r in responses],[200,200])
        self.assertEqual(sum(r.json['duplicate'] for r in responses),1)
        self.assertEqual(self.rows("SELECT id FROM bf_bins WHERE truck_id=1"),[dict(id=5)])
        self.assertEqual(self.rows("SELECT bin_id FROM bf_job_bins WHERE job_id=3 AND active=1"),[dict(bin_id=3)])
        self.assertEqual(len(self.rows("SELECT id FROM bf_events WHERE event='Replacement empty reserved'")),1)

    def test_labour_limited_to_local_live_truck_and_no_extra_access(self):
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        self.helper('labour','NSW')
        self.assertNotIn('QLD day truck',self.client.get(self.url).text)
        self.assertEqual(self.save('BF000003').status_code,409)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE users SET working_state='QLD' WHERE id=?",(self.loader,))
        self.assertEqual(self.client.get('/binflow/driver/1/day?date='+RUN_DATE).status_code,403)
        self.assertTrue(self.save('BF000003').json['ok'])
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_workdays SET break_started_at='2026-10-19T10:00:00+10:00'")
        self.assertEqual(self.save('BF000004').status_code,409)
        self.assertEqual(self.rows('SELECT id FROM bf_bins WHERE truck_id=1'),[dict(id=3)])


class PreloadBookingTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run',
                   'returned','preload','preload_url','target'):
        locals()[method] = getattr(calendar.PreloadTests,method)

    def test_preload_exchanges_only_the_warehouse_label(self):
        self.returned()
        self.post('/logout')
        self.login()
        self.post('/binflow/setup',dict(action='site',name='Another booking',state='QLD',client_id=2,address='4 Client Road'))
        self.post('/binflow/pickups/new',dict(site_id=6,warehouse_id=1,scheduled_date='2026-10-23',
                  request_key=uuid4().hex, deliver=[10]))
        self.assertEqual(self.rows('SELECT bin_id FROM bf_job_bins WHERE job_id=6'),[dict(bin_id=10)])
        self.post('/logout')
        self.login('employee','phonedriver')
        self.assertTrue(self.preload()['ok'])
        self.assertTrue(self.preload()['duplicate'])
        # Bin 4 was still at the depot after today's rollout. Bin 3 is damaged.
        self.assertEqual(self.rows('SELECT bin_id FROM bf_job_bins WHERE job_id=6'),[dict(bin_id=4)])
        self.assertEqual(self.rows('SELECT approval_status FROM bf_jobs WHERE id=6'),[dict(approval_status='pending')])
