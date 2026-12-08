"""Calendar moves preserve publication, custody, concurrency and state boundaries."""
import json
import uuid
import unittest
import test_binflow_schedule as schedule
from binflow_route_calendar import RESET_ID


class CalendarEditTests(unittest.TestCase):
    for _name in ('setUp','tearDown','rows','post','login','job','connection','user','as_user','plan','save','visit_plan','prepare_job'):
        locals()[_name] = getattr(schedule.WeeklyScheduleTests, _name)

    def data(self,state='QLD',first='2026-10-26',last='2026-11-08'):
        return self.client.get(f'/binflow/schedule/calendar-data?state={state}&first={first}&last={last}')

    def move(self,source='2026-10-26',target='2026-10-30',kind='day',state='QLD',**extra):
        return dict(uid=uuid.uuid4().hex,state=state,source=source,target=target,kind=kind,**extra)

    def calendar_save(self,moves,tokens=None):
        if tokens is None:tokens={w['key']:w['token'] for w in self.data().json['weeks']}
        return self.post('/binflow/schedule/calendar-save',dict(moves=json.dumps(moves),tokens=json.dumps(tokens)),follow=False)

    def test_saved_day_uses_live_completion_without_waiting_for_signed_pod(self):
        plan = self.prepare_job()
        self.assertEqual(self.save(plan,action='approve',driver=self.user()).status_code,200)
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')",(RESET_ID,'2026-10-26'))
        saved = self.rows('SELECT * FROM bf_schedule_weeks')
        def stop():
            return self.data().json['weeks'][0]['plan']['days'][1]['items'][0]
        self.assertEqual(stop()['calendar_outcome'],'')
        for status in ('collected','received','complete'):
            with self.connection() as conn:
                conn.execute("UPDATE bf_jobs SET status=?,collected_at='2026-10-27T10:15:00+10:00' WHERE id=1",(status,))
            self.assertEqual(stop()['calendar_outcome'],'completed')
            page = self.client.get('/binflow/pickups/1').text
            self.assertIn('✓ Completed',page)
            self.assertIn('POD awaiting sign-off',page)
        for view in ('week','month'):
            page = self.client.get('/binflow/collection-calendar?date=2026-10-27&state=QLD&view='+view)
            self.assertIn('data-result-job="1" data-outcome="completed"',page.text)
        report=self.post('/binflow/schedule/day-summary',dict(state='QLD',date='2026-10-27'),follow=False)
        self.assertIn('✓ Completed',report.json['html'])
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE id=1")
        self.assertEqual(stop()['calendar_outcome'],'cancelled')
        self.assertEqual(self.rows('SELECT * FROM bf_schedule_weeks'),saved)

    def test_saved_stop_uses_linked_company_and_suburb_across_calendar_views(self):
        plan = self.prepare_job()
        self.assertEqual(self.save(plan, action='approve', driver=self.user()).status_code, 200)
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')", (RESET_ID, '2026-10-26'))
            conn.execute("UPDATE bf_client_site_profiles SET customer_site='Regional branch', group_name='Tier 3',suburb='Eagle Farm' WHERE location_id=3")
        before = self.rows('SELECT * FROM bf_schedule_weeks')
        week = self.data().json['weeks'][0]
        stop = week['plan']['days'][1]['items'][0]
        expected = 'Client Alpha · Eagle Farm · Regional branch'
        self.assertEqual(stop['calendar_label'], expected)
        self.assertIn('BF-', stop['calendar_reference'])
        for view in ('week', 'month'):
            page = self.client.get('/binflow/collection-calendar?date=2026-10-27&state=QLD&view=' + view)
            self.assertIn(expected, page.text)
        progress = self.client.get('/binflow/schedule/calendar-progress?first=2026-10-27&last=2026-10-27&state=QLD')
        self.assertEqual(progress.json['days']['QLD:2026-10-27']['entries'][0]['calendar_label'], expected)
        self.assertEqual(self.plan()['plan_token'], week['token'])
        self.assertEqual(before, self.rows('SELECT * FROM bf_schedule_weeks'))

    def test_tier_is_not_a_company_and_suburb_can_come_from_the_job_address(self):
        from binflow_calendar_labels import add_stop_labels
        self.job(deliver=[1])
        with self.connection() as conn:
            conn.execute("UPDATE bf_client_site_profiles SET group_name='Tier 2', suburb='',address='8 Depot Road' WHERE location_id=3")
            conn.execute("UPDATE bf_jobs SET site_address='8 Depot Road, EAGLE FARM QLD 4009' WHERE id=1")
            job = {'job_id': 1}
            visit = {'profile_id': 1}
            depot = {'kind': 'baling', 'title': 'Depot'}
            add_stop_labels(conn, [job, visit, depot])
            self.assertEqual(job['calendar_label'], 'Client Alpha · Eagle Farm · Alpha QLD')
            self.assertEqual(visit['calendar_label'], 'Client Alpha · Suburb not recorded · Alpha QLD')
            self.assertEqual(depot, {'kind': 'baling', 'title': 'Depot'})
            conn.execute("UPDATE bf_client_site_profiles SET group_name='Textiles Co',suburb='Eagle Farm' WHERE location_id=3")
            add_stop_labels(conn, [visit])
            self.assertEqual(visit['calendar_label'], 'Textiles Co · Eagle Farm · Alpha QLD')

    def test_day_swap_moves_notes_and_keeps_destination_work(self):
        p=self.visit_plan();p['days'][0]['notes']='Monday instruction'
        p['days'][4]['items']=[dict(id='baling-friday',kind='baling',time='06:30',notes='Depot')]
        p['days'][4]['notes']='Friday instruction'
        self.assertEqual(self.save(p).status_code,200)
        result=self.calendar_save([self.move()]);self.assertEqual(result.status_code,200,result.json)
        p=self.plan()['plan']
        self.assertEqual(p['days'][0]['items'][0]['kind'],'baling')
        self.assertEqual(p['days'][4]['items'][0]['profile_id'],1)
        self.assertEqual(p['days'][4]['notes'],'Monday instruction')
        self.assertEqual(p['days'][0]['notes'],'Friday instruction')
        self.assertFalse(p['days'][4]['estimate_valid'])
        self.assertEqual(self.rows('SELECT status,revision FROM bf_schedule_weeks'),[dict(status='draft',revision=2)])

    def test_move_date_appends_without_displacing_destination_and_rejects_an_empty_repeat(self):
        p = self.visit_plan()
        p['days'][0]['notes'] = 'Front gate'
        p['days'][4].update(notes='Rear gate', items=[
            dict(id='beta', kind='visit', profile_id=2, time='06:30', notes='First stop')])
        self.assertEqual(self.save(p).status_code, 200)
        result = self.calendar_save([self.move(kind='move_day')])
        self.assertEqual(result.status_code, 200, result.json)
        days = self.plan()['plan']['days']
        self.assertEqual((days[0]['items'], days[0]['notes']), ([], ''))
        self.assertEqual([item['profile_id'] for item in days[4]['items']], [2, 1])
        self.assertEqual(days[4]['notes'], 'Rear gate\nFront gate')
        before = self.rows('SELECT * FROM bf_schedule_weeks')
        for source in ('2026-10-26', '2026-10-30'):
            self.assertEqual(self.calendar_save([self.move(kind='move_day', source=source)]).status_code, 400)
        self.assertEqual(before, self.rows('SELECT * FROM bf_schedule_weeks'))

    def test_move_date_preserves_separately_approved_job_and_leaves_other_day_alone(self):
        driver = self.user()
        self.prepare_job()
        self.job(deliver=[2], site=4, legacy=False)
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-10-27', driver_id=? WHERE id=1", (driver,))
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-10-29', driver_id=? WHERE id=2", (driver,))
            conn.execute("UPDATE bf_job_bins SET loaded_at='2026-10-29' WHERE job_id=2")
        other = self.rows('SELECT * FROM bf_jobs WHERE id=2')
        response = self.calendar_save([self.move(kind='move_day', source='2026-10-27')])
        self.assertEqual(response.status_code, 200, response.json)
        job = self.rows('SELECT * FROM bf_jobs WHERE id=1')[0]
        self.assertEqual((job['scheduled_date'], job['schedule_live'], job['driver_id']), ('2026-10-30', 1, driver))
        self.assertEqual(self.rows('SELECT * FROM bf_jobs WHERE id=2'), other)

    def test_move_stop_across_weeks_then_reorder_and_undo_by_not_saving(self):
        p=self.visit_plan();p['days'][0]['items'].append(dict(id='second',kind='visit',profile_id=2,time='',notes=''))
        self.save(p)
        other=self.plan(week='2026-11-02')['plan']
        for d in other['days']:d['items']=[]
        other['days'][1]['items']=[dict(id='target-baling',kind='baling',time='06:30',notes='')]
        self.save(other,week='2026-11-02')
        before=self.rows('SELECT * FROM bf_schedule_weeks');self.data()
        self.assertEqual(before,self.rows('SELECT * FROM bf_schedule_weeks'))
        op=self.move(target='2026-11-03',kind='item',item_id='new-visit')
        reorder=self.move(source='2026-11-03',target='2026-11-03',kind='item',item_id=f'cal-{op["uid"]}-item',before='target-baling')
        result=self.calendar_save([op,reorder]);self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(self.plan()['plan']['days'][0]['items'][0]['profile_id'],2)
        items=self.plan(week='2026-11-02')['plan']['days'][1]['items']
        self.assertEqual([i['kind'] for i in items],['visit','baling'])
        self.assertEqual([r['revision'] for r in self.rows('SELECT revision FROM bf_schedule_weeks')],[2,2])

    def test_single_draft_job_move_preserves_other_jobs_and_rollout_slots(self):
        p = self.prepare_job()
        self.job(deliver=[2], site=4, legacy=False)
        self.job(deliver=[3], site=4, legacy=False)
        p['days'][1]['items'].append(dict(id='job-2',kind='job',job_id=2,time='10:00',notes='Stay here'))
        p['days'][1]['notes'] = 'Keep the day notes here'
        p['days'][4]['items'] = [dict(id='job-3',kind='job',job_id=3,time='12:00',notes='Later')]
        self.assertEqual(self.save(p).status_code,200)
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(1,1)")
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-10-27',run_order=2 WHERE id=2")
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-10-30',run_order=1 WHERE id=3")
        bins = self.rows('SELECT * FROM bf_job_bins')
        slots = self.rows('SELECT * FROM bf_rollout_slots')
        result = self.calendar_save([self.move(source='2026-10-27',kind='item',item_id='job-1',before='job-3')])
        self.assertEqual(result.status_code,200,result.json)
        self.assertIn('Job moved',result.json['message'])
        days = self.plan()['plan']['days']
        self.assertEqual([i['job_id'] for i in days[1]['items']],[2])
        self.assertEqual(days[1]['notes'],'Keep the day notes here')
        self.assertEqual([i['job_id'] for i in days[4]['items']],[1,3])
        self.assertEqual([i['time'] for i in days[4]['items']],['08:00','12:00'])
        jobs = self.rows('SELECT * FROM bf_jobs ORDER BY id')
        self.assertEqual([(j['scheduled_date'],j['run_order']) for j in jobs],
                         [('2026-10-30',1),('2026-10-27',1),('2026-10-30',2)])
        self.assertEqual(jobs[0]['truck_id'],1)
        self.assertEqual([j['schedule_live'] for j in jobs],[0,0,0])
        self.assertEqual(self.rows('SELECT status FROM bf_schedule_weeks'),[dict(status='draft')])
        self.assertEqual(self.rows('SELECT * FROM bf_job_bins'),bins)
        self.assertEqual(self.rows('SELECT * FROM bf_rollout_slots'),slots)

    def test_job_move_across_draft_weeks_does_not_withdraw_unrelated_pending_jobs(self):
        self.prepare_job()
        self.job(deliver=[2], site=4, legacy=False)
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET scheduled_date='2026-10-27',approval_status='pending',run_order=id")
        other = self.rows('SELECT * FROM bf_jobs WHERE id=2')[0]
        result = self.calendar_save([self.move(source='2026-10-27',target='2026-11-03',kind='item',item_id='job-1')])
        self.assertEqual(result.status_code,200,result.json)
        other['run_order'] = 1
        self.assertEqual(self.rows('SELECT * FROM bf_jobs WHERE id=2'),[other])
        moved = self.rows('SELECT * FROM bf_jobs WHERE id=1')[0]
        self.assertEqual((moved['scheduled_date'],moved['approval_status'],moved['schedule_live']),('2026-11-03','pending',0))
        self.assertEqual([r['status'] for r in self.rows('SELECT status FROM bf_schedule_weeks')],['draft','draft'])

    def test_published_cross_week_docket_uses_destination_driver_and_keeps_stock_and_truck(self):
        alice=self.user();bob=self.user('Bob');p=self.prepare_job()
        self.assertEqual(self.save(p,action='approve',driver=alice).status_code,200)
        target=self.plan(week='2026-11-02')['plan']
        for d in target['days']:d['items']=[]
        target['days'][4]['items']=[dict(id='depot',kind='baling',time='06:30',notes='')]
        self.assertEqual(self.save(target,action='approve',driver=bob,week='2026-11-02').status_code,200)
        before=self.rows('SELECT * FROM bf_job_bins');bins=self.rows('SELECT * FROM bf_bins')
        result=self.calendar_save([self.move(source='2026-10-27',target='2026-11-03')])
        self.assertEqual(result.status_code,200,result.json)
        job=self.rows('SELECT * FROM bf_jobs')[0]
        self.assertEqual((job['scheduled_date'],job['driver_id'],job['truck_id'],job['schedule_live']),('2026-11-03',bob,1,1))
        self.assertEqual(before,self.rows('SELECT * FROM bf_job_bins'));self.assertEqual(bins,self.rows('SELECT * FROM bf_bins'))
        self.assertEqual([r['status'] for r in self.rows('SELECT status FROM bf_schedule_weeks')],['published','published'])
        self.as_user(alice);self.assertNotIn(b'Job / allocation',self.client.get('/binflow/driver/my-day?summary=1&date=2026-10-27').data)
        self.as_user(bob);self.assertIn(b'Job / allocation',self.client.get('/binflow/driver/my-day?summary=1&date=2026-11-03').data)

    def test_transfer_into_draft_needs_approval_and_preserves_assigned_truck(self):
        driver=self.user();p=self.prepare_job();self.save(p,action='approve',driver=driver)
        result=self.calendar_save([self.move(kind='move_day',source='2026-10-27',target='2026-11-03')])
        self.assertEqual(result.status_code,200,result.json)
        job = self.rows('SELECT * FROM bf_jobs')[0]
        self.assertEqual((job['truck_id'],job['schedule_live'],job['scheduled_date'],job['scheduled_time'],job['run_order']),
                         (1,0,'2026-11-03','08:00',1))
        progress = self.client.get('/binflow/schedule/calendar-progress?first=2026-10-26&last=2026-11-08&state=QLD')
        self.assertEqual([key for key, day in progress.json['days'].items()
                          for entry in day['entries'] if entry['job_id']==job['id']], ['QLD:2026-11-03'])
        self.assertEqual(self.rows("SELECT status,driver_id FROM bf_schedule_weeks WHERE week_start='2026-11-02'"),[dict(status='draft',driver_id=None)])
        self.as_user(driver);self.assertNotIn(b'Job / allocation',self.client.get('/binflow/driver/my-day?summary=1&date=2026-11-03').data)

    def test_admin_transfers_into_returned_day_and_back_without_reopening_the_run(self):
        driver=self.user()
        p=self.prepare_job()
        self.job(deliver=[2],site=4,legacy=False)
        self.post('/binflow/pickups/2/truck',dict(truck_id=1))
        p['days'][4]['items']=[dict(id='job-2',kind='job',job_id=2,time='08:00',notes='')]
        self.assertEqual(self.save(p,action='approve',driver=driver).status_code,200)
        source,target='2026-10-27','2026-10-30'
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET status='complete',pod_signed_at='signed' WHERE id=2")
            conn.execute("UPDATE bf_runs SET departed_at='started',returned_at='finished',accepted_at='signed',accepted_manifest='unchanged' WHERE truck_id=1 AND run_date=?",(target,))
        run=self.rows("SELECT * FROM bf_runs WHERE truck_id=1 AND run_date=?",(target,))
        self.assertTrue(run)
        history=self.rows('SELECT * FROM bf_jobs WHERE id=2')
        before=self.rows('SELECT * FROM bf_job_bins')
        self.assertIn(target,self.data().json['weeks'][0]['closed'])
        into=self.move(source,target,'item',item_id='job-1',before='job-2')
        manager=self.user('Manager',role='manager')
        self.as_user(manager)
        blocked=self.calendar_save([into])
        self.assertEqual(blocked.status_code,400)
        self.assertIn('locked',blocked.json['error'])
        self.post('/logout');self.login()
        moved=self.calendar_save([into])
        self.assertEqual(moved.status_code,200,moved.json)
        self.assertIn('planning only',moved.json['message'])
        self.assertEqual(self.rows('SELECT scheduled_date,schedule_live FROM bf_jobs WHERE id=1'),
                         [dict(scheduled_date=target,schedule_live=0)])
        self.assertIn(target,self.data().json['weeks'][0]['closed'])
        bad=self.calendar_save([self.move(target,source,'item',item_id='job-2')])
        self.assertEqual(bad.status_code,400,bad.json)
        back=self.calendar_save([self.move(target,source,'item',item_id='job-1')])
        self.assertEqual(back.status_code,200,back.json)
        self.assertEqual(self.rows('SELECT scheduled_date,schedule_live FROM bf_jobs WHERE id=1'),
                         [dict(scheduled_date=source,schedule_live=1)])
        self.assertEqual(history,self.rows('SELECT * FROM bf_jobs WHERE id=2'))
        self.assertEqual(run,self.rows("SELECT * FROM bf_runs WHERE truck_id=1 AND run_date=?",(target,)))
        self.assertEqual(before,self.rows('SELECT * FROM bf_job_bins'))
        self.assertFalse(self.rows('SELECT * FROM bf_calendar_holds'))

    def test_manual_closed_day_cross_week_preserves_existing_closure(self):
        driver=self.user();p=self.prepare_job()
        self.assertEqual(self.save(p,action='approve',driver=driver).status_code,200)
        with self.connection() as conn:
            conn.execute("""INSERT INTO bf_manual_day_closures VALUES('QLD','2026-11-03','closed',?,'test','{}')""",(driver,))
        result=self.calendar_save([self.move('2026-10-27','2026-11-03','move_day')])
        self.assertEqual(result.status_code,200,result.json)
        day=self.data().json['weeks'][1]['plan']['days'][1]
        item=next(i for i in day['items'] if i.get('job_id')==1)
        self.assertIn('Planning only',item['detail'])
        result=self.calendar_save([self.move('2026-11-03','2026-10-27','item',item_id=item['id'])])
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(self.rows("SELECT closed_at FROM bf_manual_day_closures"),[dict(closed_at='closed')])
        self.assertEqual(self.rows("SELECT scheduled_date FROM bf_jobs WHERE id=1"),[dict(scheduled_date='2026-10-27')])

    def test_started_job_and_stale_tokens_roll_back_both_weeks(self):
        driver=self.user();p=self.prepare_job();self.save(p,action='approve',driver=driver)
        tokens={w['key']:w['token'] for w in self.data().json['weeks']}
        p['days'][4]['notes']='Another admin edit';self.save(p,1)
        move=self.move(source='2026-10-27',target='2026-11-03')
        result=self.calendar_save([move],tokens);self.assertEqual(result.status_code,409,result.json)
        with self.connection() as conn:conn.execute("UPDATE bf_job_bins SET loaded_at='2026-10-27T07:00:00' WHERE job_id=1")
        before=self.rows('SELECT * FROM bf_schedule_weeks');jobs=self.rows('SELECT * FROM bf_jobs')
        result=self.calendar_save([move]);self.assertEqual(result.status_code,400,result.json)
        self.assertEqual(before,self.rows('SELECT * FROM bf_schedule_weeks'));self.assertEqual(jobs,self.rows('SELECT * FROM bf_jobs'))

    def test_duplicate_stops_and_baling_are_rejected_without_partial_save(self):
        p=self.visit_plan();p['days'][1]['items']=[dict(id='same-client',kind='visit',profile_id=1,time='',notes='')]
        self.save(p);before=self.rows('SELECT * FROM bf_schedule_weeks')
        result=self.calendar_save([self.move(kind='item',item_id='new-visit',target='2026-10-27')])
        self.assertEqual(result.status_code,400,result.json);self.assertEqual(before,self.rows('SELECT * FROM bf_schedule_weeks'))

    def active_route(self, published):
        from binflow_acceptance import manifest
        driver = self.user()
        day = '2026-10-27'
        plan = self.prepare_job()
        for jid in (2,3):
            self.job(deliver=[jid], site=4 if jid==2 else 3, legacy=False)
            self.post(f'/binflow/pickups/{jid}/truck', dict(truck_id=1))
            plan['days'][1]['items'].append(dict(id=f'job-{jid}',kind='job',job_id=jid,time='',notes=''))
        if published:
            saved = self.save(plan,action='approve',driver=driver)
            self.assertEqual(saved.status_code,200,saved.json)
        with self.connection() as conn:
            if not published:
                conn.execute("UPDATE bf_jobs SET scheduled_date=?,driver_id=?,run_order=0 WHERE truck_id=1", (day,driver))
            conn.execute('INSERT OR IGNORE INTO bf_runs(truck_id,run_date,driver_id) VALUES(1,?,?)',(day,driver))
            signature = manifest(conn,1,day)[2]
            conn.execute("""UPDATE bf_runs SET accepted_at=?,accepted_by=?,accepted_manifest=?,departed_at=?
                WHERE truck_id=1 AND run_date=?""",(day,driver,signature,day,day))
            conn.execute('UPDATE bf_job_bins SET loaded_at=?',(day,))
        return day,driver

    def test_admin_reorders_loaded_published_stops_and_driver_keeps_acceptance(self):
        from binflow_acceptance import manifest
        day,driver = self.active_route(published=True)
        with self.connection() as conn:
            conn.execute('UPDATE bf_jobs SET driver_arrived_at=? WHERE id=1',(day,))
        scans = self.rows('SELECT * FROM bf_job_bins')
        slots = self.rows('SELECT * FROM bf_rollout_slots')
        op = self.move(day,day,'item',item_id='job-3',before='job-2')
        saved = self.calendar_save([op])
        self.assertEqual(saved.status_code,200,saved.json)
        with self.connection() as conn:
            route,_,signature = manifest(conn,1,day)
            self.assertEqual([j['id'] for j in route],[1,3,2])
            run = conn.execute('SELECT * FROM bf_runs WHERE truck_id=1 AND run_date=?',(day,)).fetchone()
            self.assertEqual((run['accepted_at'],run['accepted_by'],run['accepted_manifest']),(day,driver,signature))
        self.assertEqual(scans,self.rows('SELECT * FROM bf_job_bins'))
        self.assertEqual(slots,self.rows('SELECT * FROM bf_rollout_slots'))
        self.assertEqual(self.rows('SELECT DISTINCT approval_status,schedule_live,driver_id,truck_id FROM bf_jobs'),
                         [dict(approval_status='approved',schedule_live=1,driver_id=driver,truck_id=1)])
        blocked = self.calendar_save([self.move(day,day,'item',item_id='job-2',before='job-1')])
        self.assertEqual(blocked.status_code,400,blocked.json)
        self.assertEqual([r['id'] for r in self.rows('SELECT id FROM bf_jobs ORDER BY run_order,id')],[1,3,2])
        self.assertEqual(self.rows("SELECT revision,status FROM bf_schedule_weeks"),[dict(revision=2,status='published')])
        self.assertEqual(len(self.rows("SELECT id FROM bf_run_acceptance_history WHERE action='Stop order changed by admin'")),1)

    def test_admin_can_change_next_stop_on_an_independently_approved_run(self):
        from binflow_acceptance import manifest
        day,driver = self.active_route(published=False)
        op = self.move(day,day,'item',item_id='job-3',before='job-1')
        tokens = {week['key']:week['token'] for week in self.data().json['weeks']}
        before = self.rows('SELECT * FROM bf_bins')
        saved = self.calendar_save([op],tokens)
        self.assertEqual(saved.status_code,200,saved.json)
        self.assertEqual(self.calendar_save([op],tokens).status_code,409)
        with self.connection() as conn:
            route,_,signature = manifest(conn,1,day)
            self.assertEqual([j['id'] for j in route],[3,1,2])
            self.assertEqual(signature,conn.execute('SELECT accepted_manifest FROM bf_runs WHERE run_date=?',(day,)).fetchone()[0])
        self.assertEqual(before,self.rows('SELECT * FROM bf_bins'))
        self.assertEqual(self.rows('SELECT DISTINCT driver_id,schedule_week_id,schedule_live FROM bf_jobs'),
                         [dict(driver_id=driver,schedule_week_id=None,schedule_live=1)])
        self.as_user(driver)
        self.assertEqual(self.client.get('/binflow/driver/1/day/state?date='+day).json['current'],3)

    def test_reorder_cannot_displace_partial_scans_or_approve_an_unaccepted_manifest(self):
        day,_ = self.active_route(published=True)
        with self.connection() as conn:
            conn.execute('UPDATE bf_job_bins SET delivered_at=? WHERE job_id=1',(day,))
            conn.execute("UPDATE bf_runs SET accepted_manifest='stale' WHERE run_date=?",(day,))
        blocked = self.calendar_save([self.move(day,day,'item',item_id='job-2',before='job-1')])
        self.assertEqual(blocked.status_code,400,blocked.json)
        allowed = self.calendar_save([self.move(day,day,'item',item_id='job-3',before='job-2')])
        self.assertEqual(allowed.status_code,200,allowed.json)
        self.assertEqual(self.rows('SELECT accepted_manifest FROM bf_runs WHERE run_date=?',(day,)),
                         [dict(accepted_manifest='stale')])

    def test_calendar_data_and_mutation_require_an_office_workspace_and_csrf(self):
        p=self.visit_plan();self.save(p)
        for role in ('driver','contractor','labour'):
            self.as_user(self.user(role,role=role))
            self.assertEqual(self.data().status_code,403)
            self.assertEqual(self.calendar_save([self.move()],{}).status_code,403)
        self.as_user(1)
        self.assertEqual(self.client.post('/binflow/schedule/calendar-save',data={}).status_code,400)
        self.assertEqual(self.data(state='BAD').status_code,400)
        self.assertEqual(self.data(last='2027-11-08').status_code,400)
        self.assertEqual(self.calendar_save([self.move(target='2026-10-01')]).status_code,400)

    def test_removed_screens_redirect_and_are_absent_from_navigation(self):
        with self.connection() as conn:conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','2026-10-23')",(RESET_ID,'2026-10-26'))
        before=self.rows('SELECT * FROM bf_schedule_weeks')
        for path in ('/binflow/schedule?state=QLD&date=2026-10-26','/binflow/pickups?state=QLD',
                     '/binflow/calendar?state=QLD&date=2026-10-26', '/binflow/allocation-approvals?state=QLD'):
            result=self.client.get(path)
            self.assertEqual(result.status_code,302)
            self.assertIn('/binflow/collection-calendar',result.location)
        page=self.client.get('/binflow/collection-calendar?state=QLD&date=2026-10-26').data
        for text in (b'Weekly dispatch',b'Pickups &amp; deliveries',b'Pickups & deliveries',b'Manage / approve week',b'/binflow/schedule?',b'binflow-schedule.js',b'Daily schedule',b'Allocation approvals',b'/binflow/allocation-approvals'):
            self.assertNotIn(text,page)
        self.assertIn(b'Calendar options',page)
        self.assertEqual(before,self.rows('SELECT * FROM bf_schedule_weeks'))
        driver=self.user();self.as_user(driver)
        result=self.client.get('/binflow/schedule?date=2026-10-26')
        self.assertEqual(result.status_code,302);self.assertIn('/binflow/driver/my-day?',result.location)
        legacy=self.client.get('/binflow/calendar?date=2026-10-26')
        self.assertEqual(legacy.status_code,302);self.assertEqual(legacy.location,'/binflow/driver/calendar?date=2026-10-26')
        page=self.client.get(result.location).data
        self.assertNotIn(b'My weekly schedule',page);self.assertNotIn(b'My week</a>',page)

    def test_main_calendar_exposes_direct_edit_controls_to_managers_and_admins(self):
        with self.connection() as conn:conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','2026-10-23')",(RESET_ID,'2026-10-26'))
        self.save(self.visit_plan())
        page=self.client.get('/binflow/collection-calendar?date=2026-10-26&state=QLD').data
        self.assertIn(b'data-calendar-editor',page);self.assertIn(b'calendar-expanded-day',page)
        self.assertIn(b'data-drag-date="2026-10-26"',page);self.assertIn(b'Save changes',page)
        self.as_user(self.user('Manager',role='manager'))
        page=self.client.get('/binflow/collection-calendar?date=2026-10-26&state=QLD').data
        self.assertIn(b'data-calendar-editor',page);self.assertIn(b'calendar-expanded-day',page)


if __name__=='__main__':unittest.main()
