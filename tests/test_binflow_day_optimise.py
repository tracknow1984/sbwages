"""Optimise is a same-day permutation, including after dispatch."""
import unittest
from unittest.mock import patch

import binflow_day_optimise as routing
import test_binflow_calendar_edit as calendar_tests
from binflow_acceptance import manifest


class DayOptimiseTests(unittest.TestCase):
    for name in ('tearDown','rows','post','login','job','connection','user','as_user','plan',
                 'save','visit_plan','prepare_job','active_route','data'):
        locals()[name] = getattr(calendar_tests.CalendarEditTests,name)

    def setUp(self):
        calendar_tests.CalendarEditTests.setUp(self)
        with self.connection() as conn:
            conn.execute("UPDATE bf_locations SET address='4 Beta Road' WHERE id=4")

    @staticmethod
    def road_distances(key, origin, destinations):
        return {i: 100 if 'Beta Road' in str(p) else 900 for i, p in enumerate(destinations)}

    def optimise(self, day, **extra):
        payload = dict(state='QLD', date=day, token=self.data().json['weeks'][0]['token'], **extra)
        return self.post('/binflow/schedule/optimise',payload,follow=False)

    def test_published_truck_keeps_current_stop_and_saves_once(self):
        day, _ = self.active_route(published=True)
        before = self.rows('SELECT * FROM bf_job_bins')
        token = self.data().json['weeks'][0]['token']
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.call') as google:
            google.side_effect = lambda key, method, payload, fields: [
                dict(destinationIndex=i, condition='ROUTE_EXISTS', distanceMeters=500, duration='30s')
                for i in range(len(payload['destinations']))]
            result = self.optimise(day)
            self.assertEqual(result.status_code,200,result.json)
            self.assertTrue(result.json['changed'])
            self.assertIn('Google road',result.json['message'])
            self.assertEqual(google.call_args.args[1], 'distanceMatrix/v2:computeRouteMatrix')
            payload = google.call_args.args[2]
            self.assertIn('Client Road', str(payload['origins']))
            self.assertIn('Beta Road', str(payload['destinations']))
            with self.connection() as conn:
                jobs,_,version = manifest(conn,1,day)
                self.assertEqual([j['id'] for j in jobs],[1,3,2])
                self.assertEqual(conn.execute('SELECT accepted_manifest FROM bf_runs WHERE truck_id=1 AND run_date=?',(day,)).fetchone()[0], version)
            self.assertEqual(self.rows('SELECT * FROM bf_job_bins'),before)
            self.assertEqual(self.post('/binflow/schedule/optimise',dict(state='QLD', date=day, token=token),follow=False).status_code,409)
            self.assertFalse(self.optimise(day).json['changed'])
        self.assertEqual(self.rows('SELECT revision,status FROM bf_schedule_weeks'),[dict(revision=2,status='published')])

    def test_no_google_uses_saved_fences_and_keeps_optional_first_stop(self):
        day, _ = self.active_route(published=True)
        with self.connection() as conn:
            conn.execute("UPDATE bf_runs SET departed_at=NULL")
            conn.execute("UPDATE bf_schedule_weeks SET plan_json=replace(plan_json,'08:00','')")
            conn.execute("UPDATE bf_jobs SET scheduled_time=''")
            # Stops 1 and 3 share a site. The depot lies beyond stop 2.
            for lid,lon in ((1,153.01),(3,153.1),(4,153.02)):
                conn.execute("INSERT INTO bf_geofences VALUES(?, -27.3, ?,50,'now','admin')",(lid,lon))
        with patch('binflow_road_routes.api_key',return_value=''):
            result=self.optimise(day,keep_first='1')
            self.assertEqual(result.status_code,200,result.json)
            self.assertTrue(result.json['changed'])
            self.assertIn('geographic estimate',result.json['message'])
            self.assertEqual(self.rows('SELECT id FROM bf_jobs ORDER BY run_order,id'),[{'id':1},{'id':3},{'id':2}])
            self.assertFalse(self.optimise(day,keep_first='1').json['changed'])

    def test_individual_bookings_before_week_approval_keep_truck_and_publication(self):
        day, _ = self.active_route(published=False)
        self.assertFalse(self.rows('SELECT id FROM bf_schedule_weeks'))
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET approval_status='pending' WHERE id=2")
        fields='id,approval_status,schedule_live,scheduled_date,truck_id,driver_id'
        before=self.rows('SELECT '+fields+' FROM bf_jobs ORDER BY id')
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.road_metres',side_effect=self.road_distances):
            result=self.optimise(day)
        self.assertEqual(result.status_code,200,result.json)
        self.assertTrue(result.json['changed'],result.json)
        self.assertEqual(self.rows('SELECT '+fields+' FROM bf_jobs ORDER BY id'),before)
        self.assertEqual(self.rows('SELECT id FROM bf_jobs ORDER BY run_order,id'),[{'id':1},{'id':3},{'id':2}])
        self.assertEqual(self.rows('SELECT revision,status FROM bf_schedule_weeks'),[{'revision':1,'status':'draft'}])

    def test_scan_during_calculation_cannot_overwrite_live_progress(self):
        day, _ = self.active_route(published=True)
        def scan(*args):
            with self.connection() as conn:
                conn.execute("UPDATE bf_jobs SET status='collected' WHERE id=1")
            return self.road_distances(*args)
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.road_metres',side_effect=scan):
            result = self.optimise(day)
        self.assertEqual(result.status_code,409,result.json)
        self.assertEqual(self.rows('SELECT revision FROM bf_schedule_weeks'),[{'revision':1}])

    def test_appointments_vehicles_cancelled_and_returned_runs_are_separate(self):
        day, _ = self.active_route(published=True)
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE id=2")
            self.assertFalse(routing.segments(conn,'QLD',self.plan()['plan']['days'][1],False)[0])
            conn.execute("UPDATE bf_jobs SET status='scheduled' WHERE id=2")
            conn.execute("UPDATE bf_jobs SET scheduled_time='13:00' WHERE id=2")
            self.assertFalse(routing.segments(conn,'QLD',self.plan()['plan']['days'][1],False)[0])
            conn.execute("UPDATE bf_jobs SET scheduled_time='' WHERE id=2")
            conn.execute("UPDATE bf_runs SET returned_at=?",(day,))
            routes,blocked=routing.segments(conn,'QLD',self.plan()['plan']['days'][1],False)
            self.assertFalse(routes)
            self.assertEqual(blocked,{1})
            conn.execute("UPDATE bf_runs SET departed_at=NULL,returned_at=NULL")
            conn.execute("INSERT INTO bf_trucks(name,state,created_at) VALUES('Second truck','QLD','now')")
            conn.execute("UPDATE bf_jobs SET truck_id=2 WHERE id=2")
            saved=self.plan()['plan']['days'][1]
            saved['items'][0]['time']=''
            conn.execute("UPDATE bf_jobs SET scheduled_time=''")
            routes,_=routing.segments(conn,'QLD',saved,False)
            self.assertEqual([[i for i,_ in r.stops] for r in routes],[[0,2]])

    def test_draft_visits_and_permissions(self):
        p=self.visit_plan()
        p['days'][0]['items'].append(dict(id='beta',kind='visit',profile_id=2,time='',notes=''))
        p['days'][0]['items'][0]['time']=''
        self.save(p)
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.road_metres',side_effect=self.road_distances):
            result=self.optimise('2026-10-26')
        self.assertTrue(result.json['changed'],result.json)
        self.assertEqual(self.rows('SELECT status FROM bf_schedule_weeks'),[{'status':'draft'}])
        self.assertEqual([i['profile_id'] for i in self.plan()['plan']['days'][0]['items']],[2,1])
        self.assertFalse(self.rows('SELECT id FROM bf_jobs'))
        self.as_user(self.user())
        result=self.post('/binflow/schedule/optimise',dict(date='2026-10-26',state='QLD'),follow=False)
        self.assertEqual(result.status_code,403)

    def test_each_leg_compares_every_remaining_stop_from_previous_site_in_metres(self):
        places = {name:routing.Place(name) for name in ('Depot','East','West','Further east')}
        # West is second closest to the depot. From East it is farther than Further east.
        legs = {'Depot':{'East':1001,'West':1004,'Further east':1900},
                'East':{'West':901,'Further east':897}, 'Further east':{'West':1901}}
        def response(key, method, payload, fields):
            self.assertEqual(method, 'distanceMatrix/v2:computeRouteMatrix')
            origin = payload['origins'][0]['waypoint']['address']
            ends = [p['waypoint']['address'] for p in payload['destinations']]
            self.assertCountEqual(ends, legs[origin])
            return [dict(destinationIndex=i, condition='ROUTE_EXISTS', distanceMeters=legs[origin][end])
                    for i,end in reversed(list(enumerate(ends)))]
        titles = ['West','Further east','East']
        items = [dict(id=t, title=t) for t in titles]
        segment = routing.Segment(('truck',1), places['Depot'], tuple((i,places[t]) for i,t in enumerate(titles)))
        with patch('binflow_road_routes.call', side_effect=response) as google:
            ordered, _ = routing.propose(items,[segment],'test',set())
        self.assertEqual([item['id'] for item in ordered], ['East','Further east','West'])
        self.assertEqual(google.call_count, 3)

    def test_large_run_compares_across_batches_and_keeps_all_jobs(self):
        items = [dict(id=str(i)) for i in range(61)]
        stops = tuple((i,routing.Place(str(i))) for i in range(61))
        segment = routing.Segment(('truck',1),routing.Place('61'),stops)
        def response(key, method, payload, fields):
            self.assertLessEqual(len(payload['destinations']), 49)
            origin = int(payload['origins'][0]['waypoint']['address'])
            return [dict(destinationIndex=i, condition='ROUTE_EXISTS',
                         distanceMeters=abs(origin-int(p['waypoint']['address'])))
                    for i,p in enumerate(payload['destinations'])]
        with patch('binflow_road_routes.call',side_effect=response):
            ordered,_ = routing.propose(items,[segment],'test',set())
        self.assertEqual(ordered,items[::-1])

    def test_missing_distance_preserves_entire_day_and_driver_manifest(self):
        day, _ = self.active_route(published=True)
        original = self.rows('SELECT id,run_order FROM bf_jobs ORDER BY id')
        before = self.plan()['plan']
        with patch('binflow_road_routes.api_key',return_value='test'), patch('binflow_road_routes.call',return_value=[]):
            result = self.optimise(day)
        self.assertEqual(result.status_code,400)
        self.assertIn('Beta',result.json['error'])
        self.assertEqual(original,self.rows('SELECT id,run_order FROM bf_jobs ORDER BY id'))
        self.assertEqual(before,self.plan()['plan'])
        self.assertEqual(self.rows('SELECT revision FROM bf_schedule_weeks'),[{'revision':1}])

    def test_depot_and_site_coordinates_choose_nearest_from_new_origin_with_stable_ties(self):
        start = routing.Place(point=(0,0))
        points = [(0,-0.02),(0,0.025),(0,0.01),(0,0.01)]
        stops = list(enumerate(routing.Place(point=p) for p in points))
        self.assertEqual(routing.nearest_stops(start,stops,'',list('ABCD')),[2,3,1,0])

    def test_later_booking_is_considered_in_saved_week_without_manual_planning(self):
        day, _ = self.active_route(published=True)
        with self.connection() as conn:
            conn.execute("UPDATE bf_schedule_weeks SET plan_json=json_remove(plan_json,'$.days[1].items[2]')")
            conn.execute("UPDATE bf_jobs SET schedule_week_id=NULL WHERE id=3")
        self.assertEqual([i['job_id'] for i in self.plan()['plan']['days'][1]['items']],[1,2,3])
        with patch('binflow_road_routes.api_key',return_value='test'), patch('binflow_road_routes.road_metres',side_effect=self.road_distances):
            result=self.optimise(day)
        self.assertTrue(result.json['changed'],result.json)
        self.assertEqual([j['id'] for j in self.rows('SELECT id FROM bf_jobs ORDER BY run_order,id')],[1,3,2])

    def test_driver_manifest_is_synced_when_calendar_is_already_in_nearest_order(self):
        import json
        day, _ = self.active_route(published=True)
        with self.connection() as conn:
            plan = self.plan()['plan']
            items = plan['days'][1]['items']
            items[1], items[2] = items[2], items[1]
            conn.execute('UPDATE bf_schedule_weeks SET plan_json=?', (json.dumps(plan),))
        with patch('binflow_road_routes.api_key',return_value='test'), patch('binflow_road_routes.road_metres',side_effect=self.road_distances):
            result = self.optimise(day)
            self.assertTrue(result.json['changed'], result.json)
            self.assertIn('Driver run order updated', result.json['message'])
            self.assertFalse(self.optimise(day).json['changed'])
        self.assertEqual([j['id'] for j in self.rows('SELECT id FROM bf_jobs ORDER BY run_order,id')],[1,3,2])
