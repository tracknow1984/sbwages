import re
import unittest

import test_binflow_schedule as schedule
from binflow_route_calendar import RESET_ID


class WarehouseHoursTests(unittest.TestCase):
    for _name in ('setUp','tearDown','rows','post','login','connection','user','as_user'):
        locals()[_name] = getattr(schedule.WeeklyScheduleTests, _name)

    def link(self, date, state='QLD', wid=1):
        return f'/binflow/collection-calendar/warehouse-hours?state={state}&date={date}&warehouse={wid}'

    def data(self, date, start='06:30', scope='repeat'):
        page=self.client.get(self.link(date))
        self.assertEqual(page.status_code,200)
        values={k:re.search(f'name="{k}" value="([^"]+)"',page.text)[1] for k in ['monday','version','warehouse']}
        for i in range(5):
            values[f'open_{i}']=start
            values[f'close_{i}']='16:30'
        return dict(values,scope=scope,closed_5='yes',closed_6='yes')

    def calendar(self, date, state='QLD', view='week'):
        return self.client.get(f'/binflow/collection-calendar?date={date}&state={state}&view={view}').text

    def test_repeat_override_restore_and_reschedule(self):
        date='2026-12-09'
        second='2026-12-14'
        third='2026-12-21'
        self.assertIn('Warehouse hours',self.calendar(date))
        self.assertNotIn('data-depot-hours=',self.calendar(date))
        form=self.data(date)
        self.assertEqual(form['monday'],'2026-12-07')
        self.assertIn('06:30 – 16:30',self.post(self.link(date),form).text)
        self.assertEqual(self.post(self.link(date),form,follow=False).status_code,409)
        self.assertNotIn('06:30 – 16:30',self.calendar('2026-11-30'))
        self.assertNotIn('06:30 – 16:30',self.calendar(second,'NSW'))
        self.assertEqual(self.calendar(date).count('data-depot-hours="1"'),7)
        self.assertEqual(self.calendar(date).count('>Closed</a>'),2)
        self.post(self.link(second),self.data(second,'08:00','week'))
        self.assertIn('08:00 – 16:30',self.calendar(second))
        self.assertIn('06:30 – 16:30',self.calendar(third))
        self.post(self.link(third),self.data(third,'07:00'))
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')",(RESET_ID,'2026-10-26'))
        month=self.calendar(date,'','month')
        for start in ['06:30','07:00','08:00']:
            self.assertIn(start+' – 16:30',month)
        data=self.client.get('/binflow/schedule/calendar-data?state=QLD&first='+second+'&last='+second).json
        self.assertEqual(data['weeks'][0]['hours'][second][0]['label'],'08:00 – 16:30')
        self.post(self.link(second),dict(self.data(second),restore='yes'))
        self.assertIn('06:30 – 16:30',self.calendar(second))
        self.assertIn('07:00 – 16:30',self.calendar('2027-01-04'))
        self.assertFalse(self.rows('SELECT * FROM bf_schedule_weeks'))

    def test_invalid_times_warehouse_state_and_privilege(self):
        date='2026-12-07'
        form=self.data(date)
        for start in ('17:00','24:15','','07:65'):
            self.assertIn('Monday',self.post(self.link(date),dict(form,open_0=start)).text)
        self.assertEqual(self.post(self.link(date,'NSW'),form,follow=False).status_code,404)
        self.assertEqual(self.post(self.link(date,'QLD',3),form,follow=False).status_code,404)
        for role in ['manager','driver','warehouse']:
            uid=self.user(role,role=role if role!='warehouse' else '')
            if role=='warehouse':
                with self.connection() as conn:
                    conn.execute("UPDATE users SET extra_business_roles='warehouse' WHERE id=?",(uid,))
            self.as_user(uid)
            self.assertEqual(self.client.get(self.link(date)).status_code,403)
            self.assertEqual(self.post(self.link(date),form,follow=False).status_code,403)
        self.assertFalse(self.rows('SELECT * FROM bf_warehouse_hours'))
