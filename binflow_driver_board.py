"""Office view of driver presence, run steps and completed client stops."""
import hashlib
import secrets
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import abort, current_app, g, render_template, request, session

from binflow_permissions import workspaces
from binflow_runs import run_data
from binflow_tracking import tracking_snapshot

STAGES = {
    'truck_balance': 'Confirming bins already on truck',
    'load': 'Loading truck at depot', 'ready': 'Loaded · confirming manifest',
    'navigate': 'En route to client', 'deliver': 'Unloading bins at client',
    'collect': 'Loading collected bins at client', 'handover': 'Client handover',
    'navigate_depot': 'En route to depot', 'return': 'Unloading truck at depot',
    'return_empty': 'Unloading unused bins at depot', 'arrive': 'Confirming depot return',
    'acceptance': 'Reviewing schedule', 'prestart': 'Vehicle prestart', 'hold': 'Vehicle on hold',
    'break': 'On break', 'weighing': 'Warehouse weigh-in', 'signoff': 'POD sign-off',
    'done': 'Jobs finished', 'finished': 'Shift finished', 'empty': 'No scheduled stops',
    'office_closed':'State day closed by admin',
    'assigned': 'Awaiting assignment', 'planned': 'Run scheduled', 'startday': 'Shift not started',
}


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_driver_sessions (
        session_key TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        auth_version INTEGER NOT NULL, last_seen INTEGER NOT NULL, ended INTEGER)""")
    conn.execute('CREATE INDEX IF NOT EXISTS bf_driver_sessions_user ON bf_driver_sessions(user_id,last_seen)')


def presence(conn, user, logout=False):
    if not user or g.get('bf_demo_token') or session.get('live_test_driver') or session.get('testdriver_version'):
        return
    if 'driver' not in workspaces(user) and not conn.execute(
        'SELECT 1 FROM bf_workdays WHERE user_id=? AND finished_at IS NULL', (user['id'],)
    ).fetchone():
        return
    if not session.get('csrf'):
        session['csrf'] = secrets.token_urlsafe(32)
    key = hashlib.sha256(session['csrf'].encode()).hexdigest()
    epoch = int(time.time())
    if logout:
        conn.execute('UPDATE bf_driver_sessions SET ended=? WHERE session_key=? AND user_id=?', (epoch,key,user['id']))
    else:
        conn.execute("""INSERT INTO bf_driver_sessions VALUES(?,?,?,?,NULL)
            ON CONFLICT(session_key) DO UPDATE SET last_seen=excluded.last_seen
            WHERE bf_driver_sessions.ended IS NULL AND bf_driver_sessions.last_seen<=excluded.last_seen-10""",
            (key,user['id'],user['auth_version'],epoch))


def board(conn, stamp, state=''):
    day = stamp[:10]
    epoch = int(time.time())
    cutoff = epoch - int(current_app.permanent_session_lifetime.total_seconds())
    sessions = {r['user_id']:r for r in conn.execute("""SELECT s.user_id,MAX(COALESCE(s.ended,s.last_seen)) AS contact,
        MAX(CASE WHEN s.ended IS NULL AND s.auth_version=u.auth_version AND s.last_seen>? THEN s.last_seen END) AS active
        FROM bf_driver_sessions s JOIN users u ON u.id=s.user_id GROUP BY s.user_id""",(cutoff,))}
    days = {r['user_id']:r for r in conn.execute("""SELECT w.*,t.name AS truck_name,
        EXISTS(SELECT 1 FROM bf_rest_breaks b WHERE b.workday_id=w.id AND b.finished_at IS NULL) AS resting FROM bf_workdays w
        LEFT JOIN bf_trucks t ON t.id=w.truck_id WHERE w.work_date=? OR w.finished_at IS NULL
        ORDER BY w.work_date""",(day,))}
    jobs = defaultdict(list)
    for row in conn.execute("""SELECT COALESCE(j.driver_id,
        CASE WHEN j.status='cancelled' THEN (SELECT h.user_id FROM bf_allocation_history h
            WHERE h.job_id=j.id AND h.action='Driver cancellation awaiting review' ORDER BY h.id DESC LIMIT 1)
        ELSE COALESCE(r.driver_id,w.user_id) END) AS uid,
        j.state,j.status,j.truck_id,t.name AS truck_name FROM bf_jobs j
        LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=j.scheduled_date
        LEFT JOIN bf_workdays w ON w.truck_id=j.truck_id AND w.work_date=j.scheduled_date
        LEFT JOIN bf_trucks t ON t.id=j.truck_id
        WHERE j.scheduled_date=? AND (j.status='cancelled' OR (j.schedule_live=1 AND j.approval_status='approved'))
        AND NOT EXISTS(SELECT 1 FROM bf_stop_exceptions e WHERE e.job_id=j.id AND e.original_id!=j.id)
        AND (?='' OR j.state=?) ORDER BY j.run_order,j.id""",(day,state,state)):
        jobs[row['uid']].append(row)
    gps = {u['truck_id']:u for u in tracking_snapshot(conn,epoch=epoch)['units'] if u['fresh']}
    rows = []
    for user in conn.execute("""SELECT id,first_name,last_name,role,business_role,extra_business_roles,working_state
        FROM users WHERE status='active' AND id NOT IN (SELECT driver_id FROM bf_live_cycle)
        ORDER BY first_name,last_name,id"""):
        uid = user['id']
        shift, assigned = days.get(uid), jobs[uid]
        if not shift and not assigned and 'driver' not in workspaces(user): continue
        area = (shift and shift['state']) or (assigned and assigned[0]['state']) or user['working_state']
        if state and area != state and not assigned: continue
        active_shift = shift and (not state or area==state)
        signal = sessions.get(uid)
        active = signal['active'] if signal else None
        live = active is not None and epoch-active <= 90
        session_label = ('Live · signed in' if live else 'Signed in · no recent contact' if active else
                         'Signed out / expired' if signal else 'No session reported')
        truck = ', '.join(dict.fromkeys(j['truck_name'] for j in assigned if j['truck_name']))
        activity, place, motion = 'Shift not started', '', ''
        if active_shift:
            truck = shift['truck_name'] or truck
            if shift['finished_at']: activity = 'Shift finished'
            elif shift['resting'] or (shift['break_started_at'] and not shift['break_finished_at']): activity = 'On break'
            elif not shift['truck_id']: activity = 'Selecting truck' if shift['overview_accepted_at'] else 'Reviewing driver day'
            else:
                local_day = datetime.fromisoformat(stamp).astimezone(ZoneInfo(shift['timezone'])).date().isoformat()
                data = run_data(conn,shift['truck_id'],shift['work_date'],uid,local_day)
                stage = data['stage']
                activity = STAGES[stage]
                if stage in ('navigate','deliver','collect','handover') and data['current']:
                    place = data['current']['site_name']
                elif stage=='load' and data['loading_job']: place = data['loading_job']['warehouse_name']
                elif stage in ('navigate_depot','return','return_empty','arrive') and data['depot']: place = data['depot']['name']
                unit = gps.get(shift['truck_id'])
                if unit and unit['status'] in ('moving','stopped'):
                    motion = 'GPS moving' if unit['status']=='moving' else 'GPS stationary'
        waiting = sum(j['status']=='scheduled' and j['truck_id'] is None for j in assigned)
        if waiting and (not shift or shift['work_date']==day):
            if activity == STAGES['empty']:
                activity = 'Awaiting truck allocation'
            detail = f"{waiting} approved stop{'s' if waiting != 1 else ''} without a truck"
            place = ' · '.join(filter(None,(place,detail)))
        rows.append(dict(user_id=uid,can_reset='driver' in workspaces(user),
            name=(user['first_name']+' '+user['last_name']).strip(),state=state or area,truck=truck,
            activity=activity,place=place,motion=motion,live=live,session=session_label,
            seen=datetime.fromtimestamp(signal['active'] or signal['contact'],ZoneInfo('Australia/Brisbane')).strftime('%d %b %H:%M') if signal else '',
            done=sum(j['status'] in ('collected','received','complete') for j in assigned),
            cancelled=sum(j['status']=='cancelled' for j in assigned),total=len(assigned)))
    from binflow_arrivals import recent
    return dict(rows=rows, date=day, arrivals=recent(conn,day,state))


def register(app, db, require, now):
    @app.post('/binflow/driver/presence')
    def bf_driver_presence():
        if not g.user: abort(401)
        presence(db(), g.user)
        db().commit()
        return '',204

    @app.get('/binflow/dispatch/driver-status')
    @require('binflow_office')
    def bf_driver_board():
        from binflow_tracking import STATES
        state = request.args.get('state','')
        if state and state not in STATES: abort(400)
        return render_template('binflow/driver_board_rows.html',driver_board=board(db(),now(),state)),200,{'Cache-Control':'private, no-store'}
