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
        week=self.calendar(date)
        self.assertEqual(week.count('>Closed</a>'),2)
        self.assertEqual(week.count('WAREHOUSE OPEN QLD'),5)
        self.assertRegex(week,r'WAREHOUSE OPEN QLD</strong><br>\s*<a [^>]*>06:30 – 16:30</a>')
        self.post(self.link(second),self.data(second,'08:00','week'))
        self.assertIn('08:00 – 16:30',self.calendar(second))
        self.assertIn('06:30 – 16:30',self.calendar(third))
        self.post(self.link(third),self.data(third,'07:00'))
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','now')",(RESET_ID,'2026-10-26'))
        month=self.calendar(date,'','month')
        self.assertIn('WAREHOUSE OPEN QLD',month)
        for start in ['06:30','07:00','08:00']:
            self.assertIn(start+' – 16:30',month)
        data=self.client.get('/binflow/schedule/calendar-data?state=QLD&first='+second+'&last='+second).json
        hours=data['weeks'][0]['hours']
        self.assertEqual(hours[second][0]['heading'],'WAREHOUSE OPEN QLD')
        self.assertEqual(hours[second][0]['label'],'08:00 – 16:30')
        self.assertIsNone(hours['2026-12-19'][0]['heading'])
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

    def test_national_view_switch_and_depot_target(self):
        self.post('/binflow/setup',dict(action='warehouse',name='VIC warehouse',state='VIC',address='3 Depot Road'))
        path='/binflow/collection-calendar/warehouse-hours'
        query='&date=2026-12-08&view=week'
        national=self.client.get(path+'?state='+query).text
        self.assertIn('Choose a state or warehouse',national)
        self.assertNotIn('Save warehouse hours',national)
        for region,wid in [('VIC',6),('QLD',1),('NSW',2)]:
            page=self.client.get(path+'?state='+region+query).text
            self.assertIn(f'<h2>{region} warehouse · {region}</h2>',page)
            self.assertIn(f'name="warehouse" value="{wid}"',page)
            for state in ('QLD','VIC','NSW'):
                self.assertIn(f'>{state}</a>',page)
        # A calendar day link in the national view still targets the clicked warehouse.
        url=path+'?warehouse=1&state='+query
        form=self.data('2026-12-08')
        result=self.post(url,form,follow=False)
        self.assertIn('state=QLD',result.location)
        self.assertNotIn('06:30 – 16:30',self.calendar('2026-12-08','NSW'))
        self.assertEqual(self.post(self.link('2026-12-08','NSW',2),form,follow=False).status_code,409)

    def test_cancel_single_day_week_repeat_and_restore(self):
        first,second,third,later='2026-12-07','2026-12-14','2026-12-21','2026-12-28'
        self.post(self.link(first),self.data(first))
        self.post(self.link(later),self.data(later,'08:00','week'))
        single=dict(self.data(second,scope='week'),open_0='',close_0='')
        self.post(self.link(second),single)
        self.assertEqual(self.calendar(second).count('data-depot-hours="1"'),6)
        self.assertEqual(self.calendar(second).count('>Closed</a>'),2)
        stale=dict(self.data(second),cancel='week')
        self.post(self.link(second),stale)
        self.assertEqual(self.post(self.link(second),stale,follow=False).status_code,409)
        self.assertNotIn('data-depot-hours=',self.calendar(second))
        self.assertIn('06:30 – 16:30',self.calendar(third))
        self.post(self.link(second),dict(self.data(second),restore='yes'))
        self.assertIn('06:30 – 16:30',self.calendar(second))
        self.post(self.link(third),dict(self.data(third),cancel='repeat'))
        self.assertNotIn('data-depot-hours=',self.calendar(third))
        self.assertIn('08:00 – 16:30',self.calendar(later))
        self.assertNotIn('data-depot-hours=',self.calendar('2027-01-04'))
        self.post(self.link(later),dict(self.data(later),cancel='week'))
        self.assertNotIn('data-depot-hours=',self.calendar(later))
        self.assertIn('06:30 – 16:30',self.calendar(first))

    def test_reset_nsw_once_and_keep_new_hours_and_prior_weeks(self):
        from binflow_warehouse_hours import reset_nsw_december_2026
        import json
        self.post('/binflow/setup',dict(action='warehouse',name='VIC warehouse',state='VIC',address='3 Depot Road'))
        self.post('/binflow/setup',dict(action='warehouse',name='Other NSW warehouse',state='NSW',address='4 Depot Road'))
        with self.connection() as conn:
            conn.execute("DELETE FROM bf_portal_migrations WHERE id='nsw-warehouse-hours-fresh-start-20261207'")
            for wid in [1,2,6,7]:
                for monday,scope in [('2026-11-30','repeat'),('2026-12-07','week'),('2026-12-14','repeat'),('2027-01-04','week')]:
                    conn.execute("""INSERT INTO bf_warehouse_hours(warehouse_id,monday,scope,hours,updated_by,updated_at)
                        VALUES(?,?,?,?,1,'before')""",(wid,monday,scope,json.dumps([['06:30','15:30']]*7)))
        url=self.link('2026-12-08','NSW',2)
        def nsw_data():
            page=self.client.get(url).text
            return {k:re.search(f'name="{k}" value="([^"]+)"',page)[1] for k in ['monday','version','warehouse']}
        old=nsw_data()
        with self.connection() as conn:
            stats=reset_nsw_december_2026(conn,'reset')
            self.assertEqual(stats,dict(warehouses=2,revisions_ended=8,remaining=0))
        self.assertIn('06:30 – 15:30',self.calendar('2026-11-30','NSW'))
        for day in ['2026-12-07','2026-12-14','2027-01-04','2027-02-01']:
            self.assertNotIn('data-depot-hours=',self.calendar(day,'NSW'))
            for region in ('QLD','VIC'):
                page=self.calendar(day,region)
                self.assertIn('WAREHOUSE OPEN '+region,page)
                self.assertIn('06:30 – 15:30',page)
        self.assertEqual(self.post(url,dict(old,scope='week',closed_2='yes'),follow=False).status_code,409)
        self.post(url,dict(nsw_data(),scope='repeat',open_0='08:15',close_0='16:45'))
        with self.connection() as conn:
            self.assertIsNone(reset_nsw_december_2026(conn,'restart'))
        self.assertIn('08:15 – 16:45',self.calendar('2027-01-04','NSW'))
        self.assertEqual(len(self.rows('SELECT * FROM bf_warehouse_hours')),17)
