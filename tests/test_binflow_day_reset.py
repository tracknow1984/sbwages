"""Admin recovery must preserve real work while clearing an accidental clock start."""
import html
import json
import re
import sqlite3
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import test_binflow as legacy
from binflow_workday import sheet_for_day


class DriverDayResetTests(unittest.TestCase):
    rows = legacy.BinFlowTests.rows
    post = legacy.BinFlowTests.post
    login = legacy.BinFlowTests.login
    job = legacy.BinFlowTests.job
    tearDown = legacy.BinFlowTests.tearDown

    def setUp(self):
        legacy.BinFlowTests.setUp(self)
        self.time = datetime(2026, 10, 19, 8, 15, 30, tzinfo=ZoneInfo('Australia/Sydney'))
        clock = patch('binflow.datetime', wraps=datetime)
        current = clock.start()
        current.now.side_effect = lambda zone: self.time.astimezone(zone)
        self.addCleanup(clock.stop)
        payroll = patch('app.datetime', current)
        payroll.start()
        self.addCleanup(payroll.stop)
        reset_clock = patch('binflow_day_reset.now', side_effect=lambda: self.time.astimezone(timezone.utc))
        reset_clock.start()
        self.addCleanup(reset_clock.stop)
        self.uid = self.user('nswstaff')
        self.driver = self.app.test_client()
        self.authenticate(self.driver, self.uid)

    def connection(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        return conn

    def user(self, username, role='driver'):
        with self.connection() as conn:
            return conn.execute("""INSERT INTO users
                (role,first_name,last_name,email,username,business_role,working_state)
                VALUES('employee',?,'Driver',?,?,?,'NSW')""",
                (username, username + '@example.com', username, role)).lastrowid

    def authenticate(self, client, uid):
        with client.session_transaction() as session:
            session.clear()
            session.update(uid=uid, version=self.rows('SELECT auth_version FROM users WHERE id=?', (uid,))[0]['auth_version'],
                           csrf='driver-day-reset-test')

    def driver_post(self, path, data=None):
        with self.driver.session_transaction() as session:
            token = session.setdefault('csrf', 'driver-day-reset-test')
        return self.driver.post(path, data=dict(csrf=token, **(data or {})), follow_redirects=False)

    def start(self):
        result = self.driver_post('/binflow/driver/start-day', {
            'device_at': self.time.astimezone(timezone.utc).isoformat(),
            'device_zone': 'Australia/Sydney', 'flow_version': '2',
        })
        self.assertIn(result.status_code, (302, 303), result.text)
        return self.rows('SELECT * FROM bf_workdays WHERE user_id=? AND work_date=?',
                         (self.uid, self.time.date().isoformat()))[0]

    def finish(self, day_id):
        result = self.driver_post(f'/binflow/driver/my-day/{day_id}/finish', {
            'device_at': self.time.astimezone(timezone.utc).isoformat(),
            'device_zone': 'Australia/Sydney',
        })
        self.assertIn(result.status_code, (302, 303), result.text)
        self.assertTrue(self.rows('SELECT finished_at FROM bf_workdays WHERE id=?', (day_id,))[0]['finished_at'])

    def route(self, uid=None):
        return f'/admin/staff/{uid or self.uid}/binflow-day-reset'

    def seed_entry(self, work_date, uid=None, **changes):
        uid = uid or self.uid
        with self.connection() as conn:
            person = conn.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            sid, _ = sheet_for_day(conn, person, date.fromisoformat(work_date))
            values = dict(user_id=uid, work_date=work_date, sheet_id=sid, start_time='06:00', finish_time='08:00',
                          units=150, lunch_units=50, activity='Existing saved hours', committed_at=work_date+'T08:00:00+11:00',
                          first_logged_at=work_date+'T00:01:02+00:00', first_logged_by=uid,
                          last_updated_at=work_date+'T00:03:04+00:00', last_updated_by=uid)
            values.update(changes)
            conn.execute('INSERT INTO entries ('+','.join(values)+') VALUES ('+','.join('?' for _ in values)+')', tuple(values.values()))
        return self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (uid, work_date))[0]

    def seed_day(self, work_date, uid=None, finished=False, link_date=None):
        uid = uid or self.uid
        stamp = work_date+'T06:00:00+11:00'
        with self.connection() as conn:
            wid = conn.execute("""INSERT INTO bf_workdays
                (user_id,work_date,timezone,state,started_at,start_received_at,finished_at,flow_version)
                VALUES(?,?,'Australia/Sydney','NSW',?,?,?,2)""",
                (uid, work_date, stamp, stamp, work_date+'T08:00:00+11:00' if finished else None)).lastrowid
            if link_date:
                entry = conn.execute('SELECT * FROM entries WHERE user_id=? AND work_date=?', (uid, link_date)).fetchone()
                conn.execute('INSERT INTO bf_workday_entries(workday_id,work_date,sheet_id,start_time) VALUES(?,?,?,?)',
                             (wid, link_date, entry['sheet_id'], entry['start_time']))
        return wid

    def summary(self, work_date, uid=None):
        from binflow_day_reset import review
        with self.connection() as conn:
            person = conn.execute('SELECT * FROM users WHERE id=?', (uid or self.uid,)).fetchone()
            return review(conn, person, work_date)

    def preview(self, work_date=None, uid=None):
        result = self.client.get(self.route(uid) + ('?date='+work_date if work_date else ''))
        self.assertEqual(result.status_code, 200, result.text)
        fields = {name: html.unescape(value) for name, value in re.findall(
            r'name="([^"]+)"[^>]*value="([^"]*)"', result.text)}
        return result, fields

    def act(self, work_date, action, version=None, uid=None, **changes):
        if version is None:
            _, fields = self.preview(work_date, uid)
            version = fields.get('version') or self.summary(work_date, uid)['version']
        values = dict(work_date=work_date, action=action, version=version, confirm='yes', reason='Office verified accidental start')
        values.update(changes)
        return self.post(self.route(uid), values, follow=False)

    def archives(self):
        if not self.rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bf_staff_day_resets'"):
            return []
        return self.rows('SELECT * FROM bf_staff_day_resets ORDER BY id')

    def snapshot(self):
        tables = ('bf_workdays', 'bf_workday_entries', 'bf_workday_events', 'bf_rest_breaks', 'bf_step_timings',
                  'entries', 'sheets', 'entry_audit', 'bf_jobs', 'bf_job_bins', 'bf_bins', 'bf_runs',
                  'bf_run_inspections', 'prestarts', 'prestart_photos', 'bf_manual_day_closures')
        return {table: self.rows('SELECT * FROM '+table+' ORDER BY rowid') for table in tables}

    def test_default_date_uses_nsw_midnight_not_brisbane(self):
        self.time = datetime(2026, 10, 19, 13, 30, tzinfo=timezone.utc)
        self.seed_entry('2026-10-19')
        self.seed_entry('2026-10-20')
        before = self.snapshot()
        _, fields = self.preview()
        self.assertEqual(fields['work_date'], '2026-10-20')
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_out_of_bounds_dates_reject_get_and_post_before_period_calculation(self):
        before = self.snapshot()
        for key in ('1999-12-31', '2101-01-01', '9999-12-31'):
            with self.subTest(work_date=key):
                self.assertEqual(self.client.get(self.route()+'?date='+key).status_code, 400)
                self.assertEqual(self.act(key, 'unlock', version='unused').status_code, 400)
        page, _ = self.preview()
        self.assertIn('min="2000-01-01"', page.text)
        self.assertIn('max="2100-12-31"', page.text)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_clear_historical_date_links_to_today_without_claiming_start_is_unlocked(self):
        before = self.snapshot()
        page, _ = self.preview('2026-10-18')
        self.assertIn('Selected date is clear', page.text)
        self.assertNotIn('Driver start is unlocked.', page.text)
        self.assertIn('href="'+self.route()+'?date=2026-10-19"', page.text)
        today, _ = self.preview('2026-10-19')
        self.assertIn('Driver start is unlocked.', today.text)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_overnight_hours_unlock_preserves_previous_day_and_all_hour_metadata(self):
        self.time = datetime(2026, 10, 19, 20, tzinfo=ZoneInfo('Australia/Sydney'))
        earlier = self.start()
        self.time += timedelta(hours=15)
        self.finish(earlier['id'])
        key = self.time.date().isoformat()
        original_days = self.rows('SELECT * FROM bf_workdays')
        previous_entry = self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, '2026-10-19'))[0]
        entry = self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, key))[0]
        with self.connection() as conn:
            conn.execute("UPDATE sheets SET status='submitted',rate_cents=3500,total_units=1400,total_cents=49000,submitted_at=? WHERE id=?",
                         (self.time.isoformat(), entry['sheet_id']))
        result = self.act(key, 'unlock')
        self.assertEqual(result.status_code, 303, result.text)
        after = self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, key))[0]
        self.assertEqual(after, dict(entry, committed_at=None))
        self.assertEqual(self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, '2026-10-19'))[0], previous_entry)
        self.assertEqual(self.rows('SELECT * FROM bf_workdays'), original_days)
        sheet = self.rows('SELECT * FROM sheets WHERE id=?', (entry['sheet_id'],))[0]
        self.assertEqual(sheet['status'], 'draft')
        self.assertTrue(all(sheet[field] is None for field in ('rate_cents', 'total_units', 'total_cents', 'submitted_at')))
        audit = self.rows('SELECT * FROM entry_audit WHERE user_id=? AND work_date=?', (self.uid, key))
        self.assertEqual(len(audit), 1)
        self.assertEqual((audit[0]['action'], audit[0]['admin_id']), ('unlock', 1))
        archive = self.archives()[0]
        self.assertEqual((archive['action'], archive['user_id'], archive['work_date'], archive['admin_id']), ('unlock', self.uid, key, 1))
        self.assertIn(entry, json.loads(archive['records'])['entries'])
        stable = self.snapshot()
        page, _ = self.preview(key)
        self.assertIn('Driver start is unlocked.', page.text)
        self.assertEqual(stable, self.snapshot())
        self.assertEqual(len(self.archives()), 1)
        self.authenticate(self.driver, self.uid)
        self.time += timedelta(minutes=5)
        new_day = self.start()
        self.assertNotEqual(new_day['id'], earlier['id'])
        self.assertEqual(self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, key))[0], after)

    def test_unused_day_reset_archives_exact_rows_keeps_other_work_and_retires_old_session_and_id(self):
        self.seed_entry('2026-10-18')
        self.seed_day('2026-10-18', finished=True, link_date='2026-10-18')
        self.job(deliver=(1,), legacy=False)
        previous = self.snapshot()
        day = self.start()
        key = day['work_date']
        entry = self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, key))[0]
        events = self.rows('SELECT * FROM bf_workday_events WHERE workday_id=?', (day['id'],))
        sheets = self.rows('SELECT * FROM sheets')
        version_before = self.rows('SELECT auth_version FROM users WHERE id=?', (self.uid,))[0]['auth_version']
        result = self.act(key, 'reset')
        self.assertEqual(result.status_code, 303, result.text)
        self.assertEqual(self.rows('SELECT * FROM bf_workdays'), previous['bf_workdays'])
        self.assertEqual(self.rows('SELECT * FROM entries'), previous['entries'])
        self.assertEqual(self.rows('SELECT * FROM sheets'), sheets)
        for table in ('bf_jobs', 'bf_job_bins', 'bf_bins'):
            self.assertEqual(self.rows('SELECT * FROM '+table+' ORDER BY rowid'), previous[table])
        archive = self.archives()[0]
        self.assertEqual((archive['action'], archive['workday_id'], archive['reason']), ('reset', day['id'], 'Office verified accidental start'))
        payload = json.loads(archive['records'])
        self.assertEqual(payload['bf_workdays'], [day])
        self.assertEqual(payload['entries'], [entry])
        self.assertEqual(payload['bf_workday_events'], events)
        self.assertGreater(self.rows('SELECT auth_version FROM users WHERE id=?', (self.uid,))[0]['auth_version'], version_before)
        denied = self.driver.get('/binflow/driver/my-day')
        self.assertEqual(denied.status_code, 302)
        self.assertIn('/employee/login', denied.location)
        self.assertFalse(self.rows('SELECT * FROM bf_workdays WHERE user_id=? AND work_date=?', (self.uid, key)))
        self.authenticate(self.driver, self.uid)
        self.time += timedelta(minutes=1)
        replacement = self.start()
        self.assertGreater(replacement['id'], day['id'])
        with self.connection() as conn:
            self.assertFalse(conn.execute('PRAGMA foreign_key_check').fetchall())

    def test_reset_of_unused_clock_after_legitimate_unlock_keeps_saved_hours(self):
        key = self.time.date().isoformat()
        self.seed_entry(key)
        self.assertEqual(self.act(key, 'unlock').status_code, 303)
        payroll = self.rows('SELECT * FROM entries')
        self.authenticate(self.driver, self.uid)
        day = self.start()
        link = self.rows('SELECT * FROM bf_workday_entries WHERE workday_id=?', (day['id'],))[0]
        self.assertTrue(link['unlock_id'])
        self.assertEqual(self.act(key, 'reset').status_code, 303)
        self.assertEqual(self.rows('SELECT * FROM entries'), payroll)
        self.assertFalse(self.rows('SELECT * FROM bf_workdays WHERE id=?', (day['id'],)))

    def test_admin_permissions_csrf_confirmation_and_reason_are_required(self):
        key = self.time.date().isoformat()
        self.seed_entry(key)
        _, fields = self.preview(key)
        before = self.snapshot()
        for changes in ({'reason': ''}, {'confirm': ''}):
            with self.subTest(changes=changes):
                self.assertEqual(self.act(key, 'unlock', version=fields['version'], **changes).status_code, 400)
        self.assertEqual(self.client.post(self.route(), data=dict(work_date=key, action='unlock', version=fields['version'], confirm='yes', reason='Reviewed')).status_code, 400)
        self.assertEqual(self.driver.get(self.route()).status_code, 403)
        self.assertEqual(self.driver_post(self.route(), dict(work_date=key, action='unlock', version=fields['version'], confirm='yes', reason='Reviewed')).status_code, 403)
        manager = self.user('nswmanager', role='manager')
        self.authenticate(self.driver, manager)
        self.assertEqual(self.driver.get(self.route()).status_code, 403)
        self.assertEqual(self.driver_post(self.route(), dict(work_date=key, action='unlock', version=fields['version'], confirm='yes', reason='Reviewed')).status_code, 403)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_changed_hours_reject_stale_admin_preview_without_overwriting_them(self):
        key = self.time.date().isoformat()
        self.seed_entry(key)
        _, fields = self.preview(key)
        with self.connection() as conn:
            conn.execute("UPDATE entries SET finish_time='09:00',units=250,activity='Additional verified work',last_updated_by=1 WHERE user_id=? AND work_date=?", (self.uid, key))
        before = self.snapshot()
        result = self.act(key, 'unlock', version=fields['version'])
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_queued_start_rechecks_session_after_middleware_and_before_writing(self):
        original = self.app.view_functions['bf_start_workday']

        def reset_finished_while_request_was_waiting():
            # protect() has already loaded the old session version into g.user.
            with self.connection() as conn:
                conn.execute('UPDATE users SET auth_version=auth_version+1 WHERE id=?', (self.uid,))
            return original()

        with patch.dict(self.app.view_functions, bf_start_workday=reset_finished_while_request_was_waiting):
            result = self.driver_post('/binflow/driver/start-day', {
                'device_at': self.time.astimezone(timezone.utc).isoformat(),
                'device_zone': 'Australia/Sydney', 'flow_version': '2',
            })
        self.assertEqual(result.status_code, 409, result.text)
        self.assertFalse(self.rows('SELECT * FROM bf_workdays WHERE user_id=?', (self.uid,)))
        self.assertFalse(self.rows('SELECT * FROM entries WHERE user_id=?', (self.uid,)))

    def test_cancelled_docket_with_historical_bin_movements_blocks_reset(self):
        self.post('/binflow/bins', {'warehouse_id': 2, 'size_id': 1, 'quantity': 1, 'tare': '5'})
        bid = self.rows('SELECT id FROM bf_bins WHERE location_id=2 ORDER BY id DESC')[0]['id']
        self.job(deliver=(bid,), site=5, warehouse=2, legacy=False)
        jid = self.rows('SELECT id FROM bf_jobs ORDER BY id DESC')[0]['id']
        day = self.start()
        with self.connection() as conn:
            conn.execute("UPDATE bf_jobs SET driver_id=?,status='cancelled' WHERE id=?", (self.uid, jid))
            conn.execute('UPDATE bf_job_bins SET active=0,loaded_at=?,returned_at=? WHERE job_id=?',
                         (self.time.isoformat(), self.time.isoformat(), jid))
        before = self.snapshot()
        self.assertTrue(self.summary(day['work_date'])['blockers'])
        result = self.act(day['work_date'], 'reset')
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_progressed_clock_prestarts_acceptance_and_closed_state_day_are_preserved(self):
        key = self.time.date().isoformat()
        for kind in ('prestart', 'acceptance', 'rest', 'timing', 'work-notes', 'finished', 'state-closed'):
            with self.subTest(kind=kind):
                uid = self.user('progress-'+kind)
                self.seed_entry(key, uid=uid, finish_time=None, units=0, lunch_units=0, activity='', committed_at=None, last_updated_at=None, last_updated_by=None)
                wid = self.seed_day(key, uid=uid, link_date=key)
                with self.connection() as conn:
                    tid = conn.execute('INSERT INTO bf_trucks(name,state,created_at) VALUES(?,?,?)', (kind+' truck', 'NSW', self.time.isoformat())).lastrowid
                    conn.execute('UPDATE bf_workdays SET truck_id=? WHERE id=?', (tid, wid))
                    conn.execute('INSERT INTO bf_runs(truck_id,run_date,driver_id) VALUES(?,?,?)', (tid, key, uid))
                    if kind == 'prestart':
                        pid = conn.execute("""INSERT INTO prestarts(user_id,employee_name,asset,asset_type,reading,reading_unit,
                            checks_json,failure_count,fit_for_duty,notes,signature,declaration,submitted_at,submission_token)
                            VALUES(?,?,'Truck','vehicle','100','km','[]',0,'yes','','Driver','Confirmed',?,?)""",
                            (uid, kind, self.time.isoformat(), 'prestart-reset-test')).lastrowid
                        conn.execute('INSERT INTO bf_run_inspections(truck_id,inspection_date,driver_id,prestart_id,passed) VALUES(?,?,?,?,1)', (tid, key, uid, pid))
                    elif kind == 'acceptance':
                        conn.execute('UPDATE bf_runs SET accepted_at=?,accepted_by=? WHERE truck_id=? AND run_date=?', (self.time.isoformat(), uid, tid, key))
                    elif kind == 'rest':
                        conn.execute('INSERT INTO bf_rest_breaks(workday_id,started_at) VALUES(?,?)', (wid, self.time.isoformat()))
                    elif kind == 'timing':
                        conn.execute("""INSERT INTO bf_step_timings(workday_id,truck_id,driver_id,work_date,state,timezone,
                            driver_name,truck_name,phase,scope_id,location_name,started_at,basis,bin_count,bin_mix)
                            VALUES(?,?,?,?,'NSW','Australia/Sydney','Driver','Truck','load',0,'Depot',?,'workflow',1,'240L')""",
                            (wid, tid, uid, key, self.time.isoformat()))
                    elif kind == 'work-notes':
                        conn.execute('UPDATE bf_workdays SET notes=? WHERE id=?', ('Collected paperwork from the depot.', wid))
                    elif kind == 'finished':
                        conn.execute('UPDATE bf_workdays SET finished_at=? WHERE id=?', (self.time.isoformat(), wid))
                    else:
                        conn.execute('INSERT INTO bf_manual_day_closures VALUES(?,?,?,?,?,?)', ('NSW', key, self.time.isoformat(), 1, 'Admin', '{}'))
                before = self.snapshot()
                self.assertTrue(self.summary(key, uid)['blockers'])
                result = self.act(key, 'reset', uid=uid)
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(before, self.snapshot())
                self.assertFalse(self.archives())

    def test_paid_entry_cannot_be_unlocked_or_reset(self):
        key = self.time.date().isoformat()
        entry = self.seed_entry(key)
        with self.connection() as conn:
            conn.execute("""INSERT INTO payments(sheet_id,user_id,admin_id,employee_name,employee_username,processed_by,
                week_start,week_end,total_units,rate_cents,total_cents,cash_cents,transfer_cents,processed_at)
                VALUES(?,?,1,'NSW Staff','nswstaff','Admin','2026-10-19','2026-10-25',150,3500,5250,0,5250,?)""",
                (entry['sheet_id'], self.uid, self.time.isoformat()))
        before = self.snapshot()
        self.assertTrue(self.summary(key)['blockers'])
        self.assertEqual(self.act(key, 'unlock').status_code, 409)
        self.assertEqual(self.act(key, 'reset').status_code, 409)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_unrecognized_shared_payroll_link_blocks_reset(self):
        day = self.start()
        key = day['work_date']
        self.seed_day('2026-10-18', finished=True, link_date=key)
        before = self.snapshot()
        self.assertTrue(self.summary(key)['blockers'])
        self.assertEqual(self.act(key, 'reset').status_code, 409)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_other_drivers_link_to_target_sheet_blocks_reset(self):
        day = self.start()
        key = day['work_date']
        target = self.rows('SELECT * FROM entries WHERE user_id=? AND work_date=?', (self.uid, key))[0]
        other_uid = self.user('other-linked-driver')
        other_day = self.seed_day('2026-10-18', uid=other_uid, finished=True)
        with self.connection() as conn:
            conn.execute('INSERT INTO bf_workday_entries(workday_id,work_date,sheet_id,start_time) VALUES(?,?,?,?)',
                         (other_day, key, target['sheet_id'], target['start_time']))
        before = self.snapshot()
        self.assertTrue(self.summary(key)['blockers'])
        self.assertEqual(self.act(key, 'reset').status_code, 409)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())

    def test_entry_with_missing_saved_sheet_is_blocked_without_crashing(self):
        key = self.time.date().isoformat()
        entry = self.seed_entry(key)
        # Reproduce an inconsistent legacy/imported link without relaxing application checks.
        with sqlite3.connect(self.path) as conn:
            conn.execute('DELETE FROM sheets WHERE id=?', (entry['sheet_id'],))
        before = self.snapshot()
        page, _ = self.preview(key)
        self.assertIn('missing its saved timesheet', page.text)
        self.assertEqual(self.act(key, 'unlock').status_code, 409)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.archives())


if __name__ == '__main__':
    unittest.main()
