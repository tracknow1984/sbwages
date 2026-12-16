"""A device scan receipt is committed in the same transaction as its stock movement."""
import hashlib
import json
from datetime import datetime
from uuid import UUID

from flask import g, jsonify, request


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_device_scans (
        user_id INTEGER NOT NULL, scan_id TEXT NOT NULL, digest TEXT NOT NULL,
        captured_at TEXT NOT NULL, uploaded_at TEXT NOT NULL, movement TEXT NOT NULL,
        PRIMARY KEY (user_id, scan_id))""")


def previous(conn):
    scan_id = request.form.get('device_scan_id')
    if scan_id is None:
        return None
    if request.form.get('device_owner') != str(g.user['id']):
        return jsonify(ok=False, message='Sign in as the driver who scanned this bin.'), 403
    if getattr(g, 'bf_demo_token', None):
        return jsonify(ok=False, message='Device scans require the live workspace.'), 409
    try:
        if str(UUID(scan_id)) != scan_id:
            raise ValueError
        stamp = request.form['device_captured_at']
        if len(stamp) > 40 or datetime.fromisoformat(stamp.replace('Z', '+00:00')).tzinfo is None:
            raise ValueError
    except (ValueError, KeyError):
        return jsonify(ok=False, message='Invalid device scan ID or capture time.'), 422
    fields = {k: request.form[k] for k in sorted(request.form) if k not in ('csrf', 'device_scan_id')}
    movement = json.dumps([request.path, fields], separators=(',', ':'))
    digest = hashlib.sha256(movement.encode()).hexdigest()
    g.device_scan = (g.user['id'], scan_id, digest, stamp, movement)
    row = conn.execute('SELECT digest FROM bf_device_scans WHERE user_id=? AND scan_id=?',
                       (g.user['id'], scan_id)).fetchone()
    if row:
        if row['digest'] != digest:
            return jsonify(ok=False, message='This scan ID was used for a different movement.'), 409
        return jsonify(ok=True, duplicate=True, replayed=True, message='Scan already uploaded.')
    return None


def record(conn, now):
    receipt = getattr(g, 'device_scan', None)
    if receipt:
        conn.execute("""INSERT INTO bf_device_scans
            (user_id,scan_id,digest,captured_at,movement,uploaded_at) VALUES(?,?,?,?,?,?)""",
            (*receipt, now))


def _positive_id(value):
    value = str(value)
    if len(value) <= 18 and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def _own_loading_receipts(conn, owner):
    """Helpers can confirm their own uploads without gaining access to a driver's run."""
    from urllib.parse import urlsplit

    for receipt in conn.execute("SELECT movement FROM bf_device_scans WHERE user_id=?", (owner,)):
        path, fields = json.loads(receipt['movement'])
        if fields.get('action') != 'load':
            continue
        code = fields.get('code', '').strip()
        if code.startswith(('https://', 'http://')):
            try:
                code = urlsplit(code).path.rstrip('/').split('/')[-1]
            except ValueError:
                continue
        if code[:2].upper() == 'BF' and code[2:].isdigit():
            code = code.upper()
        yield (path, fields.get('date') or fields.get('target'), _positive_id(fields.get('truck_id')), code)


