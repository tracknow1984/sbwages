"""Driver feedback is private to the driver and operations. It never edits a booking."""
import hashlib
import json
from datetime import date

from flask import abort, g, request

from binflow_permissions import is_office, state_scope


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_driver_requests (
        id INTEGER PRIMARY KEY, driver_id INTEGER NOT NULL REFERENCES users(id),
        state TEXT NOT NULL, work_date TEXT NOT NULL, item_key TEXT NOT NULL,
        title TEXT NOT NULL, address TEXT NOT NULL, job_id INTEGER, transfer_id INTEGER,
        kind TEXT NOT NULL CHECK(kind IN ('move','contact')), comment TEXT NOT NULL,
        created_at TEXT NOT NULL, reviewed_at TEXT, reviewed_by INTEGER REFERENCES users(id),
        outcome TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS bf_driver_request_open
        ON bf_driver_requests(driver_id,work_date,item_key) WHERE reviewed_at IS NULL""")
    conn.execute("""CREATE INDEX IF NOT EXISTS bf_driver_request_inbox
        ON bf_driver_requests(reviewed_at,state,created_at)""")
    columns = {r[1] for r in conn.execute('PRAGMA table_info(bf_stop_exceptions)')}
    if 'reschedule_requested' not in columns:
        conn.execute('ALTER TABLE bf_stop_exceptions ADD COLUMN reschedule_requested INTEGER')
    if 'suggested_date' not in columns:
        conn.execute('ALTER TABLE bf_stop_exceptions ADD COLUMN suggested_date TEXT')


def item_key(item):
    # Separate the pickup and delivery legs even when they share one date.
    identity = [item['kind'],item.get('job_id'),item.get('id'),item.get('site_id'),
                item.get('transfer_id'),item.get('leg'),item.get('profile_id')]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def preview_actions(conn, user, chosen, today):
    from binflow_runs import run_data
    from binflow_workday import active_workday
    day = chosen['date']
    when = day.isoformat()
    responses = {r['item_key']:r for r in conn.execute("""SELECT * FROM bf_driver_requests
        WHERE driver_id=? AND work_date=? AND state=? ORDER BY id""",(user['id'],when,state_scope(user)))}
    active = active_workday(conn,user['id']) if day == today else None
    run = None
    if (active and active['work_date']==when and not active['route_closed_at'] and active['truck_id']
            and any(i.get('truck_id')==active['truck_id'] for i in chosen['stops'])):
        data = run_data(conn,active['truck_id'],when,user['id'],when)
        if (data['stage'] in ('load','ready','navigate','deliver','collect','handover')
                and data['run']['driver_id']==user['id'] and data['acceptance_ok'] and data['clock_ready']):
            run = data
    for item in chosen['stops']:
        key = item_key(item)
        item['feedback'] = responses.pop(key,None)
        if day >= today and not item.get('calendar_outcome'):
            item['request_key'] = key
            if run and item.get('truck_id')==active['truck_id'] and item.get('status')=='scheduled':
                item['can_change'] = True
    return run, list(responses.values())


def inbox(conn,state):
    changes = conn.execute("""SELECT q.*,trim(u.first_name||' '||u.last_name) AS driver_name,u.mobile,
            j.scheduled_date AS current_date_job,j.status AS job_status
        FROM bf_driver_requests q JOIN users u ON u.id=q.driver_id LEFT JOIN bf_jobs j ON j.id=q.job_id
        WHERE q.reviewed_at IS NULL AND (?='' OR q.state=?) ORDER BY q.created_at,q.id""",(state,state)).fetchall()
    # Never filter by the week on screen. Follow the replacement through approval.
    reschedules = conn.execute("""SELECT e.*,j.code,j.site_name,j.client_name,j.state,j.site_address,j.scheduled_date,
            o.code AS original_code,n.code AS new_code,n.scheduled_date AS new_date,n.approval_status,n.status AS new_status,
            n.schedule_live FROM bf_stop_exceptions e JOIN bf_jobs j ON j.id=e.job_id
            JOIN bf_jobs o ON o.id=e.original_id LEFT JOIN bf_jobs n ON n.id=e.replacement_id
        WHERE e.reschedule_requested=1 AND j.status='cancelled' AND (?='' OR j.state=?)
            AND (e.decision='pending' OR (e.decision='rescheduled' AND n.status!='cancelled'
                AND (n.approval_status!='approved' OR n.schedule_live=0)))
        ORDER BY e.reported_at,e.job_id""",(state,state)).fetchall()
    return dict(driver_changes=changes,reschedule_requests=reschedules)


def calendar_return():
    from binflow_collections import STATES, dated
    state = request.form.get('calendar_state','')
    view = request.form.get('calendar_view','week')
    values = dict(state=state if state in STATES else '', view='month' if view=='month' else 'week')
    try:
        values['date'] = dated(request.form.get('calendar_date','')).isoformat()
    except ValueError:
        pass
    return values


def register(app,db,access,success,failure,now):
    from binflow_driver_calendar import driver_only, local_date, week_data

    @app.post('/binflow/driver/calendar/request')
    @access
    def bf_driver_request():
        conn = db()
        driver_only(conn)
        state = state_scope(g.user)
        try:
            day = date.fromisoformat(request.form.get('date',''))
            if not 1900 <= day.year <= 2200:
                abort(400)
        except ValueError:
            abort(400)
        try:
            conn.execute('BEGIN IMMEDIATE')
            stamp = now()
            if day < local_date(stamp,state):
                raise ValueError('Choose today or a future assignment.')
            days,_ = week_data(conn,g.user,state,day)
            item = next((i for i in days[day.isoformat()]['stops']
                         if item_key(i)==request.form.get('item_key') and not i.get('calendar_outcome')),None)
            if not item:
                raise ValueError('This assignment has changed. Check your calendar again.')
            kind = request.form.get('kind')
            comment = request.form.get('comment','').strip()
            if kind not in ('move','contact') or not 1 <= len(comment) <= 1000:
                raise ValueError('Choose a request and enter a comment of up to 1,000 characters.')
            key = item_key(item)
            last = conn.execute("""SELECT id,reviewed_at FROM bf_driver_requests
                WHERE driver_id=? AND work_date=? AND item_key=? ORDER BY id DESC LIMIT 1""",
                (g.user['id'],day.isoformat(),key)).fetchone()
            if (last and not last['reviewed_at']) or request.form.get('previous','') != (str(last['id']) if last else ''):
                raise ValueError('The request has already been received. Review its current status.')
            title = ' · '.join(filter(None,[item.get('calendar_reference') or item.get('reference'),
                                           item.get('calendar_label') or item['title']]))
            conn.execute("""INSERT INTO bf_driver_requests
                (driver_id,state,work_date,item_key,title,address,job_id,transfer_id,kind,comment,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(g.user['id'],state,day.isoformat(),key,title,item.get('address') or '',
                    item.get('job_id'),item.get('transfer_id'),kind,comment,stamp))
            return success('Request sent to admin. Your schedule stays the same until dispatch updates it.',
                           'bf_driver_calendar',date=day.isoformat(),_anchor='item-'+key)
        except ValueError as error:
            return failure(error,'bf_driver_calendar',date=day.isoformat())

    @app.post('/binflow/collection-calendar/driver-requests/<int:request_id>/resolve')
    @access
    def bf_resolve_driver_request(request_id):
        if not is_office(g.user):
            abort(403)
        args = calendar_return()
        try:
            outcome = request.form.get('outcome','').strip()
            if not 1 <= len(outcome) <= 500:
                raise ValueError('Record the outcome for the driver before closing this request.')
            changed = db().execute("""UPDATE bf_driver_requests SET reviewed_by=?,reviewed_at=?,outcome=?
                WHERE id=? AND reviewed_at IS NULL""",(g.user['id'],now(),outcome,request_id))
            if not changed.rowcount:
                raise ValueError('This request is no longer open.')
            return success('Driver request closed.','bf_collection_calendar',_anchor='driver-requests',**args)
        except ValueError as error:
            return failure(error,'bf_collection_calendar',**args)
