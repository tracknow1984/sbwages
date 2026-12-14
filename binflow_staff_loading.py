"""A loading-only view for staff helping a driver at their depot."""
import sqlite3
from collections import Counter
from urllib.parse import urlparse

from flask import abort, flash, g, jsonify, redirect, render_template, request, session, url_for

import binflow_offline_scans as device_scans
from binflow_driver import load_empty
from binflow_driver_calendar import local_date
from binflow_permissions import WORKING_STATES, eligible_driver, is_office
from binflow_rollout_stock import loading_match
from binflow_runs import run_data


def can_load():
    # Employee profiles such as labour need only this action, never driver or office access.
    user = g.get('user')
    return bool(user and (is_office(user) or (user['role']=='employee' and user['working_state'] in WORKING_STATES))
                and not (g.get('bf_demo_token') or g.get('live_cycle') or session.get('testdriver_version')))


def open_trucks(conn, stamp, day_id=None):
    state = None if is_office(g.user) else g.user['working_state']
    for day in conn.execute("""SELECT w.id,w.user_id,w.truck_id,w.work_date,w.state,t.name
            FROM bf_workdays w JOIN bf_trucks t ON t.id=w.truck_id
            JOIN bf_runs r ON r.truck_id=w.truck_id AND r.run_date=w.work_date
            WHERE w.finished_at IS NULL AND w.route_closed_at IS NULL AND t.archived_at IS NULL
              AND r.departed_at IS NULL AND r.returned_at IS NULL AND r.driver_id=w.user_id
              AND r.accepted_by=w.user_id AND r.accepted_at IS NOT NULL
              AND (:state IS NULL OR w.state=:state) AND (:day IS NULL OR w.id=:day)
              AND NOT EXISTS(SELECT 1 FROM bf_live_cycle WHERE truck_id=t.id) ORDER BY w.state,t.name""",
            dict(state=state,day=day_id)):
        truck, date, uid = day['truck_id'],day['work_date'],day['user_id']
        if (date!=local_date(stamp,day['state']).isoformat() or not eligible_driver(conn,uid,day['state'])):
            continue
        data = run_data(conn,truck,date,uid,date)
        if (data['stage'] not in ('load','ready') or data['operating_state']!=day['state']
                or not data['passed'] or data['hold'] or not data['acceptance_ok'] or not data['clock_ready']
                or any(j['state']!=day['state'] or j['driver_id'] not in (uid,None) for j in data['jobs'])):
            continue
        yield day, data


def totals(data):
    return Counter((r['warehouse_name'],r['size_name']) for r in data['scan_rows'])


def register(app, db, bins, event, now, render):
    app.jinja_env.globals['can_load_truck'] = can_load

    @app.get('/binflow/load-truck')
    @app.route('/binflow/load-truck/<int:day_id>',methods=['GET','POST'])
    def bf_staff_loading(day_id=None):
        if not can_load():
            abort(403)
        conn = db()
        writing = request.method=='POST'
        json_request = request.headers.get('Accept')=='application/json'
        if day_id is None:
            trucks = [dict(day,remaining=data['remaining']) for day,data in open_trucks(conn,now())
                      if data['stage']=='load']
            return render('staff_loading',trucks=trucks)
        try:
            if writing:
                conn.execute('BEGIN IMMEDIATE')
                previous = device_scans.previous(conn)
                if previous is not None:
                    conn.rollback()
                    return previous
            stamp = now()
            choice = next(open_trucks(conn,stamp,day_id),None)
            if not choice:
                raise ValueError('This truck is no longer open for loading. Check with the driver.')
            day, data = choice
            if not writing:
                if json_request:
                    return jsonify(html=render_template('binflow/loading_totals.html',needed=totals(data)))
                return render('staff_loading',day=day,needed=totals(data))
            truck, date = day['truck_id'], day['work_date']
            if (request.form.get('action')!='load' or request.form.get('truck_id',type=int)!=truck
                    or request.form.get('date')!=date):
                raise ValueError('Choose the truck again before loading.')
            code = request.form.get('code','').strip()[:1000]
            if code.startswith(('https://','http://')):
                code = urlparse(code).path.rstrip('/').split('/')[-1]
            stock = bins('b.code=? COLLATE NOCASE OR b.token=?',(code,code)) if code else []
            if not stock or stock[0]['state']!=day['state']:
                raise ValueError('Scan an empty bin from this warehouse.')
            b = stock[0]
            duplicate = b['truck_id']==truck and b['truck_load']=='empty'
            if not duplicate:
                row = loading_match(data,b)
                job = next((j for j in data['jobs'] if row and row['job_id']==j['id']),None)
                if not job or not job['scan_mode']:
                    raise ValueError('Check the warehouse and the remaining sizes for this truck.')
                driver = conn.execute('SELECT * FROM users WHERE id=?',(day['user_id'],)).fetchone()
                duplicate, _ = load_empty(conn,job,b,driver,g.user,stamp,event)
                data = run_data(conn,truck,date,driver['id'],date)
            message = b['code'] + (' already on ' if duplicate else ' loaded onto ') + day['name'] + '.'
            device_scans.record(conn,stamp)
            html = render_template('binflow/loading_totals.html',needed=totals(data))
            conn.commit()
            if json_request:
                return jsonify(ok=True,duplicate=duplicate,message=message,html=html,stage=data['stage'],
                               redirect=url_for('bf_staff_loading',day_id=day_id))
            flash(message,'success')
            return redirect(url_for('bf_staff_loading',day_id=day_id))
        except (ValueError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            message = str(exc) if isinstance(exc,ValueError) else 'Stock changed. Refresh the list and check this bin.'
            if json_request:
                return jsonify(ok=False,message=message),409
            flash(message,'error')
            return redirect(url_for('bf_staff_loading',day_id=day_id if writing else None))
