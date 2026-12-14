"""Audited admin unlocks and conservative resets of unused driver clocks."""
import hashlib
import json
import secrets
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from flask import abort, flash, g, redirect, render_template, request, url_for

from binflow_permissions import workspaces
from binflow_workday import matching_day_unlock
from work_weeks import profile_end, profile_start, saved_period


ZONES = {'NSW': 'Australia/Sydney', 'ACT': 'Australia/Sydney', 'VIC': 'Australia/Melbourne',
         'QLD': 'Australia/Brisbane', 'SA': 'Australia/Adelaide', 'WA': 'Australia/Perth',
         'TAS': 'Australia/Hobart', 'NT': 'Australia/Darwin'}
CHILDREN = ('bf_step_timings', 'bf_rest_breaks', 'bf_workday_events', 'bf_workday_entries')


def now():
    return datetime.now(timezone.utc)


def local_date(person, current=None):
    return (current or now()).astimezone(ZoneInfo(ZONES.get(person['working_state'], 'Australia/Brisbane'))).date()


def rows(conn, sql, args=()):
    return [dict(row) for row in conn.execute(sql, args)]


def review(conn, person, work_date, current=None):
    """Read everything that can permit or block this one employee/date action."""
    current = current or now()
    uid = person['id']
    selected = date.fromisoformat(work_date)
    today = local_date(person, current)
    records = {'bf_workdays': rows(conn, 'SELECT * FROM bf_workdays WHERE user_id=? AND work_date=?', (uid, work_date))}
    day = records['bf_workdays'][0] if records['bf_workdays'] else None
    for table in CHILDREN:
        records[table] = rows(conn, f'SELECT * FROM {table} WHERE workday_id=? ORDER BY rowid', (day['id'],)) if day else []
    records['entries'] = rows(conn, 'SELECT * FROM entries WHERE user_id=? AND work_date=?', (uid, work_date))
    entry = records['entries'][0] if records['entries'] else None
    records['sheets'] = rows(conn, 'SELECT * FROM sheets WHERE id=?', (entry['sheet_id'],)) if entry else rows(
        conn, 'SELECT * FROM sheets WHERE user_id=? AND week_end=?', (uid, profile_end(selected, person['work_week']).isoformat()))
    sheet = records['sheets'][0] if records['sheets'] else None
    records['entry_audit'] = rows(conn, 'SELECT * FROM entry_audit WHERE user_id=? AND work_date=? ORDER BY id', (uid, work_date))
    context = {
        'person': {key: person[key] for key in ('id', 'auth_version', 'status', 'working_state', 'business_role', 'extra_business_roles', 'work_week')},
        'payments': rows(conn, 'SELECT * FROM payments WHERE sheet_id=? ORDER BY id', (sheet['id'],)) if sheet else [],
        'active_days': rows(conn, 'SELECT * FROM bf_workdays WHERE user_id=? AND finished_at IS NULL ORDER BY id', (uid,)),
        'payroll_links': rows(conn, '''SELECT e.*,d.user_id FROM bf_workday_entries e JOIN bf_workdays d ON d.id=e.workday_id
            WHERE (d.user_id=? OR e.sheet_id=?) AND e.work_date=? ORDER BY e.workday_id''',
                              (uid, sheet['id'] if sheet else None, work_date)),
        'closures': rows(conn, 'SELECT * FROM bf_manual_day_closures WHERE state=? AND work_date=?',
                         ((day['state'] if day and day['state'] else person['working_state']), work_date)),
    }
    blockers = []
    action = None
    remove_entry = False
    if person['status'] != 'active' or 'driver' not in workspaces(person):
        blockers.append('This staff member needs active driver access before starting a driver day.')
    if selected > today:
        blockers.append('A future driver day cannot be reset. Select the current local date or an existing day.')
    if context['closures']:
        blockers.append('This state day has been closed by admin. A personal reset cannot reopen the state schedule.')
    other_active = [row for row in context['active_days'] if not day or row['id'] != day['id']]
    if other_active:
        blockers.append('Another driver day is still open. Record its actual finish through the timesheet correction before starting again.')
    if entry and not sheet:
        blockers.append('This entry is missing its saved timesheet. The office must review the payroll link.')
    if sheet:
        start, end, _ = saved_period(sheet)
        if sheet['user_id'] != uid or not start <= selected <= end:
            blockers.append('The saved timesheet period needs an office review.')
        if sheet['archived_at'] or context['payments']:
            blockers.append('This timesheet is archived or paid. Its payroll record must be kept.')
    elif not profile_start(profile_end(selected, person['work_week']), person['work_week']) <= selected <= profile_end(selected, person['work_week']):
        blockers.append('This date is outside the staff member’s work-week profile.')

    if not day:
        occupied = entry and any(entry[key] for key in ('start_time', 'finish_time', 'units', 'lunch_units', 'committed_at'))
        if occupied:
            if not (sheet and sheet['status'] == 'draft' and matching_day_unlock(conn, entry)):
                action = 'unlock'
        elif sheet and sheet['status'] != 'draft':
            blockers.append('The timesheet period is submitted. Review it before starting a driver clock.')
    else:
        action = 'reset'
        if day['finished_at'] or day['finish_received_at'] or day['phone_finished_at']:
            blockers.append('This driver day has already finished. Use the timesheet correction to review its recorded hours.')
        if day.get('route_closed_at'):
            blockers.append('This driver route has been closed. Its completed history must be kept.')
        if day['break_started_at'] or day['break_finished_at'] or records['bf_rest_breaks']:
            blockers.append('This day contains a recorded break. Record the actual finish or correct its hours instead.')
        if day['notes']:
            blockers.append('This day contains saved work notes. Keep the record and review its hours instead.')
        if records['bf_step_timings']:
            blockers.append('This day has recorded operational timing. Continue or reconcile the existing day.')
        if any(event['action'] not in ('Day started', 'Daily overview accepted', 'Vehicle selected') for event in records['bf_workday_events']):
            blockers.append('This day has progressed beyond an unused start. Review its work history instead.')

        truck = day['truck_id']
        args = (work_date, uid, truck)
        context['runs'] = rows(conn, 'SELECT * FROM bf_runs WHERE run_date=? AND (driver_id=? OR truck_id=?) ORDER BY truck_id', args)
        context['acceptance'] = rows(conn, 'SELECT * FROM bf_run_acceptance_history WHERE run_date=? AND (user_id=? OR truck_id=?) ORDER BY id', args)
        context['arrivals'] = rows(conn, 'SELECT * FROM bf_run_depot_arrivals WHERE run_date=? AND (driver_id=? OR truck_id=?) ORDER BY truck_id,warehouse_id', args)
        context['inspections'] = rows(conn, '''SELECT * FROM bf_run_inspections WHERE inspection_date BETWEEN ? AND ?
            AND (driver_id=? OR truck_id=?) ORDER BY id''', (work_date, today.isoformat(), uid, truck))
        context['jobs'] = rows(conn, 'SELECT * FROM bf_jobs WHERE scheduled_date=? AND (driver_id=? OR truck_id=?) ORDER BY id', args)
        job_ids = [job['id'] for job in context['jobs']]
        placeholders = ','.join('?' for _ in job_ids)
        context['items'] = rows(conn, f'SELECT * FROM bf_job_bins WHERE job_id IN ({placeholders}) ORDER BY id', job_ids) if job_ids else []
        context['rollout'] = rows(conn, 'SELECT * FROM bf_rollout_loads WHERE truck_id=? AND run_date=? ORDER BY id', (truck, work_date)) if truck else []
        context['stock'] = rows(conn, 'SELECT id,truck_id,truck_load,status FROM bf_bins WHERE truck_id=? ORDER BY id', (truck,)) if truck else []
        if context['inspections']:
            blockers.append('A vehicle prestart is on record. Keep the inspection and reconcile the existing day.')
        if context['acceptance'] or any(any(run.get(key) for key in ('accepted_at', 'accepted_by', 'departed_at', 'returned_at', 'test_prestart_at', 'manifest_confirmed_at')) for run in context['runs']):
            blockers.append('A run has been accepted or started. Its schedule and progress must be kept.')
        if context['arrivals'] or context['rollout'] or context['stock']:
            blockers.append('Depot activity or truck stock is on record. Finish or reconcile the existing run.')
        if any(run['driver_id'] not in (None, uid) for run in context['runs']) or any(job['driver_id'] not in (None, uid) for job in context['jobs']):
            blockers.append('This vehicle or dated allocation is shared with another driver.')
        job_progress = ('collected_at', 'received_at', 'completed_at', 'driver_arrived_at', 'pod_signed_at',
                        'pod_signature', 'pod_snapshot', 'signature', 'photo', 'confirmation')
        item_progress = ('loaded_at', 'delivered_at', 'picked_up_at', 'returned_at', 'weighed_at')
        if any(job['status'] in ('collected', 'received', 'complete') or any(job.get(key) for key in job_progress) for job in context['jobs']) or any(any(item.get(key) for key in item_progress) for item in context['items']):
            blockers.append('A docket contains recorded work, bin movements or a POD. Those records must be kept.')

        links = records['bf_workday_entries']
        if len(links) != 1 or links[0]['work_date'] != work_date or not entry or not sheet or links[0]['sheet_id'] != sheet['id']:
            blockers.append('The driver clock has shared or missing payroll links. Review the timesheet before changing it.')
        elif sheet['status'] != 'draft':
            blockers.append('The linked timesheet is submitted. Keep this driver clock and review the timesheet.')
        elif links[0]['unlock_id']:
            if matching_day_unlock(conn, entry) != links[0]['unlock_id']:
                blockers.append('The existing saved hours changed after the unlock. Review the timesheet again.')
        else:
            untouched = (entry['start_time'] == links[0]['start_time']
                         and not any(entry[key] for key in ('finish_time', 'units', 'lunch_units', 'committed_at', 'activity', 'last_updated_at'))
                         and entry['first_logged_by'] == uid and entry['last_updated_by'] is None
                         and not records['entry_audit']
                         and all(link['workday_id'] == day['id'] for link in context['payroll_links']))
            if untouched:
                remove_entry = True
            else:
                blockers.append('The timesheet contains entered, corrected or shared hours. Keep those hours and use the correction screen.')

    # Guard state is included so an admin must review any intervening work or payroll change.
    records['context'] = context
    payload = json.dumps(records, sort_keys=True, separators=(',', ':'), default=lambda value: {'hex': value.hex()} if isinstance(value, bytes) else str(value))
    version = hashlib.sha256((work_date + payload).encode()).hexdigest()
    return dict(work_date=work_date, today=today.isoformat(), zone=ZONES.get(person['working_state'], 'Australia/Brisbane'),
                workday=day, entry=entry, sheet=sheet, blockers=list(dict.fromkeys(blockers)), action=action,
                remove_entry=remove_entry, records=records, payload=payload, version=version,
                ready=not blockers and action is None, other_active=other_active)


