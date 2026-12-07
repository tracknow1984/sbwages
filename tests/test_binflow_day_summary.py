"""Forecast real job quantities, regardless of weekly publication or scan progress."""
import unittest
from unittest.mock import patch

import test_binflow_calendar_edit as calendar
import binflow_road_routes as roads
from binflow_day_summary import day_summary, travel
from binflow_day_optimise import Place


class DaySummaryTests(unittest.TestCase):
    for name in ('setUp','tearDown','connection','post','login','rows','user','as_user','prepare_job',
                 'visit_plan','job','plan','save'):
        locals()[name] = getattr(calendar.CalendarEditTests, name)

    def summary(self, day='2026-10-27', state='QLD'):
        return self.post('/binflow/schedule/day-summary',dict(state=state,date=day),follow=False)

    def test_slots_and_scans_count_once_with_actual_depot_and_unchanged_calendar(self):
        p = self.prepare_job()
        self.assertEqual(self.save(p, action='approve', driver=self.user()).status_code, 200)
        with self.connection() as conn:
            conn.execute('INSERT INTO bf_rollout_slots(job_id,size_id,item_id) VALUES(1,1,1)')
            conn.execute('INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(1,1)')
        before = self.rows('SELECT * FROM bf_schedule_weeks')
        route = {'routes':[dict(distanceMeters=48500, duration='3600s')]}
        with patch.object(roads,'api_key',return_value='test'), patch.object(roads,'call',return_value=route) as call:
            response = self.summary()
        self.assertEqual(response.status_code, 200)
        html = response.json['html']
        self.assertIn('2 out · 0 in', html)
        self.assertIn('48.5 km',html)
        self.assertIn('2h 59m',html)  # 60 travel + 16 service + 28 handling + 75 allowances
        self.assertIn('6h 01m left',html)
        payload=call.call_args.args[2]
        self.assertEqual(payload['origin'],payload['destination'])
        self.assertIn('1 Depot Road',str(payload['origin']))
        self.assertEqual(len(payload['intermediates']),1)
        self.assertEqual(before, self.rows('SELECT * FROM bf_schedule_weeks'))

    def test_stop_details_match_progress_and_summary_without_double_counting_scans(self):
        p = self.prepare_job()
        self.job(deliver=[2],site=4,legacy=False)
        p['days'][1]['items'].append(dict(id='job-2',kind='job',job_id=2,time='10:00',notes=''))
        self.assertEqual(self.save(p,action='approve',driver=self.user()).status_code,200)
        with self.connection() as conn:
            conn.execute("UPDATE bf_job_bins SET active=0,delivered_at='now' WHERE job_id=1")
            conn.execute("INSERT INTO bf_rollout_slots(job_id,size_id,item_id) VALUES(1,1,1)")
            conn.executemany('INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(1,?)',[(1,),(3,),(3,)])
            conn.execute("UPDATE bf_job_bins SET direction='collect' WHERE job_id=2")
            conn.execute('INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(2,3)')
        saved = self.rows('SELECT * FROM bf_schedule_weeks')
        qs = '?state=QLD&first=2026-10-27&last=2026-10-27'
        data = self.client.get('/binflow/schedule/calendar-data'+qs).json['weeks'][0]
        stops = data['plan']['days'][1]['items']
        self.assertEqual(stops[0]['bin_lines'],[dict(kind='deliver',label='Drop off',total=4,detail='2 × 240 L · 2 × 1100 L')])
        self.assertEqual([line['detail'] for line in stops[1]['bin_lines']],['1 × 1100 L','1 × 240 L'])
        self.assertEqual([line['kind'] for line in stops[1]['bin_lines']],['deliver','collect'])
        progress = self.client.get('/binflow/schedule/calendar-progress'+qs).json['days']['QLD:2026-10-27']
        self.assertEqual([s['bin_lines'] for s in stops],[e['bin_lines'] for e in progress['entries']])
        html = self.summary().json['html']
        self.assertIn('Drop off · 4 bins · 2 × 240 L · 2 × 1100 L',html)
        self.assertIn('Collect · 1 bin · 1 × 240 L',html)
        self.assertEqual(self.rows('SELECT * FROM bf_schedule_weeks'),saved)
        self.assertEqual(data['token'],self.plan()['plan_token'])

    def test_estimates_use_current_profile_and_cancelled_job_has_no_booked_bins(self):
        p = self.prepare_job()
        p['days'][0]['items'] = [dict(id='p2',kind='visit',profile_id=2,time='',notes='')]
        self.assertEqual(self.save(p,action='approve',driver=self.user()).status_code,200)
        self.post('/binflow/locations/4/requirements',dict(version=0,quantity_1=3,quantity_2=1,quantity_3=0))
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE id=1")
        days = self.client.get('/binflow/schedule/calendar-data?state=QLD&first=2026-10-26&last=2026-11-01').json['weeks'][0]['plan']['days']
        self.assertEqual(days[0]['items'][0]['bin_lines'],[dict(kind='visit',label='Estimated',total=4,detail='3 × 240 L · 1 × 660 L')])
        self.assertNotIn('bin_lines',days[1]['items'][0])

    def test_repeated_client_counts_once_multiple_stops_pending_cancelled_and_other_state(self):
        p = self.prepare_job()
        for jid in (2,3):
            self.job(deliver=[jid],site=4 if jid==3 else 3,legacy=False)
            p['days'][1]['items'].append(dict(id='job-'+str(jid),kind='job',job_id=jid,time='',notes=''))
        self.assertEqual(self.save(p).status_code,200)
        with self.connection() as conn, patch.object(roads,'api_key',return_value=None):
            conn.execute("UPDATE bf_jobs SET approval_status='pending' WHERE id=2")
            conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE id=3")
            conn.execute("UPDATE bf_job_bins SET direction='collect' WHERE job_id=2")
            s=day_summary(conn,'QLD','2026-10-27')
            self.assertEqual((s['clients'],s['sites'],s['stops'],s['booked']),(1,1,2,2))
            self.assertEqual(sum(s['totals']['collect'].values()),1)
            self.assertIsNone(s['km'])
            self.assertTrue(s['issues'])
            self.assertEqual(day_summary(conn,'NSW','2026-10-27')['booked'],0)
        self.assertIn('Spare time cannot be estimated', self.summary().json['html'])

    def test_unallocated_visits_estimate_separate_from_booked_and_empty_day(self):
        self.save(self.visit_plan())
        self.post('/binflow/locations/3/requirements',dict(version=0,quantity_1=3,quantity_2=0,quantity_3=0))
        with self.connection() as conn, patch.object(roads,'api_key',return_value=None):
            s=day_summary(conn,'QLD','2026-10-26')
            self.assertEqual((s['booked'],s['visits'],sum(s['totals']['visit'].values())),(0,1,3))
        self.assertIn('No scheduled stops',self.summary().json['html'])
        self.assertIn('9h 00m left',self.summary().json['html'])

    def test_local_round_trip_includes_return_and_invalid_inputs_fail_closed(self):
        start, stop = Place(point=(-27.6,153)), Place(point=(-27.5,153))
        km, minutes, basis = travel(None, [start,stop])
        self.assertAlmostEqual(km,31.2,delta=.2)
        self.assertGreater(minutes, 50)
        self.assertEqual(basis,'Location estimate')
        self.assertEqual(self.summary(state='ZZ').status_code,400)
        self.assertEqual(self.summary(day='invalid').status_code,400)
        self.as_user(self.user())
        self.assertEqual(self.summary().status_code,403)

    def test_parallel_trucks_have_separate_time_budgets_but_a_shared_driver_runs_sequentially(self):
        p = self.prepare_job()
        self.post('/binflow/driver',dict(name='Second truck', state='QLD'))
        self.job(deliver=[2],site=4,legacy=False)
        p['days'][1]['items'].append(dict(id='job-2',kind='job',job_id=2,time='',notes=''))
        self.assertEqual(self.save(p).status_code,200)
        alice, bob = self.user(), self.user('Bob')
        with self.connection() as conn, patch.object(roads,'api_key',return_value='test'), patch.object(
                roads,'round_trip',return_value=dict(distance_km=25,drive_minutes=30)):
            conn.execute('UPDATE bf_jobs SET driver_id=? WHERE id=1',(alice,))
            conn.execute('UPDATE bf_jobs SET driver_id=?,truck_id=2 WHERE id=2',(bob,))
            parallel=day_summary(conn,'QLD','2026-10-27')
            self.assertEqual((parallel['duration'],parallel['km'],len(parallel['crews'])),(142,50,2))
            conn.execute('UPDATE bf_jobs SET driver_id=? WHERE id=2',(alice,))
            sequential=day_summary(conn,'QLD','2026-10-27')
            self.assertEqual((sequential['duration'],len(sequential['crews'])),(209,1))
