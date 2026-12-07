"""Isolated local calendar fixture. No live client, job or bin data is loaded."""
import sys
from pathlib import Path
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from test_binflow_calendar_edit import CalendarEditTests
from binflow_route_calendar import RESET_ID

if __name__ == '__main__':
    fixture = CalendarEditTests()
    fixture.setUp()
    try:
        driver = fixture.user()
        plan = fixture.visit_plan()
        plan['days'][0]['items'].append(dict(id='beta', kind='visit', profile_id=2, time='08:00', notes='Rear loading bay'))
        plan['days'][2]['items'] = [dict(id='baling', kind='baling', time='06:30', notes='Prepare empty bins')]
        fixture.save(plan, action='approve', driver=driver)
        second = fixture.plan(week='2026-11-02')['plan']
        for day in second['days']: day['items'] = []
        second['days'][4]['items'] = [dict(id='second-baling', kind='baling', time='06:30', notes='')]
        fixture.save(second, action='approve', driver=driver, week='2026-11-02')
        fixture.job(deliver=[1],legacy=False)
        fixture.job(deliver=[2],site=4,legacy=False)
        draft = fixture.plan(week='2026-11-09')['plan']
        for day in draft['days']: day['items'] = []
        draft['days'][0]['items'] = [dict(id=f'job-{n}',kind='job',job_id=n,time='',notes='') for n in (1,2)]
        assert fixture.save(draft,week='2026-11-09').status_code == 200
        target = fixture.plan(week='2026-11-16')['plan']
        for day in target['days']: day['items'] = []
        target['days'][1]['items'] = [dict(id='waiting',kind='visit',profile_id=2,time='',notes='Existing visit')]
        assert fixture.save(target,week='2026-11-16').status_code == 200
        with fixture.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','2026-10-23')", (RESET_ID,'2026-10-26'))
        # Mixed-size partial rollout in the NSW week, without serial reservations.
        fixture.post('/binflow/locations/5/requirements',dict(version=0,quantity_1=8,quantity_2=0,quantity_3=4))
        fixture.post('/binflow/pickups/new',dict(purpose='empty_delivery',request_key='nsw-calendar-example-20261207',
                     site_id=5,warehouse_id=2,scheduled_date='2026-12-07',rollout_qty_1=3,rollout_qty_3=2))
        assert len(fixture.rows('SELECT * FROM bf_rollout_slots')) == 5
        fixture.app.run(host='127.0.0.1', port=5093, debug=False)
    finally:
        fixture.tearDown()
