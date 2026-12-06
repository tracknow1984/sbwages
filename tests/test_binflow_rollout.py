import json
import re
import secrets
import unittest
from datetime import date
from html import unescape
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import test_binflow_route_calendar as calendar_tests
from binflow_rollout import register_view, state_starts
from binflow_route_calendar import rebuild, week_plan
from binflow_schedule import get_plan


class ManualRolloutTests(unittest.TestCase):
    setUp = calendar_tests.CurrentCalendarTests.setUp
    tearDown = calendar_tests.CurrentCalendarTests.tearDown
    login = calendar_tests.CurrentCalendarTests.login
    post = calendar_tests.CurrentCalendarTests.post
    rows = calendar_tests.CurrentCalendarTests.rows
    prepare = calendar_tests.CurrentCalendarTests.prepare
    replace = calendar_tests.CurrentCalendarTests.replace
    payload = calendar_tests.CurrentCalendarTests.payload
    encoded = calendar_tests.CurrentCalendarTests.encoded
    connection = calendar_tests.CurrentCalendarTests.connection
    save_target = calendar_tests.CurrentCalendarTests.save_target
    week = date(2026, 11, 2)
    route = '/binflow/collection-calendar/rollout?state=QLD&date=2026-11-02'

    def start(self):
        self.prepare()
        with self.connection() as conn:
            rebuild(conn,'2026-10-24T12:00:00')
        response = self.post(self.route, {'action':'start'})
        self.assertIn('Manual planning for QLD starts', response.text)
        self.assertIn('Needs empty bins', response.text)

    def test_qld_freight_override_is_reversible_and_only_converts_open_rollouts_once(self):
        from binflow_qld_rollout import activate_once
        from binflow_requirements import site_plan
        self.prepare()
        self.save_target(3, 2, 3, version=3)
        stamp = '2026-12-07T08:00:00+10:00'
        data = dict(purpose='empty_delivery', request_key=secrets.token_urlsafe(24), scheduled_date=stamp[:10],
                    site_id=3, warehouse_id=1, rollout_qty_1=1, rollout_qty_3=2)
        self.assertIn('awaiting approval', self.post('/binflow/pickups/new', data).text)
        original = self.rows('SELECT * FROM bf_site_requirements')
        bins = self.rows('SELECT * FROM bf_bins')
        with self.connection() as conn:
            self.assertEqual(activate_once(conn,stamp)['converted_jobs'], 1)
            self.assertEqual(activate_once(conn,stamp)['converted_jobs'], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM bf_rollout_slots WHERE size_id=1').fetchone()[0],9)
            self.assertFalse(conn.execute('SELECT 1 FROM bf_rollout_slots WHERE size_id=3').fetchone())
            _, plan = site_plan(conn,3,1,initial_delivery=True)
            row = next(r for r in plan if r['size_id']==1)
            self.assertEqual((row['target'],row['incoming'],row['recommended']), (14,9,5))
            _, normal = site_plan(conn,3,1)
            self.assertEqual(next(r['target'] for r in normal if r['size_id']==3),3)
            other = conn.execute("""SELECT t.* FROM bf_rollout_targets t JOIN bf_locations l ON l.id=t.location_id
                WHERE l.state!='QLD' AND t.replaced>0""").fetchall()
            self.assertEqual(other,[])
        page = self.client.get(self.route).text
        self.assertIn('Restore standard QLD sizes', page)
        self.assertIn('0 of 14 on site', page)
        self.assertIn('QLD temporary rollout', self.client.get('/binflow/allocations?state=QLD').text)
        self.assertNotIn('QLD temporary rollout', self.client.get('/binflow/allocations?state=NSW').text)
        self.assertEqual(self.post(self.route.replace('QLD','NSW'),dict(action='qld_sizes',mode='standard')).status_code,403)
        self.assertIn('Standard QLD sizes restored',self.post(self.route,dict(action='qld_sizes',mode='standard')).text)
        with self.connection() as conn:
            self.assertFalse(activate_once(conn,stamp)['enabled'])
            self.assertEqual(conn.execute('SELECT quantity FROM bf_rollout_targets WHERE location_id=3 AND size_id=3').fetchone()[0],3)
        self.assertEqual(original,self.rows('SELECT * FROM bf_site_requirements'))
        self.assertEqual(bins,self.rows('SELECT * FROM bf_bins'))
        self.assertEqual(len(self.rows('SELECT * FROM bf_rollout_slots')),9)

    def test_register_round_trip_and_duplicate_partial_booking(self):
        self.prepare()
        register = '/binflow/collection-calendar/rollout?state=QLD&date=2026-12-02&focus=bins'
        html = self.client.get(register).text
        link = unescape(re.search(r'href="([^"]+)">Plan empty-bin delivery</a>', html)[1])
        form = self.client.get(link)
        self.assertEqual(form.status_code, 200)
        context = dict(re.findall(r'name="(register_[^"]+)" value="([^"]*)"', form.text))
        self.assertEqual(context, dict(register_state='QLD', register_date='2026-12-02', register_focus='bins'))
        data = dict(**context, purpose='empty_delivery', request_key=secrets.token_urlsafe(24),
                    scheduled_date='2026-12-02', site_id=3, warehouse_id=1, rollout_qty_1=1)
        saved = self.post(link, data, follow=False)
        self.assertEqual(urlsplit(saved.location).path, urlsplit(register).path)
        self.assertEqual(parse_qs(urlsplit(saved.location).query), parse_qs(urlsplit(register).query))
        booked = self.client.get(saved.location).text
        self.assertIn('>Part booked</strong>', booked)
        self.assertIn('Book remaining ', booked)
        self.assertIn('More empties needed', booked)
        self.assertNotIn('Plan empty-bin delivery', booked)
        retry = self.post(link, data, follow=False)
        self.assertEqual(retry.location, saved.location)
        duplicate = self.post(link, dict(data, request_key=secrets.token_urlsafe(24)))
        self.assertIn('already booked on BF-', duplicate.text)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs')), 1)
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='cancelled'")
        reopened = self.client.get(register).text
        self.assertIn('Unbooked', reopened)
        self.assertIn('Plan empty-bin delivery', reopened)
        legacy = '/binflow/pickups/new?purpose=empty_delivery&site=3&date=2026-12-02'
        bare_data = {k:v for k,v in data.items() if not k.startswith('register_')}
        saved = self.post(legacy, dict(bare_data,request_key=secrets.token_urlsafe(24)),follow=False)
        self.assertEqual(urlsplit(saved.location).path, urlsplit(register).path)
        self.assertIn('state=QLD', saved.location)

    def test_partial_follow_up_reserves_only_the_balance_and_rejects_a_stale_form(self):
        self.prepare()
        self.save_target(3, 2, 3, version=3)
        url = '/binflow/pickups/new?purpose=empty_delivery&site=3&warehouse=1&date=2026-12-07'
        def token():
            return re.search(r'name="rollout_balance" value="([^"]+)"', self.client.get(url).text)[1]
        def book(day, snapshot, small, large):
            return self.post(url, dict(purpose='empty_delivery', site_id=3, warehouse_id=1,
                scheduled_date=day, rollout_balance=snapshot, rollout_qty_1=small, rollout_qty_3=large,
                request_key=secrets.token_urlsafe(24)))
        first = token()
        booked = book('2026-12-07', first, 1, 1)
        self.assertIn('Book remaining 3', booked.text)
        self.assertIn('balance changed', book('2026-12-08', first, 1, 0).text)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs')), 1)
        balance = token()
        self.assertIn('exceed the remaining', book('2026-12-08', balance, 2, 2).text)
        final = book('2026-12-08', balance, 1, 2)
        self.assertIn('>Booked</strong>', final.text)
        self.assertNotIn('Book remaining ', final.text)
        self.assertEqual(len(self.rows('SELECT * FROM bf_rollout_slots')), 5)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs')), 2)

    def test_register_orders_sites_from_assigned_depot_with_unknowns_last(self):
        self.prepare()
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_locations(kind,name,state,address,created_at) VALUES('warehouse','Second depot','QLD','22 Dock Road','now')")
            depot = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.execute("""INSERT INTO bf_collection_profiles(location_id,version,cadence,updated_at,updated_by,warehouse_id)
                VALUES(3,1,'weekly','now','Dispatch',?) ON CONFLICT(location_id) DO UPDATE SET warehouse_id=excluded.warehouse_id""", (depot,))
            conn.execute("INSERT INTO bf_locations(kind,name,state,address,created_at) VALUES('warehouse','WA depot','WA','24 Depot Road','now')")
        def routes(conn, warehouse, sites):
            distances = {'Second depot': 22, 'WA depot': 5}
            return {s['id']: dict(distance_km=distances[warehouse['name']], drive_minutes=10) for s in sites}, '', True
        with patch('binflow_road_routes.distances', side_effect=routes):
            html = self.client.get('/binflow/collection-calendar/rollout?date=2026-12-02').text
        table = html.split('<th>Client site</th>')[1]
        self.assertLess(table.index('5 km by road'), table.index('22 km by road'))
        self.assertLess(table.index('22 km by road'), table.index('Distance unavailable'))
        self.assertIn('Second depot',table)
        self.assertIn('warehouse='+str(depot)+'&amp;', table)
        with self.connection() as conn:
            for lid, lat in ((depot, -27), (3, -27.1)):
                conn.execute("INSERT INTO bf_geofences VALUES(?,?,153,100,'now','Dispatch')", (lid, lat))
        with patch('binflow_road_routes.distances', return_value=({}, 'Road distance unavailable', True)):
            html = self.client.get('/binflow/collection-calendar/rollout?state=QLD&date=2026-12-02').text
        self.assertIn('15.6 km estimated', html)

    def test_preloads_stop_from_selected_week_only_and_saved_weeks_survive(self):
        self.start()
        with self.connection() as conn:
            old = week_plan(conn, date(2026,10,26), 'QLD')[0]
            self.assertTrue(any(d['baling'] for d in old['days']))
            self.assertFalse(any(d['items'] for d in get_plan(conn,'QLD','2026-11-02')[1]['days']))
            self.assertTrue(any(d['items'] for d in get_plan(conn,'NSW','2026-11-02')[1]['days']))
            future = get_plan(conn,'QLD','2027-01-04')[1]['days']
            self.assertEqual([(day['date'], item['kind']) for day in future for item in day['items']],
                             [('2027-01-06', 'baling')])
            self.assertEqual(len(register_view(conn,self.week,'',state_starts(conn))),3)
        response = self.client.get('/binflow/schedule/options?state=QLD&date=2026-11-02').json
        plan = response['plan']
        plan['days'][0]['items'].append(dict(kind='baling',id='manual-depot',time='',notes=''))
        saved = self.post('/binflow/schedule/save',dict(state='QLD',week='2026-11-02',action='save',revision=0,plan_token=response['plan_token'],plan=json.dumps(plan)))
        self.assertEqual(saved.status_code,200)
        self.post(self.route,{'action':'start'})
        self.assertIn('Review 1 existing saved weeks', self.client.get(self.route).text)
        delivery = dict(purpose='empty_delivery',request_key=secrets.token_urlsafe(24),site_id=3,warehouse_id=1,
                        scheduled_date='2026-11-03',deliver=['1'])
        self.post('/binflow/pickups/new',delivery)
        options = self.client.get('/binflow/schedule/options?state=QLD&date=2026-11-02').json
        self.assertEqual(options['plan']['days'][0]['items'][0]['id'],'manual-depot')
        self.assertIn('Empty-bin delivery',options['plan']['days'][1]['items'][0]['title'])

    def test_partial_delivery_and_cadence_coverage_follow_actual_bins_and_jobs(self):
        self.start()
        self.save_target(3,2,0,version=3)
        with self.connection() as conn:
            conn.execute("UPDATE bf_client_site_profiles SET schedule='Fortnightly Tuesday' WHERE location_id=3")
        delivery = dict(purpose='empty_delivery',site_id='3',warehouse_id='1',scheduled_date='2026-11-02',deliver=['1'])
        def create(**changes):
            return self.post('/binflow/pickups/new',{**delivery,'request_key':secrets.token_urlsafe(24),**changes})
        self.assertNotIn('2. Collect from client', self.client.get('/binflow/pickups/new?purpose=empty_delivery&site=3').text)
        self.assertIn('Select at least one bin to collect',create(purpose='scheduled_pickup').text)
        self.assertIn('deliveries only', create(collect=['2']).text)
        self.assertIn('awaiting approval',create().text)
        self.assertIn('More empties needed',self.client.get(self.route).text)
        self.assertIn('exceed the remaining site target',create(deliver=['2','3']).text)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs')),1)
        self.assertIn('awaiting approval',create(deliver=['2']).text)
        self.assertIn('Awaiting empty-bin delivery',self.client.get(self.route).text)
        with self.connection() as conn:
            pid = conn.execute('SELECT id FROM bf_client_site_profiles WHERE location_id=3').fetchone()[0]
        anchor = dict(action='anchor',profile_id=pid,first_pickup='2026-11-10',schedule='Fortnightly Tuesday',previous='')
        self.assertIn('Confirm the state rollout',self.post(self.route,anchor).text)
        # Reproduce custody following the existing driver handover; do not hand-edit the rollout record.
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET approval_status='approved',status='complete'")
            conn.execute("UPDATE bf_job_bins SET active=0,delivered_at='2026-11-02T14:00'")
            conn.execute("UPDATE bf_bins SET status='at_client',location_id=3 WHERE id IN (1,2)")
        self.assertIn('matching the agreed service day',self.post(self.route,{**anchor,'first_pickup':'2026-11-09'}).text)
        self.assertIn('Pickup needs booking',self.post(self.route,anchor).text)
        with self.connection() as conn:
            def coverage(week):
                return next(r for r in register_view(conn,date.fromisoformat(week),'QLD',state_starts(conn)) if r['profile']['id']==pid)
            self.assertEqual([d['date'] for d in coverage('2026-11-09')['due']],['2026-11-10'])
            self.assertEqual(coverage('2026-11-16')['due'],[])
            self.assertEqual([d['date'] for d in coverage('2026-11-23')['due']],['2026-11-24'])
        create(purpose='',collect=['1'],deliver=[],scheduled_date='2026-11-10')
        with self.connection() as conn:
            self.assertEqual(coverage('2026-11-09')['service'],'Allocated this week')
            conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE scheduled_date='2026-11-10'")
            self.assertEqual(coverage('2026-11-09')['service'],'Pickup needs booking')
            conn.execute("UPDATE bf_client_site_profiles SET schedule='On request' WHERE id=?",(pid,))
            self.assertEqual(coverage('2026-11-09')['service'],'On request')
