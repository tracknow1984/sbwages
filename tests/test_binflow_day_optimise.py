"""Optimise is a same-day permutation, including after dispatch."""
import unittest
from unittest.mock import patch

import binflow_day_optimise as routing
import test_binflow_calendar_edit as calendar_tests
from binflow_acceptance import manifest


class DayOptimiseTests(unittest.TestCase):
    for name in ('setUp','tearDown','rows','post','login','job','connection','user','as_user','plan',
                 'save','visit_plan','prepare_job','active_route','data'):
        locals()[name] = getattr(calendar_tests.CalendarEditTests,name)

    def optimise(self, day, **extra):
        payload = dict(state='QLD', date=day, token=self.data().json['weeks'][0]['token'], **extra)
        return self.post('/binflow/schedule/optimise',payload,follow=False)

    def test_published_truck_keeps_current_stop_and_saves_once(self):
        day, _ = self.active_route(published=True)
        before = self.rows('SELECT * FROM bf_job_bins')
        token = self.data().json['weeks'][0]['token']
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.call') as google:
            google.return_value = dict(routes=[dict(optimizedIntermediateWaypointIndex=[1,0])])
            result = self.optimise(day)
            self.assertEqual(result.status_code,200,result.json)
            self.assertTrue(result.json['changed'])
            self.assertIn('Google road',result.json['message'])
            payload = google.call_args.args[2]
            self.assertTrue(payload['optimizeWaypointOrder'])
            self.assertEqual(len(payload['intermediates']),2)
            self.assertIn('Depot Road',payload['destination']['address'])
            self.assertNotEqual(payload['origin'],payload['destination'])
            with self.connection() as conn:
                jobs,_,version = manifest(conn,1,day)
                self.assertEqual([j['id'] for j in jobs],[1,3,2])
                self.assertEqual(conn.execute('SELECT accepted_manifest FROM bf_runs WHERE truck_id=1 AND run_date=?',(day,)).fetchone()[0], version)
            self.assertEqual(self.rows('SELECT * FROM bf_job_bins'),before)
            self.assertEqual(self.post('/binflow/schedule/optimise',dict(state='QLD', date=day, token=token),follow=False).status_code,409)
            google.return_value = dict(routes=[dict(optimizedIntermediateWaypointIndex=[0,1])])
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
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.optimised_indices',return_value=[1,0]):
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
            return [1,0]
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.optimised_indices',side_effect=scan):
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
        with patch('binflow_road_routes.api_key',return_value='unused'), patch('binflow_road_routes.optimised_indices',return_value=[1,0]):
            result=self.optimise('2026-10-26')
        self.assertTrue(result.json['changed'],result.json)
        self.assertEqual(self.rows('SELECT status FROM bf_schedule_weeks'),[{'status':'draft'}])
        self.assertEqual([i['profile_id'] for i in self.plan()['plan']['days'][0]['items']],[2,1])
        self.assertFalse(self.rows('SELECT id FROM bf_jobs'))
        self.as_user(self.user())
        result=self.post('/binflow/schedule/optimise',dict(date='2026-10-26',state='QLD'),follow=False)
        self.assertEqual(result.status_code,403)

    def test_large_batches_and_missing_coordinates_preserve_every_booking(self):
        items=[dict(id=str(i)) for i in range(61)]
        anchor=routing.Place('Depot',(-27,153))
        stops=tuple((i,routing.Place(str(i),(-27,153+(i*23%61)/100))) for i in range(61))
        segment=routing.Segment(('truck',1),anchor,stops,anchor)
        def route(key,start,waypoints,end):
            self.assertLessEqual(len(waypoints),25)
            return list(reversed(range(len(waypoints))))
        with patch('binflow_road_routes.optimised_indices',side_effect=route) as google:
            ordered,_=routing.propose(items,[segment],'unused',set())
            self.assertGreater(google.call_count,1)
        self.assertCountEqual(items,ordered)
        missing=routing.Place('Unknown')
        segment=routing.Segment(('truck',1),anchor,((0,stops[4][1]),(1,missing),(2,stops[2][1]),(3,stops[4][1])),anchor)
        with patch('binflow_road_routes.optimised_indices',side_effect=ValueError('unavailable')):
            ordered,note=routing.propose(items[:4],[segment],'unused',set())
        self.assertEqual(ordered[1],items[1])
        self.assertCountEqual(ordered,items[:4])
        self.assertIn('geographic estimate',note)
        self.assertIn('1 stop in place',note)
