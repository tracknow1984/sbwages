"""Load tomorrow's rollout empties as retained stock on today's returned truck."""
import sqlite3
from datetime import timedelta
from urllib.parse import urlparse

from flask import flash, g, jsonify, make_response, redirect, render_template, request, url_for

import binflow_offline_scans as device_scans

from binflow_acceptance import ensure_run_unstarted
from binflow_day_close import closure
from binflow_driver_calendar import driver_only, local_date
from binflow_permissions import can_view_run, state_scope
from binflow_rollout_stock import pending_rows, receive
from binflow_runs import run_data
from binflow_workday import active_workday, finish_blockers


def context(conn, user, today):
    day = active_workday(conn, user['id'])
    if not day or not day['truck_id'] or day['work_date'] != today.isoformat() or day['route_closed_at']:
        raise ValueError('Use this option after returning to the warehouse and before finishing your shift.')
    truck, when, uid = day['truck_id'], day['work_date'], user['id']
    if day['state'] != state_scope(user) or not can_view_run(conn, user, truck, when, include_available=False):
        raise ValueError('Check today’s truck assignment with dispatch.')
    data = run_data(conn, truck, when, uid, when)
    if (data['stage'] not in ('weighing','signoff','done') or not data['run']['returned_at']
            or data['run']['driver_id'] != uid or not data['passed'] or data['hold'] or finish_blockers(conn, day)):
        raise ValueError('Complete today’s warehouse return and end any break before loading.')
    depot = conn.execute("""SELECT a.warehouse_id,w.name FROM bf_run_depot_arrivals a
        JOIN bf_locations w ON w.id=a.warehouse_id WHERE a.truck_id=? AND a.run_date=? AND a.driver_id=?
        AND w.state=? ORDER BY a.arrived_at DESC,a.rowid DESC LIMIT 1""",(truck,when,uid,day['state'])).fetchone()
    if not depot:
        raise ValueError('Confirm warehouse arrival first.')
    return dict(day=day, truck=data['truck'], depot=depot, target=(today+timedelta(days=1)).isoformat())


def manifest(conn, ctx, user):
    day, target, depot = ctx['day'], ctx['target'], ctx['depot']['warehouse_id']
    truck = day['truck_id']
    loads = conn.execute("""SELECT l.*, b.code,b.size_id,z.name AS size_name FROM bf_rollout_loads l
        JOIN bf_bins b ON b.id=l.bin_id AND b.truck_id=l.truck_id JOIN bf_sizes z ON z.id=b.size_id
        WHERE l.truck_id=? AND l.retained_on<? AND l.delivered_at IS NULL AND l.returned_at IS NULL
        AND b.truck_load='empty' AND b.status='transit' AND b.location_id IS NULL
        ORDER BY b.code""",(truck,target)).fetchall()
    # A dispatch change can stop more loading. Always keep today's physical returns available.
    ctx['scanned'] = [l for l in loads if l['preloaded_for']==target and l['run_date']==day['work_date']
                      and l['warehouse_id']==depot]
    ctx['needed'] = {}
    ctx['reason'] = ''
    if (closure(conn,day['state'],target) or ctx['truck']['archived_at']
            or not can_view_run(conn,user,truck,target,include_available=False)
            or conn.execute('SELECT 1 FROM bf_workdays WHERE truck_id=? AND work_date=?',(truck,target)).fetchone()):
        ctx['reason'] = 'No open run assigned to you on this truck tomorrow.'
        return
    try:
        ensure_run_unstarted(conn,truck,target)
    except ValueError:
        ctx['reason'] = 'Tomorrow’s run has already started. Check with dispatch.'
        return
    for slot in pending_rows(conn,truck,target,loads):
        if slot['warehouse_id'] == depot:
            size = ctx['needed'].setdefault(slot['size_id'],dict(name=slot['size_name'],total=0,loaded=0))
            size['total'] += 1
            size['loaded'] += int(bool(slot['loaded_at']))
    if not ctx['needed']:
        ctx['reason'] = 'No rollout empties are scheduled from this warehouse for tomorrow.'


