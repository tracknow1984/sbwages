"""Individual, transactional scans between warehouses, trucks and client sites."""
import binflow_offline_scans as device_scans
from urllib.parse import urlparse
from binflow_runs import guard_movement, check_owner, mark_returned, run_data, valid_date
import sqlite3
import binflow_rollout_stock as rollout
from binflow_qr import pickup_requests
from binflow_approvals import ensure_approved
from binflow_acceptance import schedule_cards, ensure_run_unstarted, schedule_changed, manifest
from binflow_workday import driver_today
from binflow_pod_records import confirm_pickup_material
from binflow_permissions import run_operating_state, is_driver, is_office

from flask import abort, g, jsonify, redirect, render_template, request, url_for


def migrate_driver(conn):
    device_scans.migrate(conn)
    # Additive migration: existing jobs and historical PODs keep their original workflow.
    conn.execute('''CREATE TABLE IF NOT EXISTS bf_trucks (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
        state TEXT NOT NULL, created_at TEXT NOT NULL)''')
    additions = {
        'bf_trucks': [('archived_at', 'TEXT')],
        'bf_bins': [('truck_id', 'INTEGER REFERENCES bf_trucks(id)'),
                    ('truck_load', "TEXT CHECK(truck_load IN ('empty','full'))")],
        'bf_jobs': [('truck_id', 'INTEGER REFERENCES bf_trucks(id)'),
                    ('scan_mode', 'INTEGER NOT NULL DEFAULT 0 CHECK(scan_mode IN (0,1))')],
        'bf_job_bins': [(key, 'TEXT') for key in ('loaded_at', 'delivered_at', 'picked_up_at', 'returned_at')],
        'bf_events': [('from_truck', 'INTEGER REFERENCES bf_trucks(id)'),
                      ('to_truck', 'INTEGER REFERENCES bf_trucks(id)')],
    }
    for table, columns in additions.items():
        existing = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
        for name, definition in columns:
            if name not in existing:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
    conn.execute('CREATE INDEX IF NOT EXISTS bf_bins_truck ON bf_bins(truck_id)')
    for operation in ('INSERT', 'UPDATE'):
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS bf_truck_custody_{operation.lower()}
            BEFORE {operation} ON bf_bins
            WHEN (NEW.truck_id IS NOT NULL AND (NEW.location_id IS NOT NULL OR NEW.status!='transit'
                  OR NEW.truck_load IS NULL)) OR (NEW.truck_id IS NULL AND NEW.truck_load IS NOT NULL)
            BEGIN SELECT RAISE(ABORT, 'Invalid truck custody'); END''')


def substitute_empty(conn, job, b, user, today, stamp, event):
    """Exchange one unscanned reservation inside the truck scan transaction."""
    guard_movement(conn,job,'load',user,today)
    if b['reserved_job'] or b['archived'] or b['service_status']!='in_service' or b['state']!=job['state']:
        raise ValueError('Scan an available in-service bin from this state. Bins reserved elsewhere cannot be loaded.')
    if b['status']!='empty' or b['truck_id'] or b['location_id']!=job['warehouse_id']:
        raise ValueError('Scan an available empty at the scheduled warehouse.')
    old = conn.execute("""SELECT i.id,i.bin_id,i.bin_code FROM bf_job_bins i JOIN bf_bins b ON b.id=i.bin_id
        WHERE i.job_id=? AND i.direction='deliver' AND i.active=1 AND i.loaded_at IS NULL AND i.delivered_at IS NULL
        AND b.size_id=? AND b.location_id=? AND b.status='empty' AND b.truck_id IS NULL
        ORDER BY i.id LIMIT 1""",(job['id'],b['size_id'],job['warehouse_id'])).fetchone()
    if not old:
        raise ValueError('No empty bins of that size remain to load for this stop.')
    conn.execute('UPDATE bf_job_bins SET bin_id=?,bin_code=?,size_name=?,tare_g=? WHERE id=?',
                 (b['id'],b['code'],b['size_name'],b['tare_g'],old['id']))
    note = f"{job['code']} · {b['code']} replaces {old['bin_code']} · {b['size_name']}"
    event(old['bin_id'],'Empty bin reservation released',job['id'],notes=note)
    # The original acceptance was checked under the write lock. Keep its timestamp,
    # signer and snapshot and audit the serial change separately.
    truck, day = job['truck_id'], job['scheduled_date']
    _, snapshot, version = manifest(conn,truck,day)
    conn.execute('UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=? AND accepted_at IS NOT NULL',
                 (version,truck,day))
    conn.execute("""INSERT INTO bf_run_acceptance_history(truck_id,run_date,action,user_id,actor,manifest,notes,created_at)
        VALUES(?,?,'Empty bin substituted',?,?,?,?,?)""",
        (truck,day,user['id'],(user['first_name']+' '+user['last_name']).strip(),snapshot,note,stamp))
    return note


def register_driver(app, db, access, require, bins, job, items, render, event,
                    success, failure, text_field, integer, now, states):
    def truck(truck_id):
        row = db().execute('SELECT * FROM bf_trucks WHERE id=?', (truck_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def snapshot(truck_id, job_id=None):
        t = truck(truck_id)
        stock = bins('b.truck_id=?', (truck_id,))
        j = job(job_id) if job_id else None
        if j and j['truck_id'] != truck_id:
            abort(404)
        if j:
            check_owner(db(),truck_id,j['scheduled_date'],g.user)
        manifest = db().execute('''SELECT i.*,b.location_id,b.truck_id,b.truck_load,b.status,
            COALESCE(t.name,l.name,'In transit') AS current_location
            FROM bf_job_bins i JOIN bf_bins b ON b.id=i.bin_id
            LEFT JOIN bf_locations l ON l.id=b.location_id LEFT JOIN bf_trucks t ON t.id=b.truck_id
            WHERE i.job_id=? ORDER BY i.direction,i.bin_code''', (job_id,)).fetchall() if j else []
        ready = bool(j and not rollout.outstanding(db(),job_id) and all(i['delivered_at'] if i['direction']=='deliver' else i['picked_up_at'] for i in manifest))
        return dict(truck=t, stock=stock, job=j, manifest=manifest, handover_ready=ready,
                    empties=sum(b['truck_load']=='empty' for b in stock), full=sum(b['truck_load']=='full' for b in stock))

    @app.route('/binflow/driver', methods=['GET', 'POST'])
    @access
    def bf_drivers():
        if request.method=='GET' and is_driver(db(),g.user):
            return redirect(url_for('bf_workday'))
        if request.method == 'POST':
            if not is_office(g.user):
                abort(403)
            try:
                name, state = text_field('name', 80), text_field('state')
                if state not in states:
                    raise ValueError('Choose an Australian state or territory.')
                db().execute('BEGIN IMMEDIATE')
                tid = db().execute('INSERT INTO bf_trucks(name,state,created_at) VALUES(?,?,?)',
                                   (name, state, now())).lastrowid
                return success('Truck added. Assign a pickup / delivery to start scanning.', 'bf_truck', truck_id=tid)
            except (ValueError, sqlite3.IntegrityError) as error:
                return failure(error if isinstance(error, ValueError) else ValueError('That truck is already registered.'), 'bf_drivers')
        try:
            run_date=valid_date(request.args.get('date',now()[:10]))
        except ValueError as error:
            abort(400,str(error))
        state=request.args.get('state','')
        if state not in ('',)+tuple(states): abort(400)
        jobs = db().execute("SELECT * FROM bf_jobs WHERE approval_status='approved' AND status='scheduled' AND truck_id IS NULL ORDER BY scheduled_date,id").fetchall()
        previous=db().execute("""SELECT DISTINCT j.truck_id,j.scheduled_date,t.name,j.state FROM bf_jobs j JOIN bf_trucks t ON t.id=j.truck_id
            WHERE j.scheduled_date<? AND j.status IN ('scheduled','collected') ORDER BY j.scheduled_date DESC,t.name""",(run_date,)).fetchall()
        if not is_office(g.user):
            def mine(tid,day):
                run=db().execute('SELECT driver_id FROM bf_runs WHERE truck_id=? AND run_date=?',(tid,day)).fetchone()
                assigned={r['driver_id'] for r in db().execute("SELECT driver_id FROM bf_jobs WHERE truck_id=? AND scheduled_date=? AND status!='cancelled'",(tid,day)) if r['driver_id']}
                return (not run or not run['driver_id'] or run['driver_id']==g.user['id']) and (not assigned or assigned=={g.user['id']})
            previous=[r for r in previous if mine(r['truck_id'],r['scheduled_date'])]
        previous=[r for r in previous if state and r['state']==state]
        jobs=[j for j in jobs if state and j['state']==state and j['scheduled_date']==run_date]
        pending=db().execute("SELECT COUNT(*) FROM bf_jobs WHERE approval_status='pending' AND state=? AND scheduled_date=?",(state,run_date)).fetchone()[0]
        return render('drivers', section='driver', jobs=jobs,run_date=run_date,previous=previous,
            selected_state=state,pending=pending,**schedule_cards(db(),state,run_date,now()[:10],g.user))

    @app.post('/binflow/pickups/<int:job_id>/truck')
    @require('binflow_office')
    def bf_assign_truck(job_id):
        try:
            db().execute('BEGIN IMMEDIATE')
            j, t = job(job_id), truck(integer('truck_id'))
            if t['archived_at'] and j['truck_id'] != t['id']:
                raise ValueError('Choose an active truck. This vehicle is archived.')
            ensure_approved(j)
            if not j['schedule_live']:
                raise ValueError('Add this allocation to a week and approve its schedule before assigning a truck.')
            run = db().execute('SELECT departed_at,returned_at FROM bf_runs WHERE truck_id=? AND run_date=?',(t['id'],j['scheduled_date'])).fetchone()
            if j['truck_id'] != t['id'] and run and (run['departed_at'] or run['returned_at']):
                raise ValueError('This truck has already started its run for this date. Choose an unstarted run.')
            if j['status'] != 'scheduled':
                raise ValueError('Choose a truck before completing the client handover.')
            if j['state'] != run_operating_state(db(), t['id'], j['scheduled_date'], t['state']):
                raise ValueError('Choose a truck operating in this job’s state.')
            if j['schedule_week_id']:
                if db().execute('''SELECT 1 FROM bf_jobs WHERE truck_id=? AND scheduled_date=? AND id!=?
                    AND schedule_live=1 AND status!='cancelled' AND (driver_id IS NULL OR driver_id!=?)''',
                    (t['id'],j['scheduled_date'],j['id'],j['driver_id'])).fetchone() or db().execute('''SELECT 1 FROM bf_workdays
                    WHERE truck_id=? AND work_date=? AND finished_at IS NULL AND user_id!=?''',
                    (t['id'],j['scheduled_date'],j['driver_id'])).fetchone():
                    raise ValueError('This truck is assigned to another driver. Choose a compatible truck for the published week.')
            if j['truck_id'] != t['id'] and any(i['loaded_at'] or i['delivered_at'] or i['picked_up_at'] for i in items(job_id)):
                raise ValueError('This job has bins in movement. Unload any unused empties before changing trucks.')
            if j['truck_id'] != t['id']:
                ensure_run_unstarted(db(),j['truck_id'],j['scheduled_date'])
                ensure_run_unstarted(db(),t['id'],j['scheduled_date'])
                for tid in (j['truck_id'],t['id']):
                    schedule_changed(db(),tid,j['scheduled_date'],g.user['id'],(g.user['first_name']+' '+g.user['last_name']).strip(),now(),'Truck allocation changed: '+j['code'])
                db().execute('UPDATE bf_jobs SET truck_id=?,scan_mode=1,vehicle=? WHERE id=?', (t['id'],t['name'],job_id))
                for i in items(job_id):
                    event(i['bin_id'], 'Truck assigned', job_id, notes=t['name'])
            if j['schedule_week_id']:
                db().execute('''INSERT INTO bf_runs(truck_id,run_date,driver_id) VALUES(?,?,?)
                    ON CONFLICT(truck_id,run_date) DO UPDATE SET driver_id=excluded.driver_id''',
                    (t['id'],j['scheduled_date'],j['driver_id']))
            return success('Ready to scan.', 'bf_truck', truck_id=t['id'], job=job_id)
        except ValueError as error:
            return failure(error, 'bf_job', job_id=job_id)

    @app.get('/binflow/driver/<int:truck_id>')
    @access
    def bf_truck(truck_id):
        selected = request.args.get('job', type=int)
        j = job(selected) if selected else None
        if j and j['truck_id'] != truck_id:
            abort(404)
        run_date = j['scheduled_date'] if j else request.args.get('date',now()[:10])
        check_owner(db(),truck_id,run_date,g.user)
        return redirect(url_for('bf_run',truck_id=truck_id,date=run_date))

    @app.get('/binflow/driver/<int:truck_id>/state')
    @access
    def bf_truck_state(truck_id):
        data = snapshot(truck_id, request.args.get('job', type=int))
        return jsonify(html=render_template('binflow/driver_stock.html', **data))

    @app.post('/binflow/driver/<int:truck_id>/scan')
    @access
    def bf_truck_scan(truck_id, guided_job=None, guided_action=None, guided_date=None, scanned_code=None, qr_token=None):
        jid = guided_job or request.form.get('job_id', type=int)
        wants_json = bool(guided_job) or request.headers.get('Accept') == 'application/json'
        try:
            db().execute('BEGIN IMMEDIATE')
            previous = device_scans.previous(db())
            if previous is not None:
                db().rollback()
                return previous
            t, j = truck(truck_id), job(jid or integer('job_id'))
            if request.form.get('device_scan_id') and (
                request.form.get('date') != j['scheduled_date']
                or request.form.get('truck_id', type=int) != truck_id
            ):
                raise ValueError('The scheduled truck or run date changed. Review this scan.')
            ensure_approved(j)
            check_owner(db(),truck_id,j['scheduled_date'],g.user)
            if guided_date and guided_date != j['scheduled_date']:
                raise ValueError('This stop is not on the selected run date.')
            if guided_date and request.form.get('device_scan_id') and request.form.get('scan_step'):
                current_run = run_data(db(),truck_id,guided_date,g.user['id'],driver_today(db(),g.user,now()))
                valid_steps = {current_run['step_key']}
                if guided_action=='load' and current_run['stage']=='load':
                    # Queued scans from the previous client-by-client loading screen.
                    for stop in current_run['jobs']:
                        valid_steps.update((f"load:{stop['id']}",f"load:warehouse-{stop['warehouse_id']}"))
                if request.form['scan_step'] not in valid_steps:
                    raise ValueError('The active stop or run step changed. Review this scan.')
            if j['truck_id'] != truck_id or not j['scan_mode']:
                raise ValueError('This job is not assigned to this truck. Choose the correct job or truck.')
            if j['status'] == 'cancelled':
                raise ValueError('This job has been cancelled.')
            action = guided_action or text_field('action')
            columns = {'load':'loaded_at', 'deliver':'delivered_at', 'collect':'picked_up_at', 'return':'returned_at'}
            if action not in (*columns, 'unload'):
                raise ValueError('Choose a scan action.')
            value = scanned_code or text_field('code', 1000)
            if value.startswith(('https://', 'http://')):
                value = urlparse(value).path.rstrip('/').split('/')[-1]
            stock = bins('b.code=? COLLATE NOCASE OR b.token=?', (value, value))
            if not stock:
                raise ValueError('Bin not found. Scan its QR label or enter the BF number.')
            b = stock[0]
            i = db().execute('SELECT * FROM bf_job_bins WHERE job_id=? AND bin_id=?', (j['id'],b['id'])).fetchone()
            if action in ('load','deliver','unload') and rollout.planned(db(),j['id']):
                duplicate, detail = rollout.scan(db(),j,b,action,g.user,driver_today(db(),g.user,now()),now(),event)
                message = f'{b["code"]} — {detail}'
            else:
                substitution = ''
                if action=='load' and not i:
                    substitution = substitute_empty(db(),j,b,g.user,driver_today(db(),g.user,now()),now(),event)
                    b = bins('b.id=?',(b['id'],))[0]
                    i = db().execute('SELECT * FROM bf_job_bins WHERE job_id=? AND bin_id=?',(j['id'],b['id'])).fetchone()
                if not i:
                    raise ValueError(f'{b["code"]} is not allocated to this client stop. Check the selected job.')
                if (i['direction']=='deliver') != (action in ('load', 'deliver', 'unload')):
                    raise ValueError('This bin is allocated for a different movement. Check the scan action.')
                # A repeated request is an acknowledgement, never a second movement (even after later steps).
                duplicate = bool(action != 'unload' and i[columns[action]])
                if action == 'unload' and not i['loaded_at'] and not i['delivered_at'] and b['location_id']==j['warehouse_id'] and b['status']=='empty':
                    duplicate = True
                if duplicate:
                    message = f'{b["code"]} — already scanned for this step. Stock unchanged.'
                else:
                    guard_movement(db(),j,action,g.user,driver_today(db(),g.user,now()))
                    if b['reserved_job'] != j['id'] or b['state'] != j['state']:
                        raise ValueError('The bin allocation changed. Refresh the job before scanning.')
                    if action in ('load','deliver','collect','unload') and j['status'] != 'scheduled':
                        raise ValueError('The client handover is already complete. This movement is closed.')
                    origin, target, from_truck, to_truck = None, None, None, None
                    if action == 'load':
                        if b['archived'] or b['service_status']!='in_service':
                            raise ValueError('Scan an in-service empty bin.')
                        if b['status'] != 'empty' or b['location_id'] != j['warehouse_id'] or b['truck_id']:
                            raise ValueError('This empty bin is not at the selected warehouse.')
                        status, load, target_truck = 'transit', 'empty', truck_id
                        origin, to_truck = j['warehouse_id'], truck_id
                        label = 'Empty bin scanned onto truck'
                    elif action == 'deliver':
                        if not i['loaded_at'] or b['truck_id'] != truck_id or b['truck_load'] != 'empty':
                            raise ValueError('Scan this empty bin onto this truck at the warehouse first.')
                        status, load, target_truck = 'at_client', None, None
                        target, from_truck = j['site_id'], truck_id
                        label = 'Empty bin scanned to client'
                    elif action == 'collect':
                        material = confirm_pickup_material(db(),i['id'],request.form.get('material_id',type=int))
                        if b['location_id'] != j['site_id'] or b['status'] not in ('at_client','full') or b['truck_id']:
                            raise ValueError('This bin is not at the selected client site.')
                        status, load, target_truck = 'transit', 'full', truck_id
                        origin, to_truck = j['site_id'], truck_id
                        label = 'Full bin scanned onto truck at client'
                    elif action == 'return':
                        if not j['collected_at'] or j['status'] not in ('collected','received'):
                            raise ValueError('Finish the client handover before scanning the warehouse return.')
                        if not i['picked_up_at'] or b['truck_id'] != truck_id or b['truck_load'] != 'full':
                            raise ValueError('This full bin is not on this truck. Scan its client pickup first.')
                        status, load, target_truck = 'received', None, None
                        target, from_truck = j['warehouse_id'], truck_id
                        label = 'Full bin scanned into warehouse; weight pending'
                    else:
                        if i['delivered_at'] or b['truck_id'] != truck_id or b['truck_load'] != 'empty':
                            raise ValueError('Only unused empty bins on this truck can be unloaded.')
                        status, load, target_truck = 'empty', None, None
                        target, from_truck = j['warehouse_id'], truck_id
                        label = 'Unused empty bin unloaded at warehouse'
                    from binflow_reports import begin_current, finish_scan
                    timing_stamp = now()
                    begin_current(db(),g.user,truck_id,j['scheduled_date'],timing_stamp,basis='partial')
                    db().execute('UPDATE bf_bins SET location_id=?,truck_id=?,truck_load=?,status=? WHERE id=?',
                                 (target,target_truck,load,status,b['id']))
                    column = columns.get(action, 'loaded_at')
                    db().execute(f'UPDATE bf_job_bins SET {column}=? WHERE id=?', (None if action=='unload' else now(),i['id']))
                    event(b['id'], label, j['id'], origin, target, notes='Material confirmed at client pickup · '+material if action=='collect' else substitution,
                          from_truck=from_truck, to_truck=to_truck)
                    if action == 'return' and not db().execute("SELECT 1 FROM bf_job_bins WHERE job_id=? AND direction='collect' AND returned_at IS NULL", (j['id'],)).fetchone():
                        db().execute("UPDATE bf_jobs SET status='received',received_at=? WHERE id=?", (now(),j['id']))
                    if action == 'collect':
                        db().execute('UPDATE bf_jobs SET pod_version=pod_version+1 WHERE id=?', (j['id'],))
                        pickup_requests(db(),j['id'],b['id'],(g.user['first_name']+' '+g.user['last_name']).strip(),now())
                    if action in ('deliver','collect'):
                        from binflow_journey import complete_scanned_client
                        complete_scanned_client(db(),j,g.user,now())
                    if action == 'return':
                        mark_returned(db(),truck_id,j['scheduled_date'],now())
                    finish_scan(db(),g.user,j,action,timing_stamp)
                    message = f'{b["code"]} — {label.lower()}.'
                    if action=='load':
                        message += f" {j['client_name']} · {j['site_name']}"
            device_scans.record(db(), now())
            db().commit()
            if qr_token:
                target = dict(token=qr_token, movement={'load':'load','collect':'pickup','deliver':'delivery'}[action], job=j['id'])
                if request.headers.get('Accept') == 'application/json':
                    return jsonify(ok=True, message=message, duplicate=duplicate, redirect=url_for('bf_qr_driver', **target))
                return success(message, 'bf_qr_driver', **target)
            if guided_job:
                data=run_data(db(),truck_id,guided_date,g.user['id'],driver_today(db(),g.user,now()))
                return jsonify(ok=True,message=message,duplicate=duplicate,stage=data['stage'],step_key=data['step_key'],remaining=data['remaining'],
                               version=data['run']['accepted_manifest'] if action=='load' and data['acceptance_ok'] else None,
                               redirect=url_for('bf_run',truck_id=truck_id,date=guided_date),html=render_template('binflow/run_bins.html',**data))
            if wants_json:
                return jsonify(ok=True, message=message, duplicate=duplicate,
                    html=render_template('binflow/driver_stock.html', **snapshot(truck_id, j['id'])))
            return success(message, 'bf_truck', truck_id=truck_id, job=j['id'])
        except ValueError as error:
            db().rollback()
            if qr_token and request.headers.get('Accept') != 'application/json':
                return failure(error,'bf_qr_driver',token=qr_token,movement={'load':'load','collect':'pickup','deliver':'delivery'}.get(guided_action,'delivery'),job=jid)
            if wants_json:
                return jsonify(ok=False, message=str(error)), 409
            return failure(error, 'bf_truck', truck_id=truck_id, job=jid)

    app.extensions['bf_scan'] = bf_truck_scan


def booking_trucks(conn, state, day):
    active = conn.execute('SELECT id,name,state FROM bf_trucks WHERE archived_at IS NULL ORDER BY name')
    return [t for t in active if run_operating_state(conn,t['id'],day,t['state'])==state]


def booking_truck(conn, tid, state, day, driver):
    truck = next((t for t in booking_trucks(conn,state,day) if str(t['id'])==str(tid)), None)
    if not truck: raise ValueError('Choose an active truck operating in the site’s state.')
    ensure_run_unstarted(conn,truck['id'],day)
    owners = {r[0] for r in conn.execute("""SELECT driver_id FROM bf_runs WHERE truck_id=?1 AND run_date=?2
        UNION SELECT user_id FROM bf_workdays WHERE truck_id=?1 AND work_date=?2 AND finished_at IS NULL
        UNION SELECT driver_id FROM bf_jobs WHERE truck_id=?1 AND scheduled_date=?2 AND status!='cancelled'
        AND approval_status IN ('approved','pending')""",(truck['id'],day)) if r[0]}
    if len(owners)>1 or (owners and driver and str(driver) not in {str(uid) for uid in owners}):
        raise ValueError('That truck already has another driver on this date. Choose its assigned driver or a different truck.')
    return truck, driver or next(iter(owners),None)
