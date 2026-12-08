import unittest

import test_binflow_journey as journey
import test_driver_portal as portal
from binflow_helpers import RUN_DATE


class DriverNavigationTests(unittest.TestCase):
    for method in ('setUp', 'tearDown', 'post', 'rows', 'login', 'job', 'driver'):
        locals()[method] = getattr(portal.DriverPortalTests, method)

    def test_driver_pages_have_a_safe_parent_and_home_has_no_back_loop(self):
        self.assertNotIn('data-driver-back', self.client.get('/admin/dashboard').text)
        home = self.driver().text
        self.assertIn('data-root', home)
        self.assertNotIn('data-driver-back', home)
        for path in ('/employee/hit-me', '/employee/timesheet', '/employee/prestart',
                     '/employee/my-details', '/employee/details', '/employee/documents',
                     '/employee/payslips', '/employee/history', '/employee/induction',
                     '/employee/leave/history', '/employee/leave', '/binflow/driver/calendar',
                     '/binflow/driver/my-day', '/binflow/driver/pods?date=' + RUN_DATE, '/binflow/pods'):
            with self.subTest(path=path):
                page = self.client.get(path, follow_redirects=True)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.text.count('data-driver-back'), 1)
                self.assertRegex(page.text, r'data-driver-back[^>]+href="/(employee|binflow)/')
        calendar = self.client.get('/binflow/driver/calendar?date=2026-12-08&token=secret').text
        self.assertIn('data-page="/binflow/driver/calendar?date=2026-12-08"', calendar)
        self.assertEqual(self.rows('SELECT * FROM bf_workdays'), [])

    def test_warehouse_back_restores_driver_access(self):
        self.driver()
        page = self.post('/binflow/workspace', dict(workspace='warehouse', task='weigh'))
        self.assertIn('data-driver-switch', page.text)
        self.assertIn('name="workspace" value="driver"', page.text)
        returned = self.post('/binflow/workspace', dict(workspace='driver'))
        self.assertEqual(returned.request.path, '/binflow/driver/my-day')
        self.assertNotIn('data-driver-switch', returned.text)
        self.assertEqual(self.rows('SELECT * FROM bf_workdays'), [])


class RunBackTests(unittest.TestCase):
    for method in ('setUp', 'tearDown', 'post', 'rows', 'login', 'job', 'initial_delivery',
                   'exchange', 'stamp', 'choose', 'stage', 'start', 'accept_overview',
                   'simple_prestart', 'action', 'scan'):
        locals()[method] = getattr(journey.DriverJourneyTests, method)

    def test_review_and_summary_do_not_repeat_actions(self):
        day = '/binflow/driver/my-day'
        self.start()
        self.accept_overview()
        before = self.rows('SELECT * FROM bf_workdays')
        chooser = self.client.get(day).text
        self.assertIn('data-driver-step href="' + day + '?review=overview"', chooser)
        review = self.client.get(day + '?review=overview').text
        self.assertIn('Continue to truck selection', review)
        self.assertNotIn('Accept daily overview', review)
        self.assertNotIn('data-driver-step', review)
        self.assertIn('data-page="' + day + '?summary=1"', review)
        self.assertEqual(before, self.rows('SELECT * FROM bf_workdays'))
        self.choose()
        self.simple_prestart()
        for code in ('BF000003', 'BF000004'):
            self.assertTrue(self.scan('load', code).json['ok'])
        self.action('depart')
        self.assertEqual(self.stage(), 'navigate')
        run = '/binflow/driver/1/day?date=' + RUN_DATE
        self.assertIn('href="' + day + '?summary=1"', self.client.get(run).text)
        before = self.rows('SELECT * FROM bf_runs')
        for _ in range(2):
            summary = self.client.get(day + '?summary=1')
            self.assertEqual(summary.status_code, 200)
            self.assertIn('Continue my run', summary.text)
            self.assertEqual(self.client.get(run).status_code, 200)
        self.assertEqual(before, self.rows('SELECT * FROM bf_runs'))
        self.assertEqual(len(self.rows('SELECT * FROM prestarts')), 1)