def record(conn, ctx, form, stamp, event):
    day, target = ctx['day'], ctx['target']
    truck, depot = day['truck_id'], ctx['depot']['warehouse_id']
    if form.get('day_id') != str(day['id']) or form.get('target') != target or form.get('truck_id') != str(truck):
        raise ValueError('The shift or truck changed. Reopen Load for tomorrow.')
    value = form.get('code','').strip()[:1000]
    if value.startswith(('http://','https://')):
        value = urlparse(value).path.rstrip('/').split('/')[-1]
    b = conn.execute('SELECT * FROM bf_bins WHERE code=? COLLATE NOCASE OR token=?',(value,value)).fetchone()
    if not value or not b:
        raise ValueError('Scan a valid bin ID.')
    existing = next((l for l in ctx['scanned'] if l['bin_id']==b['id']),None)
    if form.get('action') == 'undo':
        if not existing or str(existing['id']) != form.get('load_id'):
            raise ValueError('This scan has changed. Refresh the list.')
        receive(conn, existing, stamp, event)
        return b['code'] + ' returned to the warehouse.', False
    if form.get('action') != 'load':
        raise ValueError('Choose a valid loading action.')
    if existing:
        return b['code'] + ' is already on this truck.', True
    if ctx['reason']:
        raise ValueError(ctx['reason'])
    if (b['state']!=day['state'] or b['archived'] or b['service_status']!='in_service'
            or b['status']!='empty' or b['location_id']!=depot or b['truck_id']
            or conn.execute('SELECT 1 FROM bf_job_bins WHERE bin_id=? AND active=1',(b['id'],)).fetchone()):
        raise ValueError('Scan an available, in-service empty at this warehouse.')
    size = ctx['needed'].get(b['size_id'])
    if not size or size['loaded'] >= size['total']:
        raise ValueError('No more bins of this size are needed for tomorrow’s rollout.')
    conn.execute("""INSERT INTO bf_rollout_loads(bin_id,truck_id,run_date,warehouse_id,loaded_at,retained_on,preloaded_for)
        VALUES(?,?,?,?,?,?,?)""",(b['id'],truck,day['work_date'],depot,stamp,day['work_date'],target))
    conn.execute("UPDATE bf_bins SET location_id=NULL,truck_id=?,truck_load='empty',status='transit' WHERE id=?",
                 (truck,b['id']))
    event(b['id'],'Rollout empty preloaded',origin=depot,to_truck=truck,notes='For '+target)
    return b['code'] + ' loaded for tomorrow.', False


def register_preload(app, db, access, render, now, event):
    @app.route('/binflow/driver/preload',methods=['GET','POST'])
    @access
    def bf_driver_preload():
        conn = db()
        driver_only(conn)
        writing = request.method == 'POST'
        if writing:
            conn.execute('BEGIN IMMEDIATE')
            previous = device_scans.previous(conn)
            if previous is not None:
                conn.rollback()
                return previous
        stamp = now()
        today = local_date(stamp,state_scope(g.user))
        try:
            ctx = context(conn,g.user,today)
            manifest(conn,ctx,g.user)
            if writing:
                message, duplicate = record(conn,ctx,request.form,stamp,event)
                manifest(conn,ctx,g.user)
                html = render_template('binflow/preload_stock.html', **ctx)
                device_scans.record(conn, stamp)
                conn.commit()
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify(ok=True,message=message,duplicate=duplicate,html=html)
                flash(message)
                return redirect(url_for('bf_driver_preload'))
        except (ValueError, sqlite3.IntegrityError) as exc:
            error = str(exc) if isinstance(exc,ValueError) else 'Stock changed. Refresh and check the bin.'
            if writing:
                conn.rollback()
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify(ok=False,message=error),409
            ctx = dict(error=error,target=(today+timedelta(days=1)).isoformat())
        response = make_response(render('preload',driver_mode=True,journey_mode=True,action='load',**ctx))
        response.headers['Cache-Control']='private, no-store'
        return response
