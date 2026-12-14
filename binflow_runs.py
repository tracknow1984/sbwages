"""Guided daily truck runs. All custody mutations are gated on the server."""
import json
import re
import secrets
import binflow_offline_scans as device_scans
from collections import Counter
from datetime import date
from urllib.parse import urlparse

from flask import abort, flash, g, jsonify, redirect, request, url_for

from prestart_config import VEHICLE_CHECKS, TRUCK_CHECKS, DECLARATION
from prestart_media import signature_png, truck_inspection
import binflow_rollout_stock as rollout
from binflow_rest_breaks import active as on_rest_break
from binflow_requirements import load_plan
from binflow_approvals import ensure_approved
from binflow_acceptance import acceptance_ok, manifest, schedule_changed
from binflow_handover import weight_progress
from binflow_workday import run_workday, driver_today
from binflow_permissions import can_view_job, is_office, require_state, run_operating_state, selected_state, eligible_driver

CHECKS = VEHICLE_CHECKS
RUN_JOB_SCOPE = """j.truck_id=? AND j.scheduled_date=? AND j.schedule_live=1
    AND j.approval_status='approved' AND j.status!='cancelled'"""


def migrate_runs(conn):
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS bf_runs (
        truck_id INTEGER NOT NULL REFERENCES bf_trucks(id), run_date TEXT NOT NULL,
        driver_id INTEGER REFERENCES users(id), departed_at TEXT, returned_at TEXT,
        PRIMARY KEY(truck_id,run_date));
    CREATE TABLE IF NOT EXISTS bf_run_inspections (
        id INTEGER PRIMARY KEY, truck_id INTEGER NOT NULL REFERENCES bf_trucks(id),
        inspection_date TEXT NOT NULL, driver_id INTEGER NOT NULL REFERENCES users(id),
        prestart_id INTEGER NOT NULL UNIQUE REFERENCES prestarts(id), passed INTEGER NOT NULL,
        resolved_at TEXT, resolved_by TEXT, resolution TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS bf_inspection_day ON bf_run_inspections(truck_id,inspection_date,driver_id);
    ''')
    columns = {r['name'] for r in conn.execute('PRAGMA table_info(bf_jobs)')}
    for name, definition in [('run_order', 'INTEGER NOT NULL DEFAULT 0'), ('scheduled_time', "TEXT NOT NULL DEFAULT ''")]:
        if name not in columns:
            conn.execute(f'ALTER TABLE bf_jobs ADD COLUMN {name} {definition}')


def valid_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError()
        return value
    except (TypeError, ValueError):
        raise ValueError('Choose a valid run date.') from None


def run_jobs(conn, truck_id, run_date):
    return conn.execute(f"""SELECT j.*,p.driver_instructions AS site_driver_instructions FROM bf_jobs j
                        LEFT JOIN bf_client_site_profiles p ON p.location_id=j.site_id
                        WHERE {RUN_JOB_SCOPE} ORDER BY j.run_order,j.id""",
                        (truck_id, run_date)).fetchall()


def run_data(conn, truck_id, run_date, driver_id, today):
    truck = conn.execute('SELECT * FROM bf_trucks WHERE id=?', (truck_id,)).fetchone()
    if not truck:
        abort(404)
    jobs = run_jobs(conn, truck_id, run_date)
    run = conn.execute('SELECT * FROM bf_runs WHERE truck_id=? AND run_date=?', (truck_id, run_date)).fetchone()
    run = dict(run) if run else dict(truck_id=truck_id, run_date=run_date, driver_id=None, departed_at=None, returned_at=None,
        acceptance_required=1,accepted_at=None,accepted_by=None,accepted_name='',accepted_manifest='')
    accepted=acceptance_ok(conn,run,truck_id,run_date)
    workday=run_workday(conn,driver_id,truck_id,run_date)
    person=conn.execute('SELECT role FROM users WHERE id=?',(driver_id,)).fetchone()
    clock_required=bool(person and person['role']=='employee' and run.get('clock_required',1))
    clock_ready=bool((workday and not workday['finished_at']) or (not clock_required and not workday))
    rows = conn.execute(f'''SELECT i.*,b.size_id,j.client_name,j.site_name,j.warehouse_name,j.warehouse_id,j.site_id
        FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id JOIN bf_bins b ON b.id=i.bin_id
        WHERE {RUN_JOB_SCOPE}
        ORDER BY j.run_order,j.id,i.direction,i.bin_code''', (truck_id, run_date)).fetchall()
    loads = rollout.pool(conn,truck_id,run_date)
    rows = list(rows) + rollout.pending_rows(conn,truck_id,run_date,loads)
    from binflow_stop_exceptions import unused_rows
    unused = unused_rows(conn,truck_id,run_date)
    cancelled_run = conn.execute("""SELECT j.warehouse_id FROM bf_jobs j JOIN bf_stop_exceptions e ON e.job_id=j.id
        WHERE j.truck_id=? AND j.scheduled_date=? ORDER BY j.run_order DESC LIMIT 1""",(truck_id,run_date)).fetchone()
    current = next((j for j in jobs if j['status']=='scheduled'), None)
    hold = conn.execute('''SELECT i.*,p.checks_json,p.notes,p.employee_name,p.submitted_at FROM bf_run_inspections i
        JOIN prestarts p ON p.id=i.prestart_id WHERE i.truck_id=? AND i.passed=0 AND i.resolved_at IS NULL
        ORDER BY i.id DESC LIMIT 1''', (truck_id,)).fetchone()
    passed = conn.execute('''SELECT i.* FROM bf_run_inspections i WHERE truck_id=? AND inspection_date=? AND driver_id=?
        AND passed=1 AND id>COALESCE((SELECT MAX(id) FROM bf_run_inspections WHERE truck_id=? AND passed=0),0)
        ORDER BY id DESC LIMIT 1''', (truck_id,today,driver_id,truck_id)).fetchone()
    simple_flow = bool(workday and workday['flow_version']==2)
    waiting = [r for r in rows if r['direction']=='deliver' and not r['loaded_at'] and not r['delivered_at']]
    returns = [r for r in rows if r['direction']=='collect' and not r['returned_at']]
    loading_job = next((j for j in jobs if waiting and j['id']==waiting[0]['job_id']), None)
    if not current:
        unused = list(unused) + [dict(r, rollout_load=True, client_name='Unused rollout empty',
            site_name='', material_name=None) for r in loads]
    outstanding = returns + unused
    depot_id = outstanding[0]['warehouse_id'] if outstanding else (jobs[-1]['warehouse_id'] if jobs else cancelled_run['warehouse_id'] if cancelled_run else None)
    if simple_flow and outstanding:
        arrived_ids={r[0] for r in conn.execute('SELECT warehouse_id FROM bf_run_depot_arrivals WHERE truck_id=? AND run_date=?',(truck_id,run_date))}
        depot_id=next((r['warehouse_id'] for r in outstanding if r['warehouse_id'] in arrived_ids),depot_id)
    depot = conn.execute('SELECT * FROM bf_locations WHERE id=?',(depot_id,)).fetchone() if depot_id else None
    depot_arrived = bool(depot and conn.execute('SELECT 1 FROM bf_run_depot_arrivals WHERE truck_id=? AND run_date=? AND warehouse_id=?',
                                              (truck_id,run_date,depot_id)).fetchone())
    current_rows = [r for r in rows if current and r['job_id']==current['id']]
    action, scan_rows = None, []
    weights = weight_progress(conn, jobs[0]) if jobs and run['returned_at'] else None
    operating_state = run_operating_state(conn,truck_id,run_date,truck['state'])
    from binflow_day_close import closure
    real_run = not conn.execute('SELECT 1 FROM bf_live_cycle WHERE truck_id=?',(truck_id,)).fetchone()
    closed = real_run and closure(conn,operating_state,run_date)
    balance = None
    if workday and workday['finished_at']:
        stage='finished'
    elif closed and not returns:
        stage='office_closed'
    elif clock_required and not workday:
        stage='startday'
    elif workday and run_date>today:
        stage='planned'
    elif workday and hold:
        stage='hold'
    elif workday and ((workday['break_started_at'] and not workday['break_finished_at']) or on_rest_break(conn,workday['id'])):
        stage='break'
    elif simple_flow and jobs and not accepted:
        stage='acceptance'
    elif workday and not passed:
        stage='prestart'
    elif not jobs and not cancelled_run:
        stage = 'empty'
    elif run['returned_at']:
        if weights and weights['weighed'] < weights['expected']:
            stage = 'weighing'
        elif any(not j['pod_signed_at'] and not j['pod_deleted_at'] for j in jobs):
            stage = 'signoff'
        else:
            stage = 'done'
    elif not accepted:
        stage = 'acceptance'
    elif run['accepted_by'] and run['accepted_by']!=driver_id:
        stage = 'assigned'
    elif run_date > today:
        stage = 'planned'
    elif hold:
        stage = 'hold'
    elif not passed:
        stage = 'prestart'
    elif not run['departed_at'] and run['accepted_by'] and (balance := rollout.retained_balance(conn,truck_id,run_date)):
        stage = 'truck_balance'
        available = Counter((r['warehouse_id'],r['size_id']) for r in balance['loads'])
        flexible = Counter((r['warehouse_id'],r['size_id']) for r in waiting if 'slot_id' in r.keys())
        fixed = sum('slot_id' not in r.keys() for r in waiting)
        balance['additional'] = fixed + sum((flexible - available).values())
    elif not run['departed_at']:
        stage = 'load' if waiting else 'ready'
        action, scan_rows = ('load',waiting) if waiting else (None,[])
    elif current:
        deliver = [r for r in current_rows if r['direction']=='deliver' and not r['delivered_at']]
        collect = [r for r in current_rows if r['direction']=='collect' and not r['picked_up_at']]
        stage = 'deliver' if deliver else 'collect' if collect else 'handover'
        action = stage if stage != 'handover' else None
        scan_rows = deliver if deliver else collect
        if simple_flow and not current['driver_arrived_at']:
            stage,action,scan_rows = 'navigate',None,[]
    elif simple_flow and depot and not depot_arrived:
        stage = 'navigate_depot'
    elif unused and (not returns or not any(r['warehouse_id']==depot_id for r in returns)):
        stage,action='return_empty','return_empty'
        scan_rows=[r for r in unused if r['warehouse_id']==depot_id]
    elif returns:
        stage, action, scan_rows = 'return', 'return', returns
        if simple_flow:
            scan_rows = [r for r in returns if r['warehouse_id']==depot_id]
    else:
        stage = 'arrive'
    onboard = conn.execute('''SELECT b.code,b.truck_load,s.name AS size_name,j.client_name,j.site_name FROM bf_bins b
        JOIN bf_sizes s ON s.id=b.size_id LEFT JOIN bf_job_bins i ON i.bin_id=b.id AND i.active=1
        LEFT JOIN bf_jobs j ON j.id=i.job_id WHERE b.truck_id=? ORDER BY b.code''',(truck_id,)).fetchall()
    step_key = stage+':'+str(depot_id if stage in ('return','return_empty') else current['id'] if current else '')
    if stage=='load':
        step_key = 'load:run'
    if stage == 'truck_balance':
        step_key = 'truck_balance:'+balance['version']
    if stage == 'weighing':
        step_key = f"weighing:{weights['weighed']}/{weights['expected']}"
    return dict(truck=truck, operating_state=operating_state, run=run, jobs=jobs, rows=rows, current=current, current_rows=current_rows,
                weights=weights,simple_flow=simple_flow,loading_job=loading_job,
                depot=depot,onboard=onboard,step_key=step_key,balance=balance,
                hold=hold,passed=passed,stage=stage,action=action,scan_rows=scan_rows,
                remaining=len(scan_rows),stop_number=next((n for n,j in enumerate(jobs,1) if current and j['id']==current['id']),0),
                completed_stops=sum(bool(j['collected_at']) for j in jobs),acceptance_ok=accepted,
                workday=workday,clock_ready=clock_ready)


def check_owner(conn, truck_id, run_date, user):
    truck=conn.execute('SELECT state FROM bf_trucks WHERE id=?',(truck_id,)).fetchone()
    if not truck: abort(404)
    require_state(user, run_operating_state(conn, truck_id, run_date, truck['state']))
    if is_office(user):
        return
    run = conn.execute('SELECT driver_id FROM bf_runs WHERE truck_id=? AND run_date=?', (truck_id,run_date)).fetchone()
    assigned = {r['driver_id'] for r in run_jobs(conn,truck_id,run_date) if r['driver_id']}
    if (run and run['driver_id'] and run['driver_id']!=user['id']) or (assigned and assigned!={user['id']}):
        abort(403, 'This run belongs to another driver. Ask the office to update the schedule.')


def guard_movement(conn, j, action, user, today):
    ensure_approved(j)
    if not j['schedule_live']:
        raise ValueError('This job is not in a published schedule. Ask the administrator to publish it first.')
    check_owner(conn,j['truck_id'],j['scheduled_date'],user)
    data = run_data(conn,j['truck_id'],j['scheduled_date'],user['id'],today)
    if not data['clock_ready']:
        raise ValueError('Start your driver day and select this vehicle before scanning. A finalised day cannot record more movements.')
    if action=='unload' and data['acceptance_ok'] and (not data['run']['accepted_by'] or data['run']['accepted_by']==user['id']) and data['passed'] and not data['hold'] and data['stage'] not in ('office_closed','break') and not data['run']['departed_at']:
        return
    expected = 'handover' if action=='exchange' else action
    if data['stage'] != expected:
        labels = {'acceptance':'Accept this schedule, then complete today’s prestart before scanning.',
                  'assigned':'This schedule was accepted by another driver.',
                  'prestart':'Complete today’s vehicle prestart first.', 'hold':'This truck is on hold. Contact the office.',
                  'load':'Load all scheduled empties before leaving the warehouse.', 'ready':'Tap Start first stop before client scans.',
                  'deliver':'Finish dropping the empty bins at the current client.', 'collect':'Finish picking up the full bins at the current client.',
                  'handover':'Finish the current client handover first.', 'return':'Return and scan the full bins into the warehouse.',
                  'planned':'This run is scheduled for a future day.'}
        raise ValueError(labels.get(data['stage'],'This movement is closed for this run.'))
    if action in ('deliver','collect','exchange') and (not data['current'] or data['current']['id']!=j['id']):
        raise ValueError('This is not your current client. Follow the next stop on your driver screen.')
    if action=='load' and not any(r['job_id']==j['id'] for r in data['scan_rows']):
        raise ValueError('This stop has no empty bins left to load.')
    if data['simple_flow'] and action=='return' and (not data['depot'] or data['depot']['id']!=j['warehouse_id']):
        raise ValueError('This bin belongs to a different receiving warehouse. Follow the next depot shown on screen.')


def mark_returned(conn, truck_id, run_date, timestamp):
    if rollout.pool(conn,truck_id,run_date):
        return False
    if conn.execute(f"""SELECT 1 FROM bf_jobs j WHERE {RUN_JOB_SCOPE}
            AND (j.status='scheduled' OR EXISTS (
                SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id AND i.direction='collect'
                AND i.returned_at IS NULL)) LIMIT 1""", (truck_id,run_date)).fetchone():
        return False
    if conn.execute("""SELECT 1 FROM bf_unused_returns u JOIN bf_job_bins i ON i.id=u.item_id
        JOIN bf_jobs j ON j.id=i.job_id WHERE j.truck_id=? AND j.scheduled_date=? AND u.returned_at IS NULL AND u.retained_at IS NULL""",
        (truck_id,run_date)).fetchone():
        return False
    saved = conn.execute('UPDATE bf_runs SET returned_at=COALESCE(returned_at,?) WHERE truck_id=? AND run_date=?',
                         (timestamp,truck_id,run_date))
    return saved.rowcount == 1


def driver_plan_data(conn,user,run_date,state=''):
    jobs=conn.execute('''SELECT j.*,t.name AS truck_name,u.first_name||' '||u.last_name AS driver_name,
        r.departed_at,r.returned_at,r.accepted_at,r.accepted_name,r.acceptance_required,
        (SELECT COUNT(*) FROM bf_job_bins i WHERE i.job_id=j.id AND i.direction='collect' AND i.weighed_at IS NULL) AS unweighed,
        (SELECT COUNT(*) FROM bf_job_bins i WHERE i.job_id=j.id AND (i.loaded_at IS NOT NULL OR i.picked_up_at IS NOT NULL)) AS moved
        FROM bf_jobs j LEFT JOIN bf_trucks t ON t.id=j.truck_id
        LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=j.scheduled_date
        LEFT JOIN users u ON u.id=COALESCE(r.driver_id,j.driver_id)
        WHERE j.scheduled_date=? AND j.schedule_live=1 AND j.approval_status='approved' AND j.status!='cancelled' '''+
        ('AND j.state=? ' if state else '')+'ORDER BY t.state,t.name,j.run_order,j.id',
        (run_date,state) if state else (run_date,)).fetchall()
    groups={}
    for row in jobs:
        if not can_view_job(conn,user,row):
            continue
        j=dict(row)
        if j['received_at'] or (j['returned_at'] and j['collected_at']):
            j.update(colour='orange',phase='Back at warehouse',detail='POD closed' if j['pod_signed_at'] else f'{j["unweighed"]} bins to weigh' if j['unweighed'] else 'Awaiting run sign-off')
        elif j['collected_at']:
            j.update(colour='green',phase='Client completed',detail='POD closed' if j['pod_signed_at'] else 'Awaiting warehouse handover')
        else:
            active=(j['departed_at'] and not any(k['status']=='scheduled' for k in groups.get(j['truck_id'],{}).get('jobs',[]))) or j['moved']
            j.update(colour='blue' if active else 'queued',phase='In progress' if active else 'Scheduled',detail='')
        groups.setdefault(j['truck_id'],dict(truck_id=j['truck_id'],name=j['truck_name'] or 'Truck unassigned',driver=j['driver_name'],
            accepted_at=j['accepted_at'],accepted_name=j['accepted_name'],acceptance_required=j['acceptance_required'],jobs=[]))['jobs'].append(j)
    holds=conn.execute('''SELECT i.*,t.name,p.employee_name,p.checks_json,p.notes FROM bf_run_inspections i
        JOIN bf_trucks t ON t.id=i.truck_id JOIN prestarts p ON p.id=i.prestart_id
        WHERE i.passed=0 AND i.resolved_at IS NULL '''+('AND t.state=? ' if state else '')+
        'ORDER BY i.id DESC',(state,) if state else ()).fetchall()
    if not is_office(user):
        holds=[h for h in holds if h['driver_id']==user['id']]
    from binflow_schedule import monday
    clauses=["w.week_start=?", "w.status='published'"];params=[monday(run_date)]
    if state: clauses.append('w.state=?');params.append(state)
    if not is_office(user): clauses.append('w.driver_id=?');params.append(user['id'])
    plans=[]
    visible_sites = {job['site_id'] for group in groups.values() if group['truck_id'] for job in group['jobs']}
    for row in conn.execute("""SELECT w.*,u.first_name||' '||u.last_name AS driver_name
            FROM bf_schedule_weeks w JOIN users u ON u.id=w.driver_id WHERE """+' AND '.join(clauses),params):
        from binflow_calendar_limits import protect_baling
        plan=protect_baling(json.loads(row['plan_json']))
        day=next((d for d in plan['days'] if d['date']==run_date),None)
        if day:
            # The truck already shows the approved stop. Keep any separate instructions from dispatch.
            for item in day['items']:
                if item['kind'] == 'visit' and item.get('site_id') in visible_sites:
                    item['allocated_visit'] = True
            day['items'] = [item for item in day['items'] if not item.get('allocated_visit')
                            or item.get('time') or item.get('notes')]
        if day and (day['items'] or day.get('notes')):
            plans.append(dict(day=day,state=row['state'],driver=row['driver_name'],resource=plan['resource']))
    return dict(groups=list(groups.values()),holds=[dict(h,checks=json.loads(h['checks_json'])) for h in holds],plans=plans)


def register_runs(app, db, access, require, render, success, failure, now, actor, event):
    today = lambda: driver_today(db(),g.user,now())

    def data_for(truck_id, run_date):
        valid_date(run_date)
        check_owner(db(),truck_id,run_date,g.user)
        data = run_data(db(),truck_id,run_date,g.user['id'],today())
        if request.method in ('GET','HEAD'):
            from binflow_journey import additional_stops
            data['pending_stops'] = additional_stops(db(),g.user,data)
        return data

    @app.get('/binflow/driver/<int:truck_id>/day')
    @access
    def bf_run(truck_id):
        run_date = request.args.get('date', today())
        try:
            data = data_for(truck_id,run_date)
        except ValueError as error:
            abort(400,str(error))
        if (request.args.get('review') == 'skip' and data['stage'] in ('deliver','collect')
                and data['current']['id'] == request.args.get('stop',type=int)):
            return render('skip_pickup',section='driver',driver_mode=True,run_date=run_date,**data)
        if request.args.get('review') == 'bins' and data['clock_ready'] and data['run']['departed_at']:
            return render('driver_bin_review', section='driver', driver_mode=True, run_date=run_date, **data)
        if data['stage']=='prestart':
            session_key = secrets.token_urlsafe(24)
        else:
            session_key = ''
        assigned={j['driver_id'] for j in data['jobs'] if j['driver_id']}
        if data['run']['driver_id']: assigned.add(data['run']['driver_id'])
        can_accept=not assigned or assigned=={g.user['id']}
        if not can_accept and is_office(g.user) and len(assigned)==1:
            data['assigned_driver'] = db().execute("SELECT TRIM(first_name||' '||last_name) FROM users WHERE id=?",
                                                   (next(iter(assigned)),)).fetchone()[0]
        last_inspection = db().execute('SELECT MAX(id) FROM bf_run_inspections WHERE truck_id=?',(truck_id,)).fetchone()[0] if session_key else None
        latest=db().execute("""SELECT j.id,j.site_name FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id
            WHERE j.truck_id=? AND j.scheduled_date=? AND j.schedule_live=1 AND j.approval_status='approved'
            AND j.status!='cancelled' AND j.pod_signed_at IS NULL AND j.pod_deleted_at IS NULL
            AND i.direction='deliver' AND i.delivered_at IS NOT NULL
            ORDER BY i.delivered_at DESC,j.run_order DESC,i.id DESC LIMIT 1""",(truck_id,run_date)).fetchone()
        return render('run',last_dropoff=latest,last_inspection=last_inspection or 0,journey_mode=data['simple_flow'],section='driver',driver_mode=True,run_date=run_date,today=today(),truck_checks=TRUCK_CHECKS,declaration=DECLARATION,
                      submission_token=session_key,loading=load_plan(db(),truck_id,run_date),can_accept=can_accept,
                      manifest_version=manifest(db(),truck_id,run_date)[2],
                      acceptance_history=db().execute('SELECT * FROM bf_run_acceptance_history WHERE truck_id=? AND run_date=? ORDER BY id',(truck_id,run_date)).fetchall(),**data)

    @app.post('/binflow/driver/<int:truck_id>/prestart')
    @access
    def bf_run_prestart(truck_id):
        run_date = request.form.get('date','')
        try:
            valid_date(run_date)
            db().execute('BEGIN IMMEDIATE')
            data = data_for(truck_id,run_date)
            token = request.form.get('submission_token','')
            if not re.fullmatch(r'[A-Za-z0-9_-]{24,80}',token):
                raise ValueError('Refresh the prestart form and try again.')
            if db().execute('SELECT 1 FROM prestarts WHERE submission_token=?',(token,)).fetchone():
                return success('Prestart already saved.','bf_run',truck_id=truck_id,date=run_date)
            if data['stage']!='prestart':
                raise ValueError('A prestart is not available for this run now. Refresh your driver screen.')
            reading = request.form.get('reading','').strip()
            if not re.fullmatch(r'\d{1,8}(\.\d{1,2})?',reading):
                raise ValueError('Enter a valid odometer reading in kilometres.')
            results, photos = truck_inspection(request.form, request.files)
            fit=request.form.get('fit_for_duty')
            notes=request.form.get('notes','').strip()
            if fit not in ('yes','no') or len(notes)>2000 or (fit=='no' and not notes):
                raise ValueError('Confirm fit for duty and explain any concern.')
            signature=signature_png(request.form.get('signature',''))
            if request.form.get('signed')!='yes':
                raise ValueError('Confirm the prestart declaration.')
            failures=sum(r['value']=='fail' for r in results)
            passed=not failures and fit=='yes'
            pid=db().execute('''INSERT INTO prestarts(user_id,employee_name,asset,asset_type,reading,reading_unit,
                checks_json,failure_count,fit_for_duty,notes,signature,declaration,submitted_at,submission_token,signature_image)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (g.user['id'],actor(),data['truck']['name'],'vehicle',reading,'km',
                json.dumps(results),failures,fit,notes,actor(),DECLARATION,now(),token,signature)).lastrowid
            db().executemany('INSERT INTO prestart_photos(prestart_id,check_key,data) VALUES(?,?,?)',
                             [(pid, key, data) for key,data in photos.items()])
            db().execute('INSERT INTO bf_run_inspections(truck_id,inspection_date,driver_id,prestart_id,passed,vehicle_state) VALUES(?,?,?,?,?,(SELECT state FROM bf_trucks WHERE id=?))',
                         (truck_id,today(),g.user['id'],pid,int(passed),truck_id))
            db().execute('INSERT OR IGNORE INTO bf_runs(truck_id,run_date,driver_id) VALUES(?,?,?)',(truck_id,run_date,g.user['id']))
            db().execute('UPDATE bf_runs SET driver_id=COALESCE(driver_id,?) WHERE truck_id=? AND run_date=?',(g.user['id'],truck_id,run_date))
            from binflow_reports import begin_current
            begin_current(db(),g.user,truck_id,run_date,now())
            return success('Prestart passed. Continue to your run.' if passed else 'Prestart saved. Truck on hold — contact the office.',
                           'bf_run',truck_id=truck_id,date=run_date)
        except ValueError as error:
            return failure(error,'bf_run',truck_id=truck_id,date=run_date if run_date else today())

    @app.post('/binflow/prestarts/<int:inspection_id>/resolve')
    @require('binflow_office')
    def bf_resolve_prestart(inspection_id):
        row=db().execute('SELECT * FROM bf_run_inspections WHERE id=?',(inspection_id,)).fetchone()
        if not row: abort(404)
        try:
            note=request.form.get('resolution','').strip()
            if not note or len(note)>2000:
                raise ValueError('Record the repair / resolution before requesting a fresh prestart.')
            db().execute('BEGIN IMMEDIATE')
            db().execute('UPDATE bf_run_inspections SET resolved_at=?,resolved_by=?,resolution=? WHERE id=? AND passed=0 AND resolved_at IS NULL',
                         (now(),actor(),note,inspection_id))
            return success('Resolution recorded. The driver must pass a new prestart.','admin_prestart_detail',prestart_id=row['prestart_id'])
        except ValueError as error:
            return failure(error,'admin_prestart_detail',prestart_id=row['prestart_id'])

    @app.post('/binflow/driver/<int:truck_id>/day/<action>')
    @access
    def bf_run_action(truck_id,action):
        run_date=request.form.get('date','')
        try:
            db().execute('BEGIN IMMEDIATE')
            data=data_for(truck_id,run_date)
            if action=='depart':
                if data['run']['departed_at']:
                    return success('Run already started.','bf_run',truck_id=truck_id,date=run_date)
                if data['stage']!='ready':
                    raise ValueError('Pass today’s prestart and scan all scheduled empties onto the truck first.')
                other=db().execute('''SELECT 1 FROM bf_bins b JOIN bf_job_bins i ON i.bin_id=b.id AND i.active=1
                    JOIN bf_jobs j ON j.id=i.job_id WHERE b.truck_id=? AND j.scheduled_date!=?''',(truck_id,run_date)).fetchone()
                if other or db().execute("""SELECT 1 FROM bf_rollout_loads WHERE truck_id=? AND run_date!=?
                        AND delivered_at IS NULL AND returned_at IS NULL AND retained_on IS NULL""",(truck_id,run_date)).fetchone():
                    raise ValueError('Finish and unload the previous run before starting this one.')
                if data['simple_flow']:
                    expected={r['bin_code'] for r in data['rows'] if r['direction']=='deliver' and r['bin_id'] and not r['delivered_at']}
                    expected.update(r['bin_code'] for r in rollout.pool(db(),truck_id,run_date))
                    expected.update(r[0] for r in db().execute('''SELECT b.code FROM bf_rollout_loads l
                        JOIN bf_bins b ON b.id=l.bin_id AND b.truck_id=l.truck_id WHERE l.truck_id=?
                        AND l.retained_on<? AND l.delivered_at IS NULL AND l.returned_at IS NULL
                        AND b.truck_load='empty' AND b.status='transit' ''',(truck_id,run_date)))
                    if expected!={r['code'] for r in data['onboard']}:
                        raise ValueError('The truck contains bins outside this manifest. Contact the office before leaving.')
                    db().execute('UPDATE bf_runs SET manifest_confirmed_at=?,onboard_manifest=? WHERE truck_id=? AND run_date=?',
                                 (now(),json.dumps([dict(r) for r in data['onboard']]),truck_id,run_date))
                db().execute('UPDATE bf_runs SET departed_at=? WHERE truck_id=? AND run_date=?',(now(),truck_id,run_date))
                message='Run started. Follow your first client stop.'
            elif action=='use-balance':
                message=rollout.use_balance(db(),data,run_date,request.form.get('balance_version',''),g.user['id'],actor(),now())
            elif action=='cancel-stop':
                from binflow_stop_exceptions import driver_change_stop
                message=driver_change_stop(db(),data,request.form,g.user,actor(),now())
            elif action=='skip-bin':
                from binflow_stop_exceptions import skip_pickup
                skip_pickup(db(),data,request.form,g.user,actor(),now(),event)
                message='Bin left at the client. The remaining exchange is up to date.'
            elif action=='correct-material':
                from binflow_pod_records import correct_driver_material
                correct_driver_material(db(),data,request.form,event)
                return success('Pickup material updated.', 'bf_run',truck_id=truck_id,date=run_date,review='bins')
            elif action=='client-arrival':
                if data['stage']!='navigate' or request.form.get('job_id',type=int)!=data['current']['id']:
                    raise ValueError('Refresh and follow your current stop.')
                db().execute('UPDATE bf_jobs SET driver_arrived_at=COALESCE(driver_arrived_at,?) WHERE id=?',
                             (now(),data['current']['id']))
                message='Arrival saved. Scan the bins for this client.'
            elif action=='depot-arrival':
                if data['stage']!='navigate_depot' or request.form.get('warehouse_id',type=int)!=data['depot']['id']:
                    raise ValueError('Refresh and follow your current receiving depot.')
                db().execute('INSERT OR IGNORE INTO bf_run_depot_arrivals VALUES(?,?,?,?,?)',
                             (truck_id,run_date,data['depot']['id'],now(),g.user['id']))
                mark_returned(db(),truck_id,run_date,now())
                message='Depot arrival saved. Scan the bins as you unload them.'
            elif action=='arrive':
                if data['stage'] not in ('arrive','done','weighing','signoff'):
                    raise ValueError('Finish all client stops and scan every returning bin first.')
                if not data['run']['returned_at'] and not mark_returned(db(),truck_id,run_date,now()):
                    raise ValueError('Warehouse return could not be saved. Ask the office to check this run and its outstanding bins.')
                message='Warehouse return confirmed. You can finish your day.'
            else:
                abort(404)
            from binflow_reports import begin_current
            begin_current(db(),g.user,truck_id,run_date,now())
            if action=='cancel-stop':
                # Journey mode hides routine scan confirmations. Show the changed stop and any replacement.
                db().commit()
                flash(message,'info')
                if request.form.get('source')=='calendar':
                    return redirect(url_for('bf_driver_calendar',date=run_date))
                return redirect(url_for('bf_run',truck_id=truck_id,date=run_date))
            return success(message,'bf_run',truck_id=truck_id,date=run_date)
        except ValueError as error:
            if action=='cancel-stop' and request.form.get('source')=='calendar':
                return failure(error,'bf_driver_calendar',date=run_date or today())
            return failure(error,'bf_run',truck_id=truck_id,date=run_date or today(),
                           **({'review':'bins'} if action=='correct-material' else {}))

    @app.post('/binflow/driver/<int:truck_id>/day/scan-bin')
    @access
    def bf_run_scan(truck_id):
        previous = device_scans.previous(db())
        if previous is not None:
            return previous
        # Resolve a bin to its allocated job; the driver never chooses a client or movement.
        try:
            run_date=valid_date(request.form.get('date',''))
            data=data_for(truck_id,run_date)
            requested_action=request.form.get('action') or data['action']
            if requested_action not in ('load','deliver','collect','return','return_empty'):
                raise ValueError('Refresh and follow the current scan step.')
            value=request.form.get('code','').strip()[:1000]
            if value.startswith(('http://','https://')):
                value=urlparse(value).path.rstrip('/').split('/')[-1]
            if requested_action=='return_empty':
                # Keep use of the existing event writer for both driver and warehouse receipts.
                conn=db()
                conn.execute('BEGIN IMMEDIATE')
                try:
                    previous = device_scans.previous(conn)
                    if previous is not None:
                        conn.rollback()
                        return previous
                    data=data_for(truck_id,run_date)
                    if request.form.get('device_scan_id') and request.form.get('scan_step') and request.form['scan_step'] != data['step_key']:
                        raise ValueError('The depot or run step changed. Review this scan.')
                    empty=conn.execute("""SELECT u.item_id,u.returned_at FROM bf_unused_returns u
                        JOIN bf_job_bins i ON i.id=u.item_id JOIN bf_jobs j ON j.id=i.job_id JOIN bf_bins b ON b.id=i.bin_id
                        WHERE j.truck_id=? AND j.scheduled_date=? AND u.retained_at IS NULL AND (b.code=? COLLATE NOCASE OR b.token=?)
                        ORDER BY u.returned_at IS NULL DESC,u.item_id DESC LIMIT 1""",(truck_id,run_date,value,value)).fetchone()
                    pooled=conn.execute("""SELECT l.* FROM bf_rollout_loads l JOIN bf_bins b ON b.id=l.bin_id
                        WHERE l.truck_id=? AND l.run_date=? AND l.delivered_at IS NULL AND l.retained_on IS NULL AND (b.code=? COLLATE NOCASE OR b.token=?)
                        ORDER BY l.id DESC LIMIT 1""",(truck_id,run_date,value,value)).fetchone()
                    if pooled and (not empty or not pooled['returned_at']):
                        empty=pooled
                        if not pooled['returned_at']:
                            if data['stage']!='return_empty' or data['depot']['id']!=pooled['warehouse_id']:
                                raise ValueError('Follow the current depot and scan step.')
                            rollout.receive(conn,pooled,now(),event)
                            mark_returned(conn,truck_id,run_date,now())
                    elif not empty:
                        raise ValueError('Scan an unused empty from this run.')
                    elif not empty['returned_at']:
                        if data['stage']!='return_empty' or not any('rollout_load' not in i.keys() and i['id']==empty['item_id'] for i in data['scan_rows']):
                            raise ValueError('Follow the current depot and scan step.')
                        from binflow_stop_exceptions import receive_empty
                        receive_empty(conn,empty['item_id'],actor(),now(),event)
                        mark_returned(conn,truck_id,run_date,now())
                    device_scans.record(conn, now())
                    conn.commit()
                except ValueError:
                    conn.rollback()
                    raise
                from flask import render_template
                data=data_for(truck_id,run_date)
                return jsonify(ok=True,message='Unused empty returned to stock.',duplicate=bool(empty['returned_at']),
                               stage=data['stage'],step_key=data['step_key'],remaining=data['remaining'],
                               redirect=url_for('bf_run',truck_id=truck_id,date=run_date),html=render_template('binflow/run_bins.html',**data))
            row=db().execute('''SELECT i.job_id FROM bf_bins b JOIN bf_job_bins i ON i.bin_id=b.id
                JOIN bf_jobs j ON j.id=i.job_id WHERE (b.code=? COLLATE NOCASE OR b.token=?)
                AND j.truck_id=? AND j.scheduled_date=? AND j.status!='cancelled'
                AND j.schedule_live=1 AND j.approval_status='approved'
                AND i.direction=? ORDER BY i.active DESC,j.id DESC LIMIT 1''',
                (value,value,truck_id,run_date,'deliver' if requested_action in ('load','deliver') else 'collect')).fetchone()
            if data['stage']=='acceptance':
                raise ValueError('Accept this schedule before scanning bins.')
            bid = request.form.get('stop_id',type=int)
            if requested_action=='collect' and bid and (not row or row['job_id']!=bid):
                raise ValueError('This bin is not allocated to the pickup stop where it was scanned.')
            if requested_action=='deliver' and bid:
                # Keep camera retries on the stop the driver actually opened.
                row = dict(job_id=bid)
            if not row and requested_action in ('load','deliver'):
                if requested_action=='deliver' and data['current'] and rollout.planned(db(),data['current']['id']):
                    row=dict(job_id=data['current']['id'])
                elif requested_action=='load':
                    bin_row=db().execute('''SELECT id,size_id,location_id,
                        (SELECT job_id FROM bf_job_bins WHERE bin_id=b.id AND active=1) AS reserved_job
                        FROM bf_bins b WHERE code=? COLLATE NOCASE OR token=?''',(value,value)).fetchone()
                    matching=rollout.loading_match(data,bin_row)
                    if matching:
                        row=matching
                    elif bin_row:
                        row=db().execute("""SELECT j.id AS job_id FROM bf_rollout_loads l JOIN bf_jobs j
                            ON j.truck_id=l.truck_id AND j.scheduled_date=l.run_date AND j.warehouse_id=l.warehouse_id
                            WHERE l.truck_id=? AND l.run_date=? AND l.bin_id=? AND l.returned_at IS NULL AND j.status!='cancelled'
                              AND EXISTS(SELECT 1 FROM bf_rollout_slots s WHERE s.job_id=j.id) LIMIT 1""",(truck_id,run_date,bin_row['id'])).fetchone()
            if not row and requested_action=='load' and data['stage']=='load':
                raise ValueError('Scan an available empty of a remaining size at the scheduled warehouse.')
            if not row:
                raise ValueError('This bin is not expected for the current step. Check the bin ID and the list below.')
            # Use the same transactional scan implementation as the detailed manifest.
            return app.extensions['bf_scan'](truck_id, guided_job=row['job_id'], guided_action=requested_action, guided_date=run_date)
        except ValueError as error:
            return jsonify(ok=False,message=str(error)),409

    @app.get('/binflow/driver/<int:truck_id>/day/state')
    @access
    def bf_run_state(truck_id):
        try:
            data=data_for(truck_id,request.args.get('date',today()))
            from binflow_driver_board import presence
            presence(db(),g.user)
            db().commit()
            extra = {}
            count = request.args.get('load_count',type=int)
            if data['stage']=='load' and count is not None and count!=data['remaining']:
                from flask import render_template
                extra['loading_html'] = render_template('binflow/run_bins.html',**data)
            return jsonify(**extra,stage=data['stage'],step_key=data['step_key'],remaining=data['remaining'],current=data['current']['id'] if data['current'] else None,
                           pending_version=(data['pending_stops'] or {}).get('version',''),
                           version=manifest(db(),truck_id,request.args.get('date',today()))[2])
        except ValueError as error:
            return jsonify(error=str(error)),400

    @app.get('/binflow/calendar')
    @access
    def bf_calendar():
        state=selected_state(g.user,request.args.get('state',''))
        if state not in ('','QLD','NSW','VIC','SA','WA','TAS','ACT','NT'): abort(400)
        try: run_date=valid_date(request.args.get('date',today()))
        except ValueError as error: abort(400,str(error))
        if not is_office(g.user) and not g.get('live_cycle') and not g.get('bf_demo_token'):
            return redirect(url_for('bf_driver_calendar',date=run_date if 'date' in request.args else None))
        return redirect(url_for('bf_collection_calendar',state=state,date=run_date) if is_office(g.user)
                        else url_for('bf_workday',state=state,date=run_date,summary='1'))

    @app.get('/binflow/calendar/state')
    @app.get('/binflow/driver/my-day/plan-state')
    @access
    def bf_workday_plan_state():
        from flask import render_template
        state=selected_state(g.user,request.args.get('state',''))
        if state not in ('','QLD','NSW','VIC','SA','WA','TAS','ACT','NT'): abort(400)
        try: run_date=valid_date(request.args.get('date',today()))
        except ValueError as error: abort(400,str(error))
        return jsonify(html=render_template('binflow/driver_plan_cards.html',run_date=run_date,
                       **driver_plan_data(db(),g.user,run_date,state)))

    @app.post('/binflow/driver/<int:truck_id>/schedule')
    @require('binflow_office')
    def bf_schedule_run(truck_id):
        run_date=request.form.get('date','')
        try:
            valid_date(run_date)
            db().execute('BEGIN IMMEDIATE')
            jobs=run_jobs(db(),truck_id,run_date)
            if not jobs: raise ValueError('Assign client jobs to this truck first.')
            if any(j['schedule_week_id'] for j in jobs):
                raise ValueError('Manage this driver and stop order in Collection calendar, then save to republish.')
            existing=db().execute('SELECT departed_at,returned_at FROM bf_runs WHERE truck_id=? AND run_date=?',(truck_id,run_date)).fetchone()
            if (existing and (existing['departed_at'] or existing['returned_at'])) or any(j['status']!='scheduled' for j in jobs) or db().execute('''SELECT 1 FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id
                WHERE j.truck_id=? AND j.scheduled_date=? AND (i.loaded_at IS NOT NULL OR i.picked_up_at IS NOT NULL)''',(truck_id,run_date)).fetchone():
                raise ValueError('This run has started. Its driver and stop order are locked to protect bin movements.')
            uid=int(request.form.get('driver_id','0'))
            if any(not eligible_driver(db(),uid,state) for state in {j['state'] for j in jobs}):
                raise ValueError('Choose an active driver or contractor allocated to this state, or a manager.')
            orders=[]
            before=manifest(db(),truck_id,run_date)[2]
            for j in jobs:
                order=int(request.form.get('order_'+str(j['id']),'0'))
                clock=request.form.get('time_'+str(j['id']),'')
                if not 1<=order<=len(jobs) or (clock and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',clock)):
                    raise ValueError('Use a unique stop number from 1 to the number of clients, and valid arrival times.')
                orders.append(order)
                db().execute('UPDATE bf_jobs SET run_order=?,scheduled_time=?,driver_id=? WHERE id=?',(order,clock,uid,j['id']))
            if len(set(orders))!=len(jobs): raise ValueError('Each client needs a different stop number.')
            if before!=manifest(db(),truck_id,run_date)[2]:
                schedule_changed(db(),truck_id,run_date,g.user['id'],actor(),now(),'Office updated driver or stop order.')
            db().execute('INSERT INTO bf_runs(truck_id,run_date,driver_id) VALUES(?,?,?) ON CONFLICT(truck_id,run_date) DO UPDATE SET driver_id=excluded.driver_id',(truck_id,run_date,uid))
            return success('Driver and stop order saved.','bf_collection_calendar',date=run_date)
        except (ValueError,TypeError) as error:
            return failure(error if str(error) else ValueError('Check the schedule fields.'),'bf_collection_calendar',date=run_date or today())
