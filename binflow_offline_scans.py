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
