"""State-local shared rigid availability for BinFlow office calendars."""
from collections import defaultdict
from datetime import date, timedelta
import sqlite3
from flask import abort, flash, g, redirect, request, url_for


def migrate(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS bf_rigid_regions(state TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
    INSERT OR IGNORE INTO bf_rigid_regions VALUES('QLD',1);
    CREATE VIEW IF NOT EXISTS bf_rigid_loads AS
      WITH local AS (
        SELECT b.id,b.pickup_date,b.delivery_date,b.locked_at,b.pickup_time,b.rigid_hours_units,
        CASE b.origin WHEN 'BNE' THEN 'QLD' WHEN 'SYD' THEN 'NSW' WHEN 'MEL' THEN 'VIC' WHEN 'ADL' THEN 'SA' ELSE b.origin END AS region,
        CASE b.destination WHEN 'BNE' THEN 'QLD' WHEN 'SYD' THEN 'NSW' WHEN 'MEL' THEN 'VIC' WHEN 'ADL' THEN 'SA' ELSE b.destination END AS dest,
        CASE WHEN time(b.pickup_time) IS NOT NULL
          THEN 60*CAST(substr(b.pickup_time,1,2) AS INTEGER)+CAST(substr(b.pickup_time,4,2) AS INTEGER) END AS start_min
        FROM bf_interstate_bookings b
        LEFT JOIN bf_load_dispatches d ON d.id=(SELECT MAX(x.id) FROM bf_load_dispatches x WHERE x.booking_id=b.id)
        WHERE b.portal='binflow' AND b.vehicle='RIGID' AND b.cancelled_at IS NULL AND b.locked_at IS NOT NULL
        AND NOT (COALESCE(d.target,'') LIKE 'supplier:%' AND COALESCE(d.event,'') IN ('Assigned','Updated','Reassigned')
          AND COALESCE(d.decision,'')!='denied'))
      SELECT l.*,unixepoch(l.pickup_date)/60+start_min AS lo,
        unixepoch(l.pickup_date)/60+start_min+MAX(1,CAST((COALESCE(l.rigid_hours_units,0)*60+99)/100 AS INTEGER)) AS hi
      FROM local l JOIN bf_rigid_regions r ON r.state=l.region AND r.enabled=1 WHERE l.region=l.dest;
    CREATE VIEW IF NOT EXISTS bf_rigid_stops AS
      SELECT j.state AS region,j.scheduled_date AS day,j.scheduled_time AS arrival,j.id AS job,NULL AS week_id,
          j.approval_status='approved' AND j.schedule_live=1 AS confirmed
      FROM bf_jobs j JOIN bf_rigid_regions r ON r.state=j.state AND r.enabled=1
      WHERE j.status!='cancelled' AND j.approval_status!='rejected' AND j.schedule_live=1
      AND NOT EXISTS (SELECT 1 FROM bf_live_cycle x WHERE x.client_id=j.pod_client_id)
      UNION ALL
      SELECT w.state,json_extract(d.value,'$.date'),json_extract(i.value,'$.time'),NULL,w.id,w.status='published'
      FROM bf_schedule_weeks w JOIN bf_rigid_regions r ON r.state=w.state AND r.enabled=1,
      json_each(w.plan_json,'$.days') d,json_each(d.value,'$.items') i
      LEFT JOIN bf_jobs j ON j.id=json_extract(i.value,'$.job_id')
      WHERE (json_extract(i.value,'$.kind')='visit' AND NOT EXISTS (
          SELECT 1 FROM bf_jobs a WHERE a.state=w.state AND a.scheduled_date=json_extract(d.value,'$.date')
          AND a.site_id=json_extract(i.value,'$.site_id') AND a.schedule_live=1 AND a.schedule_week_id IS NULL
          AND a.approval_status!='rejected' AND a.status!='cancelled' AND time(a.scheduled_time) IS NOT NULL)) OR
        (json_extract(i.value,'$.kind')='job' AND j.schedule_live=0 AND j.status!='cancelled'
         AND j.approval_status!='rejected' AND NOT EXISTS (SELECT 1 FROM bf_live_cycle x WHERE x.client_id=j.pod_client_id));
    """)
    conn.executescript("""
    CREATE VIEW IF NOT EXISTS bf_rigid_runs AS
      SELECT s.*,CASE WHEN time(arrival) IS NOT NULL THEN unixepoch(s.day||' '||arrival)/60 END AS lo
      FROM bf_rigid_stops s;
    CREATE VIEW IF NOT EXISTS bf_rigid_overlap AS
      SELECT l.id AS booking,r.* FROM bf_rigid_runs r JOIN bf_rigid_loads l
       ON l.region=r.region AND l.lo<=r.lo AND r.lo<l.hi;
    """)
    # Transactional guards also cover calendar drag/drop and simultaneous requests.
    def guard(name, table, action, condition, query, message):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS bf_rigid_{name}
          AFTER {action} ON {table} WHEN ({condition}) AND EXISTS ({query})
          BEGIN SELECT RAISE(ABORT,'Shared rigid: {message}'); END""")
    for suffix,action,when in [
        ('new','INSERT','1'),
        ('change','UPDATE OF vehicle,origin,destination,pickup_date,delivery_date,pickup_time,rigid_hours_units,locked_at,cancelled_at,portal',
        """NEW.pickup_date IS NOT OLD.pickup_date OR NEW.delivery_date IS NOT OLD.delivery_date OR
        NEW.vehicle IS NOT OLD.vehicle OR NEW.origin IS NOT OLD.origin OR NEW.destination IS NOT OLD.destination OR
        NEW.pickup_time IS NOT OLD.pickup_time OR NEW.rigid_hours_units IS NOT OLD.rigid_hours_units OR
        NEW.portal IS NOT OLD.portal OR (OLD.cancelled_at IS NOT NULL AND NEW.cancelled_at IS NULL) OR
        (OLD.locked_at IS NULL AND NEW.locked_at IS NOT NULL)""")]:
        guard('transfer_'+suffix,'bf_interstate_bookings',action,when,
              'SELECT 1 FROM bf_rigid_overlap WHERE booking=NEW.id',
              'Bin collections already use this time. Choose a different time or date.')
        guard('local_'+suffix,'bf_interstate_bookings',action,when,
              """SELECT 1 FROM bf_rigid_loads a JOIN bf_rigid_loads b
                 ON a.region=b.region AND a.id!=b.id AND a.lo<b.hi AND b.lo<a.hi WHERE a.id=NEW.id""",
              'Another local transfer already uses this time.')
    for suffix,action,when in [
        ('new','INSERT','1'),
        ('change','UPDATE OF scheduled_date,scheduled_time,state,status,approval_status,schedule_live',
         """NEW.scheduled_time IS NOT OLD.scheduled_time OR NEW.scheduled_date IS NOT OLD.scheduled_date OR NEW.state IS NOT OLD.state OR
         (OLD.status='cancelled' AND NEW.status!='cancelled') OR NEW.schedule_live>OLD.schedule_live OR
         (NEW.approval_status='approved' AND OLD.approval_status!='approved')""")]:
        guard('job_'+suffix,'bf_jobs',action,when,
              'SELECT 1 FROM bf_rigid_overlap WHERE job=NEW.id',
              'Local transport already uses this collection slot. Change the arrival time or date.')
    for suffix,action in [('new','INSERT'),('change','UPDATE OF plan_json,status,state')]:
        guard('week_'+suffix,'bf_schedule_weeks',action,'1',
              'SELECT 1 FROM bf_rigid_overlap WHERE week_id=NEW.id',
              'A planned collection overlaps local transport. Change the arrival time or date.')
    guard('assignment','bf_load_dispatches','INSERT',
          "NEW.target LIKE 'driver:%' AND NEW.event IN ('Assigned','Updated','Reassigned')",
          """SELECT 1 FROM bf_rigid_overlap WHERE booking=NEW.booking_id UNION ALL
             SELECT 1 FROM bf_rigid_loads a JOIN bf_rigid_loads b ON a.region=b.region
             AND a.id!=b.id AND a.lo<b.hi AND b.lo<a.hi WHERE a.id=NEW.booking_id""",
          'This driver assignment overlaps other shared truck work.')
    conn.commit()


def clock(minutes):
    return f'{minutes//60:02d}:{minutes%60:02d}'



def calendar(conn, first, last, selected, collections):
    regions=[r[0] for r in conn.execute('SELECT state FROM bf_rigid_regions WHERE enabled=1 ORDER BY state')]
    blocks=defaultdict(list)
    epoch=date(1970,1,1)
    low=(date.fromisoformat(first)-epoch).days*1440
    high=(date.fromisoformat(last)-epoch).days*1440+1440
    for region in regions:
        if selected and selected!=region:
            continue
        loads=conn.execute("""SELECT * FROM bf_rigid_loads WHERE region=? AND
            ((lo<? AND hi>?) OR (lo IS NULL AND pickup_date BETWEEN ? AND ?)) ORDER BY pickup_date,lo,id""",
            (region,high,low,first,last)).fetchall()
        runs=conn.execute("""SELECT day,lo,MAX(confirmed) AS confirmed FROM bf_rigid_runs
            WHERE region=? AND day BETWEEN ? AND ? GROUP BY day,lo ORDER BY day,lo""",(region,first,last)).fetchall()
        def clash(load,run):
            return load['lo'] is not None and run['lo'] is not None and load['lo']<=run['lo']<load['hi']
        if not collections:
            # Recurring visits can appear before the first weekly plan is saved.
            from binflow_route_calendar import view_data, enabled
            if enabled(conn):
                events=view_data(conn,date.fromisoformat(first),date.fromisoformat(last),region)['calendar_events']
                for day,entries in events.items():
                    if any(stop.get('kind')!='baling' and not stop.get('job_id') and not stop.get('time')
                           for entry in entries for stop in entry['day']['calendar_stops']) and not any(
                            run['day']==day and run['lo'] is None for run in runs):
                        blocks[day].append(dict(region=region,detail='Bin collections',hours='',pending=True,overlap=False))
            for run in runs:
                blocks[run['day']].append(dict(region=region,detail='Bin collections',
                    hours=clock(run['lo']%1440) if run['lo'] is not None else '',
                    pending=not run['confirmed'],overlap=any(clash(load,run) for load in loads)))
            continue
        for load in loads:
            item=dict(region=region,detail=f"Local rigid · IT-{load['id']:06d}",pending=False)
            if load['lo'] is None:
                blocks[load['pickup_date']].append(dict(item,hours='',overlap=False))
                continue
            begin=max(low,load['lo'])
            finish=min(high,load['hi'])
            while begin<finish:
                midnight=begin//1440*1440
                end=min(midnight+1440,finish)
                day=(epoch+timedelta(days=midnight//1440)).isoformat()
                label=clock(begin-midnight)
                if load['rigid_hours_units']:
                    label+='–'+clock(end-midnight)
                blocks[day].append(dict(item,hours=label,overlap=any(
                    run['day']==day and clash(load,run) for run in runs)))
                begin=end
    return dict(rigid_blocks=dict(blocks),rigid_regions=regions,rigid_collections=collections)

def register(app,db,require,now):
    from binflow_collections import STATES
    @app.post('/binflow/shared-rigid')
    @require('binflow_office')
    def bf_shared_rigid():
        state=request.form.get('region','')
        if state not in STATES:
            abort(400)
        try:
            day=date.fromisoformat(request.form.get('day','')).isoformat()
        except ValueError:
            abort(400)
        conn=db()
        try:
            conn.execute('BEGIN IMMEDIATE')
            if g.user['role']!='admin':
                abort(403)
            if request.form.get('enable') not in ('0','1'):
                abort(400)
            enabled=int(request.form['enable'])
            conn.execute('INSERT OR REPLACE INTO bf_rigid_regions VALUES(?,?)',(state,enabled))
            conn.commit()
            flash(state+' shared rigid '+('enabled.' if enabled else 'disabled.'),'success')
        except (ValueError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            flash(str(exc),'error')
        return redirect(url_for('bf_collection_calendar',view='week',state=state,date=day),code=303)

    @app.errorhandler(sqlite3.IntegrityError)
    def rigid_error(exc):
        if not str(exc).startswith('Shared rigid:'):
            raise exc
        db().rollback()
        return str(exc),409,{'Content-Type':'text/plain; charset=utf-8'}

