import io
import json
import os
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import patch

from PIL import Image
import test_binflow_rollout_scans as rollout
from binflow_gps import store_units
from binflow_arrivals import send_due
from binflow_helpers import RUN_DATE


class DispatchUpdatesTests(unittest.TestCase):
    for name in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                 'choose','stage','start','accept_overview','simple_prestart','action','scan','prepare_run','book'):
        locals()[name] = getattr(rollout.RolloutScanTests,name)

    def test_live_driver_step_counts_session_and_delivery_photo_after_last_scan(self):
        self.prepare_run()
        office = self.app.test_client()
        with office.session_transaction() as s:
            s['uid']=1; s['version']=0
        board='/binflow/dispatch/driver-status?state=QLD'
        def check(*strings):
            page=office.get(board)
            self.assertEqual(page.status_code,200)
            for string in strings: self.assertIn(string,page.text)
        self.assertEqual(self.client.get(board).status_code,403)
        check('Phone Driver','Live · signed in','Loading truck at depot')
        for code in ('BF000005','BF000006','BF000007'): self.scan('load',code)
        self.action('depart')
        check('En route to client')
        self.action('client-arrival',job_id=3)
        check('Unloading bins at client')
        self.scan('deliver','BF000006'); self.scan('deliver','BF000007')
        day='/binflow/driver/1/day?date='+RUN_DATE
        photos='/binflow/pickups/3/delivery-photos'
        self.assertIn('Last drop-off photos',self.client.get(day).text)
        check('1 / 2')
        def upload(colour):
            f=io.BytesIO();Image.new('RGB',(40,30),colour).save(f,'JPEG');f.seek(0)
            return self.post(photos,dict(camera=(f,'bin.jpg')))
        self.assertIn('saved to the POD',upload('red').text)
        self.assertIn('already on the POD',upload('red').text)
        self.assertIn('saved to the POD',upload('blue').text)
        self.assertIn('Drop-off photos',office.get('/binflow/pickups/3/pod').text)
        jpeg=office.get(photos+'/1.jpg')
        self.assertEqual(jpeg.mimetype,'image/jpeg')
        self.assertEqual(office.get('/binflow/pickups/4/delivery-photos/1.jpg').status_code,404)
        pdf=office.get('/binflow/pickups/3/pod.pdf')
        self.assertEqual(pdf.status_code,200)
        self.assertGreaterEqual(pdf.data.count(b'/Subtype /Image'),3)
        self.action('cancel-stop',job_id=4,decision='cancel',reason='Client closed')
        check('1 / 2','<td>1</td>')
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_driver_sessions SET last_seen=last_seen-100 WHERE user_id=?',(self.uid,))
        check('Signed in · no recent contact')
        token=self.rows('SELECT pod_token FROM bf_jobs WHERE id=3')[0]['pod_token']
        photo_url=f'/binflow/pod/{token}/drop-off/1.jpg'
        guest=self.app.test_client()
        self.assertEqual(guest.get(photo_url).status_code,403)
        from pod_helpers import SIGNING_PLACE, SIGNATURE
        with office.session_transaction() as s: csrf=s['csrf']
        version=self.rows('SELECT pod_version FROM bf_jobs WHERE id=3')[0]['pod_version']
        office.post('/binflow/pickups/3/pod/sign',data=dict(version=version,confirm='yes',csrf=csrf,
                                                          signature=SIGNATURE,**SIGNING_PLACE))
        self.assertTrue(self.rows('SELECT pod_signed_at FROM bf_jobs WHERE id=3')[0]['pod_signed_at'])
        self.assertIn('not open for photos',upload('green').text)
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO bf_client_accounts(id,username,name,password_hash,created_at,updated_at,updated_by) VALUES(1,'siteclient','Site','unused','now','now','Office')")
            c.execute('INSERT INTO bf_client_account_scope VALUES(1,1)')
        with guest.session_transaction() as s:s['bf_client_uid']=1;s['bf_client_version']=1
        self.assertIn(photo_url,guest.get('/binflow/pod/'+token).text)
        self.assertEqual(guest.get(photo_url).mimetype,'image/jpeg')
        with sqlite3.connect(self.path) as c:c.execute('DELETE FROM bf_client_account_scope WHERE account_id=1')
        self.assertEqual(guest.get(photo_url).status_code,404)
        self.post('/logout');check('Signed out / expired')
        self.assertNotIn('Phone Driver',office.get('/binflow/dispatch/driver-status?state=NSW').text)

    def test_vic_rollout_truck_saved_and_checked_on_approval(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_locations SET state='VIC' WHERE id IN (1,3)")
            conn.execute("UPDATE bf_trucks SET state='VIC',name='VIC Rigid' WHERE id=1")
        page=self.client.get('/binflow/pickups/new?purpose=empty_delivery&site=3&warehouse=1&date='+RUN_DATE)
        self.assertIn('Choose truck<select name="truck_id">',page.text)
        self.assertIn('VIC Rigid',page.text)
        self.assertNotIn('NSW day truck',page.text)
        wrong=self.book(3,rollout_qty_1=1,truck_id='2')
        self.assertIn('active truck operating',wrong.text)
        booked=self.book(3,rollout_qty_1=1,truck_id='1')
        self.assertIn('awaiting approval',booked.text)
        job=self.rows('SELECT id,truck_id,vehicle,approval_status FROM bf_jobs ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual((job['truck_id'],job['vehicle'],job['approval_status']),(1,'VIC Rigid','pending'))
        self.post(f"/binflow/pickups/{job['id']}/review",dict(decision='approve'))
        self.assertEqual(self.rows('SELECT truck_id,approval_status FROM bf_jobs WHERE id=?',(job['id'],))[0],
                         dict(truck_id=1,approval_status='approved'))

    def test_address_fence_without_coordinates_and_one_email_per_arrival(self):
        url='/binflow/locations/3/geofence'
        self.assertIn('value="50"',self.client.get(url).text)
        with patch('binflow_arrivals.maps_point',return_value=(-27.47,153.02)) as lookup:
            result=self.post(url,dict(radius_m=50,email_mode='profile'))
            self.assertIn('Site geofence updated',result.text)
            self.post(url,dict(radius_m=50,email_mode='profile'))
            self.assertEqual(lookup.call_count,1)
        epoch=int(datetime.fromisoformat(RUN_DATE+'T08:00:00+10:00').timestamp())
        with sqlite3.connect(self.path) as conn, patch('binflow_gps.time.time',return_value=epoch):
            conn.row_factory=sqlite3.Row
            conn.execute("INSERT INTO bf_gps_units(unit_id,name) VALUES(40,'Test truck')")
            conn.execute('INSERT INTO bf_truck_gps VALUES(1,40)')
            def observe(lat,offset):
                store_units(conn,[dict(unit_id=40,name='Test truck',latitude=lat,longitude=153.02,
                    position_time=epoch+offset,speed=0)],RUN_DATE)
            observe(-27.48,0); observe(-27.47,2); observe(-27.47,4); observe(-27.47,4)
            conn.commit()
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM bf_arrival_mail').fetchone()[0],1)
            config=dict(SMTP_HOST='test',SMTP_FROM='test@example.com')
            with patch('binflow_arrivals.send_smtp') as smtp:
                send_due(conn,config);send_due(conn,config)
                self.assertEqual(smtp.call_count,1)
                self.assertEqual(smtp.call_args.args[1]['To'],'ops@example.com')
        self.assertIn('Email sent',self.client.get('/binflow/dispatch/driver-status').text)
        with patch('binflow_arrivals.maps_point',side_effect=ValueError('Google lookup unavailable')):
            self.post('/binflow/locations/4/geofence',dict(radius_m=50))
        self.assertFalse(self.rows('SELECT * FROM bf_geofences WHERE location_id=4'))

    def test_google_lookup_uses_profile_suburb_and_rejects_approximate_match(self):
        url='/binflow/locations/3/geofence'
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_client_site_profiles SET suburb='Ipswich',postcode='4305' WHERE location_id=3")
        result=dict(status='OK', results=[dict(geometry=dict(location_type='ROOFTOP',
            location=dict(lat=-27.61,lng=152.75)),address_components=[
                dict(short_name='AU',types=['country']),dict(short_name='QLD',types=['administrative_area_level_1'])])])
        key='fake-google-geocoding-key-only-for-test'
        with patch.dict(os.environ,BINFLOW_GOOGLE_GEOCODING_API_KEY=key), patch('binflow_arrivals.build_opener') as opener:
            for precision in ('APPROXIMATE','ROOFTOP'):
                result['results'][0]['geometry']['location_type']=precision
                opener.return_value.open.return_value.__enter__.return_value.read.return_value=json.dumps(result).encode()
                page=self.post(url,dict(radius_m='50',email_mode='custom',email='dispatch@example.com'))
                self.assertNotIn(key,page.text)
                if precision=='APPROXIMATE':
                    self.assertIn('could not pinpoint',page.text)
                    self.assertFalse(self.rows('SELECT * FROM bf_geofences WHERE location_id=3'))
                else:
                    self.assertIn('Site geofence updated',page.text)
                    self.assertIn('Ipswich',opener.return_value.open.call_args.args[0])
        self.assertEqual(self.rows('SELECT latitude,longitude,radius_m FROM bf_geofences WHERE location_id=3'),
                         [dict(latitude=-27.61,longitude=152.75,radius_m=50)])