def register(app, db, require):
    with app.app_context(), db() as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS bf_staff_day_resets (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), work_date TEXT NOT NULL,
            workday_id INTEGER, admin_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL,
            reason TEXT NOT NULL, saved_at TEXT NOT NULL, records TEXT NOT NULL)''')

    @app.get('/admin/binflow/driver-control')
    @require('admin')
    def bf_driver_control():
        people = [p for p in db().execute("SELECT * FROM users WHERE role='employee' AND status='active' ORDER BY working_state,username") if 'driver' in workspaces(p)]
        return render_template('staff_driver_control.html', tab='staff', people=people)

    @app.post('/admin/staff/<int:user_id>/binflow-force-logout')
    @require('admin')
    def bf_driver_force_logout(user_id):
        conn = db()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            person = conn.execute("SELECT * FROM users WHERE id=? AND role='employee' AND status='active'", (user_id,)).fetchone()
            if not person or 'driver' not in workspaces(person):
                abort(404)
            reason = request.form.get('reason', '').strip()
            if not reason or len(reason)>1000 or request.form.get('confirm')!='yes':
                abort(400, 'Record a reason and confirm the logout.')
            if request.form.get('auth_version', type=int)!=person['auth_version']:
                abort(409, 'The account changed. Review the driver again.')
            stamp = now()
            conn.execute("""INSERT INTO bf_staff_day_resets(user_id,work_date,workday_id,admin_id,action,reason,saved_at,records)
                VALUES(?,?,NULL,?,'logout',?,?,?)""", (user_id, local_date(person,stamp).isoformat(), g.user['id'], reason, stamp.isoformat(), json.dumps({'auth_version':person['auth_version']})))
            conn.execute('UPDATE users SET auth_version=auth_version+1 WHERE id=?', (user_id,))
        flash('Driver sessions revoked. All devices using this account must sign in again. Work and payroll records were not changed.', 'success')
        return redirect(url_for('bf_driver_control'),303)

    @app.route('/admin/staff/<int:user_id>/binflow-day-reset', methods=['GET', 'POST'])
    @require('admin')
    def staff_binflow_day_reset(user_id):
        conn = db()
        error = None
        status = 200
        with conn:
            if request.method == 'POST':
                conn.execute('BEGIN IMMEDIATE')
            person = conn.execute("SELECT * FROM users WHERE id=? AND role='employee'", (user_id,)).fetchone()
            if not person:
                abort(404)
            current = now()
            raw = request.form.get('work_date') if request.method == 'POST' else request.args.get('date', local_date(person, current).isoformat())
            try:
                selected = date.fromisoformat(raw)
                if selected.isoformat() != raw or not 2000 <= selected.year <= 2100:
                    raise ValueError()
            except (TypeError, ValueError):
                abort(400, 'Choose a valid driver date.')
            summary = review(conn, person, raw, current)
            if request.method == 'POST':
                reason = request.form.get('reason', '').strip()
                if not reason or len(reason) > 1000 or request.form.get('confirm') != 'yes':
                    error, status = 'Record a reason and confirm the displayed change.', 400
                elif not secrets.compare_digest(request.form.get('version', ''), summary['version']):
                    error, status = 'The day changed. Review the current records before confirming again.', 409
                elif summary['blockers'] or not summary['action'] or request.form.get('action') != summary['action']:
                    error, status = 'This day cannot be reset from the displayed state. Review the details below.', 409
                else:
                    stamp = current.isoformat(timespec='seconds')
                    day, entry, sheet = summary['workday'], summary['entry'], summary['sheet']
                    archive = conn.execute('''INSERT INTO bf_staff_day_resets(user_id,work_date,workday_id,admin_id,action,reason,saved_at,records)
                        VALUES(?,?,?,?,?,?,?,?)''', (user_id, raw, day['id'] if day else None, g.user['id'], summary['action'], reason, stamp, summary['payload'])).lastrowid
                    if conn.execute('SELECT records FROM bf_staff_day_resets WHERE id=?', (archive,)).fetchone()[0] != summary['payload']:
                        raise RuntimeError('The recovery record could not be verified.')
                    if summary['action'] == 'unlock':
                        conn.execute('''INSERT INTO entry_audit(admin_id,user_id,work_date,action,reason,before_json,changed_at)
                            VALUES(?,?,?,'unlock',?,?,?)''', (g.user['id'], user_id, raw, reason, json.dumps({'entry': entry, 'sheet': sheet}), stamp))
                        conn.execute('UPDATE entries SET committed_at=NULL WHERE user_id=? AND work_date=?', (user_id, raw))
                        conn.execute("UPDATE sheets SET status='draft',rate_cents=NULL,total_units=NULL,total_cents=NULL,submitted_at=NULL WHERE id=?", (sheet['id'],))
                        if not matching_day_unlock(conn, conn.execute('SELECT * FROM entries WHERE user_id=? AND work_date=?', (user_id, raw)).fetchone()):
                            raise RuntimeError('The driver start unlock could not be verified.')
                        flash('Driver start unlocked. Existing saved hours are kept.', 'success')
                    else:
                        for table in CHILDREN:
                            conn.execute(f'DELETE FROM {table} WHERE workday_id=?', (day['id'],))
                        if summary['remove_entry']:
                            conn.execute('DELETE FROM entries WHERE user_id=? AND work_date=?', (user_id, raw))
                        conn.execute('DELETE FROM bf_workdays WHERE id=? AND user_id=?', (day['id'], user_id))
                        conn.execute('UPDATE users SET auth_version=auth_version+1 WHERE id=?', (user_id,))
                        if conn.execute('SELECT 1 FROM bf_workdays WHERE id=?', (day['id'],)).fetchone():
                            raise RuntimeError('The unused driver day reset could not be verified.')
                        flash('Unused driver day reset. Sign in again and select Start day.', 'success')
                    return redirect(url_for('staff_binflow_day_reset', user_id=user_id, date=raw), 303)
        history = rows(conn, '''SELECT r.action,r.reason,r.saved_at,u.first_name,u.last_name FROM bf_staff_day_resets r
            JOIN users u ON u.id=r.admin_id WHERE r.user_id=? AND r.work_date=? ORDER BY r.id DESC LIMIT 10''', (user_id, raw))
        return render_template('staff_binflow_day_reset.html', tab='staff', person=person, summary=summary, error=error, history=history), status
