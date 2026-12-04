import json
import re
import secrets
import unittest
import uuid

import test_binflow_schedule as schedule
from binflow_route_calendar import RESET_ID


class CalendarLimitsTests(unittest.TestCase):
    for name in ('setUp','tearDown','rows','post','login','connection','plan','save'):
        locals()[name] = getattr(schedule.WeeklyScheduleTests,name)

    def prepare(self, capacity=14):
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')",(RESET_ID,'2026-10-26'))
            for state in ('QLD','NSW','VIC','SA','WA','TAS','ACT','NT'):
                conn.execute("INSERT INTO bf_rollout_states VALUES(?,'2026-10-26',1)",(state,))
            conn.execute("INSERT OR REPLACE INTO blocktexx_model(id,revision,data,updated_by,updated_at) VALUES(1,1,?,1,'now')",
                         (json.dumps(dict(states=dict(QLD=dict(truck=dict(pallet_positions=capacity,spaces=dict(bin240=.5)))))),))
            self.large=conn.execute('SELECT id FROM bf_sizes WHERE litres=1100').fetchone()[0]
            self.small=conn.execute('SELECT id FROM bf_sizes WHERE litres=240').fetchone()[0]
            for site in (3,4):
                conn.execute('INSERT OR REPLACE INTO bf_site_requirements VALUES(?,?,?)',(site,self.large,10))

    def visit(self,pid):
        return dict(id='visit-'+str(pid),kind='visit',profile_id=pid,time='',notes='')

    def booking(self,site=3,bins=(1,),day='2026-11-30',**extra):
        return self.post('/binflow/pickups/new',dict(request_key=secrets.token_urlsafe(24),
            site_id=site,warehouse_id=1,scheduled_date=day,deliver=list(bins),calendar='1',state='QLD',**extra))

    def test_actual_bookings_can_share_an_over_capacity_day(self):
        self.prepare(capacity=1)
        self.booking(bins=(1,2))
        self.booking(site=4,bins=(3,))
        self.assertEqual(len(self.rows('SELECT id FROM bf_jobs')),2)
        self.assertEqual(len(self.rows('SELECT id FROM bf_job_bins WHERE active=1')),3)
        duplicate=self.booking(site=4,bins=(3,))
        self.assertIn('already allocated',duplicate.text)
        self.assertEqual(len(self.rows('SELECT id FROM bf_jobs')),2)

    def test_national_four_digit_rollout_needs_no_stacking_override(self):
        self.prepare(capacity=1)
        for state in ('QLD','NSW','VIC','SA','WA','TAS','ACT','NT'):
            with self.subTest(state=state):
                self.post('/binflow/setup',dict(action='warehouse',name=state+' rollout depot',state=state,address='1 National Road'))
                self.post('/binflow/setup',dict(action='site',name=state+' rollout client',state=state,client_id=1,address='2 National Road'))
                with self.connection() as conn:
                    site=conn.execute('SELECT id FROM bf_locations WHERE name=?',(state+' rollout client',)).fetchone()[0]
                    depot=conn.execute('SELECT id FROM bf_locations WHERE name=?',(state+' rollout depot',)).fetchone()[0]
                    conn.execute("INSERT INTO bf_site_profiles(location_id,version,updated_at,updated_by) VALUES(?,1,'now','Office')",(site,))
                    conn.execute('INSERT INTO bf_site_requirements VALUES(?,?,1001)',(site,self.large))
                page=self.client.get(f'/binflow/pickups/new?purpose=empty_delivery&site={site}&warehouse={depot}&date=2026-12-03').text
                self.assertIn('value="1001"',page)
                result=self.post('/binflow/pickups/new',dict(request_key=secrets.token_urlsafe(24),site_id=site,warehouse_id=depot,
                    purpose='empty_delivery',scheduled_date='2026-12-03',rollout_stacking='no',**{'rollout_qty_'+str(self.large):1001}))
                self.assertIn('Empty-bin delivery scheduled',result.text)
                self.assertEqual(self.rows("""SELECT COUNT(*) n FROM bf_rollout_slots s JOIN bf_jobs j ON j.id=s.job_id
                    WHERE j.site_id=? AND j.nested_rollout=0""",(site,))[0]['n'],1001)

    def test_nested_rollout_remains_an_optional_loading_note(self):
        self.prepare(capacity=1)
        with self.connection() as conn:
            conn.execute("""INSERT OR IGNORE INTO bf_site_profiles(location_id,version,updated_at,updated_by)
                VALUES(3,1,'now','Office')""")
        form = '/binflow/pickups/new?purpose=empty_delivery&site=3&date=2026-12-03'
        page = self.client.get(form).text
        self.assertNotIn('checked', re.search(r'<input type="checkbox" name="rollout_stacking"[^>]*>', page)[0])
        self.assertIn('/admin/prestart/assets', page)
        saved = self.booking(day='2026-12-03',bins=(),rollout_stacking=['no','yes'],purpose='empty_delivery',
                             **{'rollout_qty_'+str(self.large):'5'})
        self.assertIn('Stacked empty bins selected',saved.text)
        self.assertIn('1 stacked empty-bin delivery',self.client.get(form).text)
        self.assertEqual(self.rows('SELECT nested_rollout FROM bf_jobs'),[dict(nested_rollout=1)])

    def test_migration_keeps_existing_wednesday_rollouts_and_later_unchecked_choices(self):
        from binflow_rollout_stock import migrate
        self.prepare()
        with self.connection() as conn:
            conn.execute("""INSERT OR IGNORE INTO bf_site_profiles(location_id,version,updated_at,updated_by)
                VALUES(3,1,'now','Office')""")
        self.booking(day='2026-12-02',bins=(),purpose='empty_delivery',**{'rollout_qty_'+str(self.large):'2'})
        self.booking(site=4,day='2026-12-02',bins=(1,))
        with self.connection() as conn:
            conn.execute('ALTER TABLE bf_jobs DROP COLUMN nested_rollout')
            migrate(conn)
            self.assertEqual([r[0] for r in conn.execute('SELECT nested_rollout FROM bf_jobs ORDER BY id')],[1,0])
            conn.execute('UPDATE bf_jobs SET nested_rollout=0')
            migrate(conn)
            self.assertFalse(conn.execute('SELECT 1 FROM bf_jobs WHERE nested_rollout=1').fetchone())

    def test_multiple_mixed_size_visits_can_be_moved_onto_one_day(self):
        self.prepare()
        with self.connection() as conn:
            conn.execute('UPDATE bf_site_requirements SET quantity=4 WHERE location_id=4')
            conn.execute('INSERT INTO bf_site_requirements VALUES(?,?,1)',(4,self.small))
        p=self.plan(week='2026-11-30')
        p['plan']['days'][0]['items']=[self.visit(1)]
        p['plan']['days'][1]['items']=[self.visit(2)]
        self.assertEqual(self.save(p['plan'],week='2026-11-30',plan_token=p['plan_token']).status_code,200)
        data=self.client.get('/binflow/schedule/calendar-data?state=QLD&first=2026-11-30&last=2026-11-30').json
        op=dict(uid=uuid.uuid4().hex,state='QLD',source='2026-12-01',target='2026-11-30',kind='item',item_id='visit-2')
        result=self.post('/binflow/schedule/calendar-save',dict(moves=json.dumps([op]),tokens=json.dumps({w['key']:w['token'] for w in data['weeks']})),follow=False)
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(len(self.plan(week='2026-11-30')['plan']['days'][0]['items']),2)

    def test_booking_cannot_displace_an_existing_recurring_visit(self):
        self.prepare(capacity=10)
        with self.connection() as conn:
            conn.execute("UPDATE bf_client_site_profiles SET schedule='Weekly' WHERE id=1")
        route='/binflow/collection-calendar/clients/1/add'
        page=self.client.get(route+'?date=2026-11-30')
        token=re.search(r'name="token" value="([^"]+)"',page.text)[1]
        result=self.post(route,dict(date='2026-11-30',token=token),follow=False)
        self.assertEqual(result.status_code,302,result.text)
        result=self.booking(site=4,bins=(1,))
        self.assertIn('Job saved',result.text)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs')),1)
        items=self.plan(week='2026-11-30')['plan']['days'][0]['items']
        self.assertEqual([i['profile_id'] for i in items if i['kind']=='visit'],[1])

    def test_rollout_wednesdays_open_in_all_states(self):
        self.prepare()
        for week in ('2026-11-30','2026-12-07'):
            for state in ('QLD','NSW','VIC','SA','WA','TAS','ACT','NT'):
                day=self.plan(state=state,week=week)['plan']['days'][2]
                self.assertFalse(day.get('baling_reserved'))
                self.assertFalse(any(i['kind']=='baling' for i in day['items']))
            self.assertIn('aria-label="Add allocation for '+day['date']+'"',
                          self.client.get('/binflow/collection-calendar?state=QLD&date='+week).text)

    def test_every_state_wednesday_reserved_survives_clear_and_rejects_booking(self):
        self.prepare()
        for state in ('QLD','NSW','VIC','SA','WA','TAS','ACT','NT'):
            p=self.plan(state=state,week='2026-12-14')['plan']
            self.assertEqual(p['days'][2]['items'][0]['title'],'Warehouse baling day · mandatory')
        result=self.booking(day='2026-12-16')
        self.assertIn('Wednesday is reserved',result.text)
        self.assertFalse(self.rows('SELECT * FROM bf_jobs'))
        p=self.plan(week='2026-12-14')
        p['plan']['days'][2]['items']=[]
        self.assertEqual(self.save(p['plan'],week='2026-12-14',plan_token=p['plan_token']).status_code,200)
        self.assertEqual(self.plan(week='2026-12-14')['plan']['days'][2]['items'][0]['kind'],'baling')
        preview=self.client.get('/binflow/schedule/clear-preview?state=QLD&period=week&date=2026-12-14').json
        self.assertEqual(self.post('/binflow/schedule/clear',dict(state='QLD',period='week',date='2026-12-14',token=preview['token']),follow=False).status_code,200)
        self.assertEqual(self.plan(week='2026-12-14')['plan']['days'][2]['items'][0]['kind'],'baling')
        html=self.client.get('/binflow/collection-calendar?state=QLD&date=2026-12-14').text
        self.assertNotIn('aria-label="Add allocation for 2026-12-16"',html)
        self.assertNotIn('aria-label="Move whole QLD day 2026-12-16"',html)

    def test_cannot_move_mandatory_baling_or_add_wednesday_visit(self):
        self.prepare()
        p=self.plan(week='2026-12-14')
        p['plan']['days'][2]['items'].append(self.visit(1))
        result=self.save(p['plan'],week='2026-12-14',plan_token=p['plan_token'])
        self.assertEqual(result.status_code,400,result.json)
        self.assertIn('Wednesday',result.json['error'])
        data=self.client.get('/binflow/schedule/calendar-data?state=QLD&first=2026-12-14&last=2026-12-14').json
        op=dict(uid=uuid.uuid4().hex,state='QLD',source='2026-12-16',target='2026-12-17',kind='day')
        result=self.post('/binflow/schedule/calendar-save',dict(moves=json.dumps([op]),tokens=json.dumps({w['key']:w['token'] for w in data['weeks']})),follow=False)
        self.assertEqual(result.status_code,400)
        self.assertFalse(self.rows('SELECT * FROM bf_schedule_weeks'))

    def test_future_recurring_visits_can_share_days_above_reference_capacity(self):
        self.prepare()
        p=self.plan(week='2026-12-07')
        p['plan']['days'][0]['items']=[self.visit(2)]
        self.assertEqual(self.save(p['plan'],week='2026-12-07',plan_token=p['plan_token']).status_code,200)
        with self.connection() as conn:
            conn.execute("UPDATE bf_client_site_profiles SET schedule='Weekly' WHERE id=1")
        route='/binflow/collection-calendar/clients/1/add'
        page=self.client.get(route+'?date=2026-11-30')
        token=re.search(r'name="token" value="([^"]+)"',page.text)[1]
        result=self.post(route,dict(date='2026-11-30',token=token),follow=False)
        self.assertEqual(result.status_code,302)
        self.assertEqual(len(self.rows('SELECT * FROM bf_calendar_cycles')),1)
        self.assertEqual(len(self.plan(week='2026-12-07')['plan']['days'][0]['items']),2)

    def test_existing_wednesday_job_retained_and_flagged(self):
        self.prepare()
        self.booking()
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-12-16'")
        jobs=self.rows('SELECT * FROM bf_jobs')
        day=self.plan(week='2026-12-14')['plan']['days'][2]
        self.assertTrue(day['booking_conflict'])
        self.assertEqual([i['kind'] for i in day['items']],['baling','job'])
        page=self.client.get('/binflow/collection-calendar?state=QLD&date=2026-12-14').text
        self.assertIn('Existing bookings need rescheduling',page)
        self.assertEqual(jobs,self.rows('SELECT * FROM bf_jobs'))

    def test_unknown_footprint_is_advisory(self):
        self.prepare()
        with self.connection() as conn:
            conn.execute('DELETE FROM bf_site_requirements WHERE location_id=3')
        p=self.plan(week='2026-11-30')
        p['plan']['days'][0]['items']=[self.visit(1)]
        result=self.save(p['plan'],week='2026-11-30',plan_token=p['plan_token'])
        self.assertEqual(result.status_code,200,result.json)
        self.assertIn('estimate unavailable',self.client.get('/binflow/pickups/new?site=3&date=2026-11-30').text)


if __name__=='__main__':unittest.main()
