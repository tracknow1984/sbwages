import re
import sqlite3
import unittest
import test_binflow_schedule as schedule
import test_binflow_rollout_scans as rollout
from binflow_route_calendar import RESET_ID

CALENDAR='/binflow/collection-calendar'
DRIVER='/binflow/driver/calendar'


class RequestTests(unittest.TestCase):
    for method in ('setUp','tearDown','rows','post','login','job','connection','user','as_user',
                   'plan','save','visit_plan','prepare_job'):
        locals()[method] = getattr(schedule.WeeklyScheduleTests,method)

    def test_request_is_private_stays_across_weeks_and_does_not_change_work(self):
        driver,other=self.user(),self.user('Bob')
        self.save(self.prepare_job(),action='approve',driver=driver)
        with self.connection() as conn:
            conn.execute("UPDATE users SET mobile='0400 123 456' WHERE id=?",(driver,))
        before=self.rows('SELECT * FROM bf_jobs')
        self.as_user(driver)
        url=DRIVER+'?date=2026-10-27'
        page=self.client.get(url).text
        self.assertIn('Request a change',page)
        self.assertNotIn('Confirm cancellation',page)
        key=re.search(r'name="item_key" value="([^"]+)"',page)[1]
        form=dict(date='2026-10-27',item_key=key,kind='move',comment='Gate opens at 10 <test>')
        self.as_user(other)
        self.post(DRIVER+'/request',form)
        self.as_user(driver)
        for change in (dict(date='2026-10-28'),dict(kind='none'),dict(comment=' '),dict(item_key='stale')):
            self.post(DRIVER+'/request',dict(form,**change))
        self.assertFalse(self.rows('SELECT * FROM bf_driver_requests'))
        for _ in range(2):
            self.post(DRIVER+'/request',form)
        self.assertEqual(len(self.rows('SELECT * FROM bf_driver_requests')),1)
        self.assertEqual(self.rows('SELECT * FROM bf_jobs'),before)
        self.assertFalse(self.rows('SELECT * FROM bf_workdays'))
        resolve=CALENDAR+'/driver-requests/1/resolve'
        self.assertEqual(self.post(resolve,dict(outcome='forged'),follow=False).status_code,403)
        self.as_user(1)
        self.assertNotIn('Gate opens at 10',self.client.get(CALENDAR+'?state=NSW').text)
        for route in (False,True):
            if route:
                with self.connection() as conn:
                    conn.execute("INSERT OR IGNORE INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')",(RESET_ID,'2026-10-26'))
            inbox=self.client.get(CALENDAR+'?date=2026-12-07&state=QLD').text
            for word in ('Driver change requests (1)','Gate opens at 10 &lt;test&gt;','Alice Example','BF-000001','Open day','tel:0400123456'):
                self.assertIn(word,inbox)
        self.post(resolve,dict(outcome=' '))
        self.assertIsNone(self.rows('SELECT reviewed_at FROM bf_driver_requests')[0]['reviewed_at'])
        self.post(resolve,dict(outcome='Moved as agreed'))
        self.assertNotIn('Gate opens at 10',self.client.get(CALENDAR).text)
        self.as_user(driver)
        self.assertIn('Moved as agreed',self.client.get(url).text)
        self.post(DRIVER+'/request',form)
        self.assertEqual(len(self.rows('SELECT * FROM bf_driver_requests')),1)

    def test_visit_contact_then_reassignment(self):
        driver,other=self.user(),self.user('Bob')
        plan=self.visit_plan()
        self.save(plan,action='approve',driver=driver)
        self.as_user(driver)
        url=DRIVER+'?date=2026-10-26'
        key=re.search(r'name="item_key" value="([^"]+)"',self.client.get(url).text)[1]
        form=dict(date='2026-10-26',item_key=key,kind='contact',comment='Call me re loading dock')
        self.post(DRIVER+'/request',form)
        self.as_user(1)
        self.assertIn('Contact driver',self.client.get(CALENDAR).text)
        self.save(plan,1,'approve',other)
        self.post(CALENDAR+'/driver-requests/1/resolve',dict(outcome='Other driver assigned'))
        self.as_user(driver)
        self.assertIn('Other driver assigned',self.client.get(url).text)
        self.post(DRIVER+'/request',dict(form,previous=1))
        self.assertEqual(len(self.rows('SELECT * FROM bf_driver_requests')),1)
        self.as_user(other)
        self.assertNotIn('Call me re loading dock',self.client.get(url).text)


class ActiveDayTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run'):
        locals()[method] = getattr(rollout.RolloutScanTests,method)

    def test_change_order_and_send_only_requested_reschedules_to_admin(self):
        self.prepare_run()
        page=self.client.get(DRIVER).text
        self.assertIn('Change today’s stop order',page)
        self.assertIn('Does this job need to be rescheduled?',page)
        change=dict(source='calendar',job_id=4,decision='move',position=1,sequence='3,4',reason='Dock available now')
        for _ in range(2):
            self.action('cancel-stop',**change)
        self.assertEqual([row['id'] for row in self.rows("SELECT id FROM bf_jobs WHERE status='scheduled' ORDER BY run_order,id")],[4,3])
        self.assertEqual(self.stage(),'load')
        self.action('cancel-stop',job_id=4,reason='No answer')
        self.action('cancel-stop',job_id=4,decision='reschedule',reason=' ')
        self.assertFalse(self.rows('SELECT * FROM bf_stop_exceptions WHERE job_id IN (3,4)'))
        self.action('cancel-stop',job_id=4,decision='reschedule',reason='Client on leave',source='calendar')
        self.action('cancel-stop',job_id=3,decision='cancel',reason='No longer required')
        self.assertEqual(self.rows("SELECT job_id,reschedule_requested FROM bf_stop_exceptions WHERE job_id IN (3,4) ORDER BY job_id"),
                         [dict(job_id=3,reschedule_requested=0),dict(job_id=4,reschedule_requested=1)])
        self.assertFalse(self.rows('SELECT * FROM bf_jobs WHERE id>4'))
        path='/binflow/cancelled-jobs/4'
        details=dict(source='calendar',calendar_state='QLD',calendar_date='2026-12-07',decision='rescheduled',date='2026-11-03')
        self.assertEqual(self.post(path,details,follow=False).status_code,403)
        self.post('/logout')
        self.login()
        self.assertNotIn('Client on leave',self.client.get(CALENDAR+'?state=NSW').text)
        url=CALENDAR+'?state=QLD&date=2026-12-07'
        page=self.client.get(url).text
        self.assertIn('Requested reschedules (1)',page)
        self.assertIn('Client on leave',page)
        self.assertNotIn('No longer required',page)
        self.assertIn('No longer required',self.client.get('/binflow/cancelled-jobs').text)
        self.post(path,dict(details,date='2026-10-18'))
        self.assertIn('Client on leave',self.client.get(url).text)
        for _ in range(2):
            self.post(path,details)
        self.assertEqual(len(self.rows('SELECT * FROM bf_jobs WHERE id>4')),1)
        self.assertIn('Review replacement',self.client.get(url).text)
        self.post('/binflow/pickups/5/review',dict(decision='reject',notes='Change of dates'))
        page=self.client.get(url).text
        self.assertIn('Client on leave',page)
        self.assertIn('Reschedule for approval',page)
        self.post(path,dict(details,date='2026-11-05'))
        self.post('/binflow/pickups/6/review',dict(decision='approve'))
        self.assertIn('Awaiting publication',self.client.get(url).text)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_jobs SET schedule_live=1 WHERE id=6')
        self.assertNotIn('Client on leave',self.client.get(url).text)

    def test_in_progress_exchange_cannot_be_moved_behind_another_stop(self):
        self.prepare_run()
        for code in ('BF000005','BF000006','BF000007'):
            self.assertTrue(self.scan('load',code).json['ok'])
        self.action('depart')
        self.action('client-arrival',job_id=3)
        self.assertTrue(self.scan('deliver','BF000006').json['ok'])
        page=self.action('cancel-stop',source='calendar',job_id=4,decision='move',position=1,
                         sequence='3,4',reason='Dock open')
        self.assertIn('Finish the current exchange',page.text)
        self.assertEqual([r['id'] for r in self.rows("SELECT id FROM bf_jobs WHERE status='scheduled' ORDER BY run_order,id")],[3,4])
        self.assertEqual(self.stage(),'deliver')
