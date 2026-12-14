import json
import secrets
import sqlite3
import unittest

from binflow_helpers import RUN_DATE
import test_binflow_journey as journey


class RolloutScanTests(unittest.TestCase):
    post, rows, login, job = journey.DriverJourneyTests.post, journey.DriverJourneyTests.rows, journey.DriverJourneyTests.login, journey.DriverJourneyTests.job
    initial_delivery, exchange = journey.DriverJourneyTests.initial_delivery, journey.DriverJourneyTests.exchange
    stamp, choose, stage = journey.DriverJourneyTests.stamp, journey.DriverJourneyTests.choose, journey.DriverJourneyTests.stage
    start, accept_overview, simple_prestart = journey.DriverJourneyTests.start, journey.DriverJourneyTests.accept_overview, journey.DriverJourneyTests.simple_prestart
    action, scan, tearDown = journey.DriverJourneyTests.action, journey.DriverJourneyTests.scan, journey.DriverJourneyTests.tearDown

    def setUp(self):
        journey.DriverJourneyTests.setUp(self)
        self.post('/logout')
        self.login()
        # The fixture has two bins at Alpha and one exact-ID swap. Remove the unstarted
        # swap via the office to leave normal warehouse stock for two rollout stops.
        self.post('/binflow/pickups/2/cancel',dict(reason='Replaced by empty rollout'))
        for site, small, large in [(3,3,1),(4,1,0)]:
            self.post(f'/binflow/locations/{site}/requirements',dict(version=0,quantity_1=small,quantity_2=0,quantity_3=large))
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=3,quantity=1))
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=2,quantity=1))
        self.post('/binflow/bins',dict(warehouse_id=2,size_id=1,quantity=1))
        self.post('/binflow/bins/3/condition',dict(service_version=1,service_status='damaged'))

    def book(self, site, **sizes):
        return self.post('/binflow/pickups/new',dict(purpose='empty_delivery',site_id=site,warehouse_id=1,
            scheduled_date=RUN_DATE,request_key=secrets.token_urlsafe(24),**sizes))

    def prepare_run(self):
        self.assertIn('Schedule empty-bin delivery',self.client.get('/binflow/pickups/new?purpose=empty_delivery&site=3').text)
        self.assertIn('exceed the remaining',self.book(3,rollout_qty_1=2).text)
        for site, sizes in [(3,dict(rollout_qty_1=1,rollout_qty_3=1)),(4,dict(rollout_qty_1=1))]:
            self.assertIn('awaiting approval',self.book(site,**sizes).text)
            jid=self.rows('SELECT MAX(id) AS id FROM bf_jobs')[0]['id']
            self.assertIn('Allocation approved.',self.post(f'/binflow/pickups/{jid}/review',dict(decision='approve')).text)
            self.post(f'/binflow/pickups/{jid}/truck',dict(truck_id=1))
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id IN (3,4)'))
        self.assertIn('exceed the remaining',self.book(4,rollout_qty_1=1).text)
        self.post('/logout');self.login('employee','phonedriver')
        self.start();self.accept_overview();self.choose();self.simple_prestart()
        self.assertEqual(self.stage(),'load')

    def test_driver_moves_current_to_end_and_reschedules_upcoming_rollout(self):
        self.prepare_run()
        for code in ['BF000005','BF000006','BF000007']:
            self.assertTrue(self.scan('load',code).json['ok'])
        page=self.action('depart')
        self.assertIn('Does this job need to be rescheduled?',page.text)
        self.assertIn('Change today’s stop order',page.text)
        self.action('cancel-stop',job_id=3,decision='later',reason='Loading dock occupied')
        self.assertEqual(self.rows("SELECT id FROM bf_jobs WHERE status='scheduled' AND truck_id=1 ORDER BY run_order,id"),
                         [dict(id=4),dict(id=3)])
        self.assertEqual(self.stage(),'navigate')
        self.action('cancel-stop',job_id=3,decision='reschedule',new_date=RUN_DATE,reason='Closed')
        self.assertFalse(self.rows('SELECT * FROM bf_stop_exceptions WHERE job_id=3'))
        self.assertEqual(self.rows('SELECT status FROM bf_jobs WHERE id=3'),[dict(status='scheduled')])
        args=dict(job_id=3,decision='reschedule',new_date='2026-11-03',reason='Client requested another day')
        response=self.action('cancel-stop',**args)
        self.assertIn('Admin received your reschedule request',response.text)
        self.action('cancel-stop',**args)
        self.assertEqual(self.rows('SELECT decision,replacement_id,reschedule_requested FROM bf_stop_exceptions WHERE job_id=3'),
                         [dict(decision='pending',replacement_id=None,reschedule_requested=1)])
        driver=self.client
        self.client=self.app.test_client()
        self.login()
        self.post('/binflow/cancelled-jobs/3',dict(decision='rescheduled',date='2026-11-03'))
        self.client=driver
        self.assertEqual(self.rows("""SELECT e.decision,j.approval_status,j.scheduled_date,j.schedule_live
            FROM bf_stop_exceptions e JOIN bf_jobs j ON j.id=e.replacement_id WHERE e.job_id=3"""),
            [dict(decision='rescheduled',approval_status='pending',scheduled_date='2026-11-03',schedule_live=0)])
        self.assertEqual(len(self.rows('SELECT * FROM bf_rollout_slots WHERE job_id>4')),2)
        week=self.rows("SELECT plan_json FROM bf_schedule_weeks WHERE state='QLD' AND week_start='2026-11-02'")[0]
        self.assertEqual(sum(i.get('job_id')==5 for i in json.loads(week['plan_json'])['days'][1]['items']),1)
        self.assertEqual(self.stage(),'navigate')
        self.assertEqual(len(self.rows('SELECT * FROM bf_bins WHERE truck_id=1')),3)

    def test_driver_signs_own_rollout_before_finish(self):
        from datetime import timedelta
        import re
        from pod_helpers import SIGNATURE, SIGNING_PLACE
        from test_binflow_workday import DriverWorkdayTests
        self.prepare_run()
        for code in ['BF000005','BF000006','BF000007']:
            self.assertTrue(self.scan('load',code).json['ok'])
        self.action('depart')
        for job_id, codes in [(3,['BF000006','BF000007']),(4,['BF000005'])]:
            self.action('client-arrival',job_id=job_id)
            for code in codes:
                self.assertTrue(self.scan('deliver',code).json['ok'])
        self.action('depot-arrival',warehouse_id=1)
        self.time+=timedelta(hours=8)
        url='/binflow/driver/pods?date='+RUN_DATE
        self.assertIn(url,self.client.get('/binflow/driver/my-day',follow_redirects=True).text)
        self.assertIn('sign your ready PODs',DriverWorkdayTests.finish(self).text)
        self.assertIsNone(self.rows('SELECT finished_at FROM bf_workdays')[0]['finished_at'])
        self.assertNotIn('name="pod"',self.client.get('/binflow/driver/pods?date=2026-10-20').text)
        def payload():
            page=self.client.get(url)
            return dict(version=re.search('name="version" value="([^"]+)"',page.text)[1],
                        confirm='yes',signature=SIGNATURE,pod=['3','4'],**SIGNING_PLACE)
        form=payload()
        self.assertIn('list changed',self.post(url,dict(form,pod=['1','3'])).text)
        self.post(url,dict(form,signature='[]'))
        self.post(url,dict(form,confirm=''))
        self.assertFalse(self.rows('SELECT id FROM bf_jobs WHERE pod_signed_at IS NOT NULL'))
        self.assertIn('POD signed off.',self.post(url,dict(form,pod=['3'])).text)
        self.assertIn('list changed',self.post(url,form).text)
        self.assertIn('sign your ready PODs',DriverWorkdayTests.finish(self).text)
        self.assertIn('2 signed',self.post(url,dict(payload(),pod=['4'])).text)
        signed=self.rows('SELECT pod_signed_by,pod_snapshot,pod_signature FROM bf_jobs WHERE pod_signed_at IS NOT NULL')
        self.assertEqual(len(signed),2)
        for row in signed:
            self.assertEqual(row['pod_signed_by'],self.uid)
            self.assertEqual(json.loads(row['pod_snapshot'])['signed_role'],'driver')
            self.assertTrue(row['pod_signature'])
        self.assertIn('Driver final sign-off', self.client.get('/binflow/pickups/3/pod').text)
        self.assertIn('Awaiting sign off (0)',self.client.get('/binflow/pods?view=unfinished&date='+RUN_DATE).text)
        self.assertIn('Your work is saved',DriverWorkdayTests.finish(self).text)
        self.post('/logout')
        self.login()
        self.assertEqual(self.client.get(url).status_code,403)

    def test_qld_temporary_rollout_driver_loads_and_delivers_four_small_per_large(self):
        register = '/binflow/collection-calendar/rollout?state=QLD&date='+RUN_DATE
        self.assertIn('QLD temporary 240 L rollout enabled', self.post(register,dict(action='qld_sizes',mode='temporary')).text)
        page=self.client.get('/binflow/pickups/new?purpose=empty_delivery&site=3&warehouse=1').text
        self.assertIn('<select name="rollout_qty_1"',page)
        self.assertIn('<option value="5" selected>',page)
        self.assertNotIn('name="rollout_qty_3"',page)
        self.assertIn('exceed the remaining', self.book(3,rollout_qty_3=1).text)
        self.post('/binflow/bins',dict(warehouse_id=1,size_id=1,quantity=2))
        self.assertIn('awaiting approval',self.book(3,rollout_qty_1=5).text)
        self.post('/binflow/pickups/3/review',dict(decision='approve'))
        self.post('/binflow/pickups/3/truck',dict(truck_id=1))
        self.post('/logout')
        self.login('employee','phonedriver')
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        self.assertEqual(self.stage(),'load')
        self.assertEqual(self.scan('load','BF000007').status_code,409)
        codes=['BF000004','BF000005','BF000006','BF000010','BF000011']
        for code in codes:
            self.assertTrue(self.scan('load',code).json['ok'],code)
        self.action('depart')
        self.action('client-arrival',job_id=3)
        for code in codes:
            self.assertTrue(self.scan('deliver',code).json['ok'],code)
        self.assertEqual(self.stage(),'navigate_depot')
        self.assertEqual(len(self.rows('SELECT * FROM bf_bins WHERE location_id=3 AND size_id=1')),7)

    def test_any_matching_empty_assigned_only_at_site(self):
        self.prepare_run()
        for code in ['BF000008','BF000009','BF000003','BF000001']:
            self.assertEqual(self.scan('load',code).status_code,409,code)
        token=self.rows('SELECT token FROM bf_bins WHERE id=7')[0]['token']
        qr='/binflow/qr/'+token+'/driver/load'
        self.assertIn('Allocate this bin to truck',self.client.get(qr).text)
        self.assertIn('Truck loading recorded',self.post(qr,dict(job_id=3)).text)
        for code in ['BF000005','BF000006']:
            self.assertTrue(self.scan('load',code).json['ok'])
        self.assertTrue(self.scan('load','BF000006').json['duplicate'])
        self.assertEqual(self.stage(),'ready')
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id IN (3,4)'))
        self.assertEqual(len(self.rows("SELECT * FROM bf_events WHERE event='Empty bin scanned onto truck' AND job_id IS NULL")),3)
        self.assertEqual(self.scan('deliver','BF000006').status_code,409)
        day_url = '/binflow/driver/1/day?date=' + RUN_DATE
        expected = {r['id']: r['name'] for r in self.rows('SELECT id,name FROM bf_sizes')}
        def size_row(size_id, booked, left):
            return f'<th scope="row">{expected[size_id]}</th><td>{booked}</td><td><strong>{left}</strong>'
        self.action('depart')
        preview = self.client.get(day_url).text
        self.assertIn(size_row(1, 1, 1), preview)
        self.assertIn(size_row(3, 1, 1), preview)
        self.action('client-arrival',job_id=3)
        page = self.client.get('/binflow/driver/1/day?date='+RUN_DATE).text
        self.assertIn(size_row(1, 1, 1), page)
        self.assertIn(size_row(3, 1, 1), page)
        self.assertLess(page.index('Bins to drop at this stop'), page.index('data-camera-photo'))
        self.assertIn('Scan drop-off bin with phone camera', page)
        self.assertIn('capture="environment" data-qr-photo', page)
        self.assertLess(page.index('data-camera-photo'), page.index('Add drop-off photo (optional)'))
        self.assertNotIn('data-pickup-material', page)
        scanned = self.scan('deliver','BF000006').json
        self.assertTrue(scanned['ok'])
        self.assertIn(size_row(1, 1, 0), scanned['html'])
        self.assertIn(size_row(3, 1, 1), scanned['html'])
        self.assertEqual(self.scan('deliver','BF000005').status_code,409)
        self.assertEqual(self.stage(),'deliver')
        self.assertTrue(self.scan('deliver','BF000006').json['duplicate'])
        self.assertIn('Record delivery now',self.client.get('/binflow/qr/'+token+'/driver/delivery').text)
        self.assertIn('Delivery recorded',self.post('/binflow/qr/'+token+'/driver/delivery',dict(job_id=3)).text)
        self.assertEqual(self.stage(),'navigate')
        next_stop = self.client.get(day_url).text
        self.assertIn(size_row(1, 1, 1), next_stop)
        self.assertNotIn(size_row(3, 1, 1), next_stop)
        self.action('client-arrival',job_id=4)
        self.assertTrue(self.scan('deliver','BF000005').json['ok'])
        self.assertEqual(self.rows('SELECT bin_id,job_id FROM bf_job_bins WHERE job_id IN (3,4) ORDER BY bin_id'),
                         [dict(bin_id=5,job_id=4),dict(bin_id=6,job_id=3),dict(bin_id=7,job_id=3)])
        self.assertEqual([r['location_id'] for r in self.rows('SELECT location_id FROM bf_bins WHERE id IN (5,6,7) ORDER BY id')],[4,3,3])
        self.assertEqual(self.stage(),'navigate_depot')
        self.assertTrue(all(r['client_name'] is None for r in json.loads(self.rows('SELECT onboard_manifest FROM bf_runs WHERE truck_id=1')[0]['onboard_manifest'])))

    def test_office_corrects_size_of_a_pooled_empty_on_the_truck(self):
        self.prepare_run()
        for code in ('BF000005', 'BF000006', 'BF000007'):
            self.assertTrue(self.scan('load', code).json['ok'])
        self.action('depart')
        self.action('client-arrival', job_id=3)
        route = '/binflow/bins/5/edit'
        self.assertEqual(self.client.get(route).status_code, 403)
        driver = self.client
        self.client = self.app.test_client()
        self.login()
        self.assertIn('Save bin size', self.client.get(route).text)
        original = self.rows('SELECT * FROM bf_bins WHERE id=5')[0]
        loads = self.rows('SELECT * FROM bf_rollout_loads')
        slots = self.rows('SELECT * FROM bf_rollout_slots')
        version = self.rows('SELECT MAX(id) AS id FROM bf_events WHERE bin_id=5')[0]['id']
        form = dict(action='size', size_id=3, version=version)
        self.assertEqual(self.post(route, dict(form, version=0)).status_code, 400)
        self.assertEqual(self.post(route, dict(form, size_id=999)).status_code, 400)
        self.assertIn('BF000005 updated to 1100 L.', self.post(route, form).text)
        tare = self.rows('SELECT default_tare_g FROM bf_sizes WHERE id=3')[0]['default_tare_g']
        self.assertEqual(self.rows('SELECT * FROM bf_bins WHERE id=5')[0],
                         dict(original, size_id=3, tare_g=tare))
        self.assertEqual(self.rows('SELECT * FROM bf_rollout_loads'), loads)
        self.assertEqual(self.rows('SELECT * FROM bf_rollout_slots'), slots)
        self.assertIn('already 1100 L', self.post(route, form).text)
        self.assertEqual(len(self.rows("SELECT * FROM bf_events WHERE bin_id=5 AND event='Bin size corrected'")), 1)
        self.client = driver
        self.assertTrue(self.scan('deliver', 'BF000005').json['ok'])
        self.assertEqual(self.rows('SELECT bin_code,size_name,tare_g FROM bf_job_bins WHERE bin_id=5'),
                         [dict(bin_code='BF000005', size_name='1100 L', tare_g=tare)])

    def test_qr_scan_reports_whether_a_movement_was_saved_for_audio_feedback(self):
        self.prepare_run()
        with self.client.session_transaction() as session:
            csrf = session['csrf']
        token = self.rows('SELECT token FROM bf_bins WHERE id=7')[0]['token']
        route = '/binflow/qr/' + token + '/driver/load'
        headers = {'Accept': 'application/json'}
        invalid = self.client.post(route, data={'csrf': csrf}, headers=headers)
        self.assertEqual(invalid.status_code, 409)
        self.assertFalse(invalid.json['ok'])
        for duplicate in (False, True):
            result = self.client.post(route, data={'csrf': csrf, 'job_id': 3}, headers=headers)
            self.assertTrue(result.json['ok'])
            self.assertIs(result.json['duplicate'], duplicate)
            self.assertIn('Truck loading recorded', self.client.get(result.json['redirect']).text)

    def test_device_receipt_survives_lost_confirmation_and_binds_user_and_movement(self):
        from uuid import uuid4
        self.prepare_run()
        route = '/binflow/driver/1/day/scan-bin'
        session = self.client.get('/binflow/driver/scan-session').get_json()
        payload = dict(action='load', code='BF000005', date=RUN_DATE, truck_id='1',
                       device_owner=session['owner'], device_scan_id=str(uuid4()),
                       device_captured_at=RUN_DATE+'T00:30:00Z', csrf=session['csrf'])
        def post(**changes):
            return self.client.post(route, data=dict(payload, **changes), headers={'Accept': 'application/json'})
        self.assertEqual(post(device_owner='wrong-user').status_code, 403)
        self.assertEqual(post(truck_id='2').status_code, 409)
        self.assertEqual(post(code='unknown').status_code, 409)
        self.assertFalse(self.rows('SELECT * FROM bf_device_scans'))
        self.assertFalse(post().json['duplicate'])
        self.scan('load', 'BF000006')
        self.scan('load', 'BF000007')
        self.action('depart')
        self.action('client-arrival', job_id=3)
        self.assertTrue(post().json['replayed'])
        self.assertEqual(post(code='BF000006').status_code, 409)
        self.assertEqual(post(csrf='expired').status_code, 400)
        self.assertEqual(self.rows('SELECT captured_at FROM bf_device_scans'),
                         [dict(captured_at=payload['device_captured_at'])])
        self.assertEqual(len(self.rows('SELECT id FROM bf_rollout_loads WHERE bin_id=5')), 1)
        self.post('/logout')
        self.assertEqual(post().status_code, 401)

    def test_queued_delivery_retry_after_departing_only_acknowledges_the_original_bin_and_stop(self):
        from uuid import uuid4
        self.prepare_run()
        for code in ('BF000005', 'BF000006', 'BF000007'):
            self.assertTrue(self.scan('load', code).json['ok'])
        self.action('depart')
        self.action('client-arrival', job_id=3)
        self.scan('deliver', 'BF000006')
        self.scan('deliver', 'BF000007')
        self.assertEqual(self.stage(), 'navigate')
        session = self.client.get('/binflow/driver/scan-session').json
        payload = dict(action='deliver', code='BF000007', date=RUN_DATE, truck_id=1,
                       stop_id=3, scan_step='deliver:3', device_owner=session['owner'],
                       device_scan_id=str(uuid4()), device_captured_at=RUN_DATE+'T00:30:00Z', csrf=session['csrf'])

        def post(**changes):
            return self.client.post('/binflow/driver/1/day/scan-bin', data=dict(payload, **changes),
                                    headers={'Accept': 'application/json'})

        events = self.rows('SELECT * FROM bf_events ORDER BY id')
        self.assertEqual(post(code='BF000005').status_code, 409)
        self.assertEqual(post(stop_id=4, scan_step='deliver:4').status_code, 409)
        self.assertEqual(post(scan_step='deliver:4').status_code, 409)
        self.assertFalse(self.rows('SELECT * FROM bf_device_scans'))
        result = post()
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['duplicate'])
        self.assertTrue(post().json['replayed'])
        self.assertEqual(self.rows('SELECT scan_id FROM bf_device_scans'), [dict(scan_id=payload['device_scan_id'])])
        self.assertEqual(self.rows('SELECT * FROM bf_events ORDER BY id'), events)
        self.assertEqual(self.rows('SELECT location_id,truck_id FROM bf_bins WHERE id=5'),
                         [dict(location_id=None, truck_id=1)])
        self.assertEqual(self.stage(), 'navigate')
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_runs SET accepted_manifest='' WHERE truck_id=1 AND run_date=?", (RUN_DATE,))
        self.assertEqual(self.stage(), 'acceptance')
        self.assertTrue(post(device_scan_id=str(uuid4())).json['duplicate'])
        self.assertEqual(post(device_scan_id=str(uuid4()), code='BF000005', stop_id=4,
                              scan_step='deliver:4').status_code, 409)
        self.assertEqual(self.rows('SELECT * FROM bf_events ORDER BY id'), events)

    def test_partial_delivery_then_cancel_leaves_unassigned_stock_for_next_site_or_depot(self):
        self.prepare_run()
        for code in ['BF000006','BF000007','BF000005']:
            self.assertTrue(self.scan('load',code).json['ok'])
        self.action('depart');self.action('client-arrival',job_id=3)
        self.scan('deliver','BF000007')
        self.action('cancel-stop',job_id=3,decision='cancel',reason='Site only accepted the large bin')
        self.assertEqual(self.stage(),'navigate')
        self.action('client-arrival',job_id=4)
        self.assertTrue(self.scan('deliver','BF000006').json['ok'])
        self.action('depot-arrival',warehouse_id=1)
        self.assertEqual(self.stage(),'return_empty')
        self.assertTrue(self.scan('return_empty','BF000005').json['ok'])
        self.assertTrue(self.scan('return_empty','BF000005').json['duplicate'])
        self.assertEqual(self.rows('SELECT location_id,status FROM bf_bins WHERE id=5')[0],dict(location_id=1,status='empty'))
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE bin_id=5'))
        exc=self.rows("SELECT * FROM bf_stop_exceptions WHERE original_id=3")[0]
        with sqlite3.connect(self.path) as conn:
            conn.row_factory=sqlite3.Row
            from binflow_stop_exceptions import rebook
            missed=conn.execute('SELECT * FROM bf_jobs WHERE id=?',(exc['job_id'],)).fetchone()
            replacement=rebook(conn,missed,'2026-10-20',self.uid,'Operations',RUN_DATE)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM bf_rollout_slots WHERE job_id=? AND item_id IS NULL',(replacement,)).fetchone()[0],1)

    def test_schedule_before_stock_arrives_and_convert_an_existing_unstarted_delivery(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_bins SET service_status='damaged' WHERE location_id=1")
        self.assertIn('awaiting approval', self.book(3,rollout_qty_3=1).text)
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id=3'))
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_bins SET service_status='in_service' WHERE location_id=1")
        self.job(site=4,deliver=(5,),legacy=False)
        self.assertIn('Switch to rollout by size',self.client.get('/binflow/pickups/4').text)
        self.assertIn('Rollout now uses the scheduled sizes',self.post('/binflow/pickups/4/rollout-by-size').text)
        self.assertFalse(self.rows('SELECT * FROM bf_job_bins WHERE job_id=4'))
        self.assertEqual(self.rows('SELECT size_id,item_id FROM bf_rollout_slots WHERE job_id=4'),[dict(size_id=1,item_id=None)])
        self.post('/binflow/pickups/4/rollout-by-size')
        self.assertEqual(len(self.rows('SELECT * FROM bf_rollout_slots WHERE job_id=4')),1)
        self.assertTrue(self.rows("SELECT * FROM bf_events WHERE job_id=4 AND bin_id=5 AND event LIKE 'Preselected empty%'"))