def _movement_confirmed(conn, bid, truck, day, action, job, preload):
    """Match a dated movement, never infer success from a bin's current location."""
    if preload and action != 'load':
        return False
    if action in ('load', 'return_empty'):
        if conn.execute("""SELECT 1 FROM bf_rollout_loads
                WHERE bin_id=? AND truck_id=?
                  AND ((? AND preloaded_for=?) OR (NOT ? AND run_date=?))
                  AND (?='load' OR returned_at IS NOT NULL) LIMIT 1""",
                (bid, truck, preload, day, preload, day, action)).fetchone():
            return True
        if preload:
            return False
    if action in ('collect', 'deliver', 'unload') and not job:
        return False
    if action == 'unload':
        return bool(conn.execute("""SELECT 1 FROM bf_events e JOIN bf_jobs j ON j.id=e.job_id
                WHERE e.bin_id=? AND e.from_truck=? AND j.scheduled_date=? AND j.id=?
                  AND e.event='Unused empty bin unloaded at warehouse' LIMIT 1""", (bid, truck, day, job)).fetchone())
    return bool(conn.execute("""SELECT 1 FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id
            LEFT JOIN bf_unused_returns u ON u.item_id=i.id
            WHERE i.bin_id=:bid AND j.truck_id=:truck AND j.scheduled_date=:day
              AND (:job IS NULL OR j.id=:job)
              AND CASE :action
                  WHEN 'load' THEN i.direction='deliver' AND i.loaded_at IS NOT NULL
                  WHEN 'deliver' THEN i.direction='deliver' AND i.delivered_at IS NOT NULL
                  WHEN 'collect' THEN i.direction='collect' AND i.picked_up_at IS NOT NULL
                  WHEN 'return' THEN i.direction='collect' AND i.returned_at IS NOT NULL
                  WHEN 'return_empty' THEN i.direction='deliver' AND u.returned_at IS NOT NULL
                  ELSE 0 END LIMIT 1""",
            dict(bid=bid, truck=truck, day=day, job=job, action=action)).fetchone())


def register_review(app, db, now):
    """Look up only rejected device rows. Never retry a scan or write custody here."""
    from datetime import date
    from flask import abort, session
    from binflow_permissions import can_view_run, has_binflow_access, state_allowed, state_scope

    @app.post('/binflow/driver/scan-review')
    def bf_scan_review():
        from binflow_driver_calendar import local_date
        if (not has_binflow_access(g.user) or request.form.get('device_owner') != str(g.user['id'])
                or g.get('bf_demo_token') or g.get('live_cycle') or session.get('testdriver_version')
                or session.get('live_test_driver')):
            abort(403)
        try:
            rows = json.loads(request.form.get('rows', ''))
        except (ValueError, RecursionError):
            abort(400)
        if not isinstance(rows, list) or len(rows) > 40:
            abort(400)
        conn, results, runs = db(), [], {}
        own_loads = None
        today = local_date(now(), state_scope(g.user) or 'QLD').isoformat()
        for row in rows:
            if not isinstance(row, dict) or type(row.get('seq')) is not int:
                abort(400)
            item = dict(seq=row['seq'], code=None, confirmed=False)
            results.append(item)
            code = row.get('code')
            if not isinstance(code, str) or not 1 <= len(code) <= 1000:
                continue
            b = conn.execute('SELECT id,code,token,state FROM bf_bins WHERE code=? OR token=?',
                             (code.upper(), code)).fetchone()
            if not b or not state_allowed(g.user, b['state']):
                continue
            item['code'] = b['code']
            truck = _positive_id(row.get('truck_id'))
            day, action = row.get('date'), row.get('action')
            if not truck or not isinstance(day, str) or not isinstance(action, str):
                continue
            try:
                if date.fromisoformat(day).isoformat() != day:
                    continue
            except ValueError:
                continue
            job_field = row.get('stop_id') or row.get('job_id')
            job = _positive_id(job_field)
            if job_field and not job:
                continue
            path = row.get('path', '')
            if not isinstance(path, str):
                continue
            if (truck, day) not in runs:
                runs[truck, day] = can_view_run(conn, g.user, truck, day, include_available=False)
            if not runs[truck, day]:
                if action == 'load' and (path.startswith('/binflow/load-truck/') or path == '/binflow/driver/preload'):
                    if own_loads is None:
                        own_loads = set(_own_loading_receipts(conn, g.user['id']))
                    item['confirmed'] = any((path, day, truck, key) in own_loads for key in (b['code'], b['token']))
                continue
            item['confirmed'] = _movement_confirmed(conn, b['id'], truck, day, action, job,
                                                     path == '/binflow/driver/preload')
        return {'owner': str(g.user['id']), 'today': today, 'results': results}, 200, {'Cache-Control': 'no-store'}
