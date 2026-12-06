"""Temporary QLD empty deliveries while the large bins are in freight."""
import json
from collections import Counter

from binflow_acceptance import ensure_run_unstarted, schedule_changed
from binflow_approvals import allocation_history
from binflow_rollout_stock import schedule_slots

RATIO = 4


def migrate(conn):
    # Project the saved site quantities at read time. Edits to the workbook or a
    # site profile during the freight delay therefore survive the switch back.
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS bf_qld_rollout_mode (
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            changed_at TEXT NOT NULL, changed_by INTEGER REFERENCES users(id));
        CREATE VIEW IF NOT EXISTS bf_rollout_targets AS
        WITH converted AS (
            SELECT r.location_id, r.quantity, r.size_id, small.id AS substitute
            FROM bf_site_requirements r JOIN bf_locations l ON l.id=r.location_id
            JOIN bf_sizes s ON s.id=r.size_id
            LEFT JOIN bf_sizes small ON small.id=(
                SELECT id FROM bf_sizes WHERE litres=240 ORDER BY name='240 L' DESC,id LIMIT 1)
                AND l.state='QLD' AND s.litres=1100
                AND EXISTS(SELECT 1 FROM bf_qld_rollout_mode WHERE enabled=1))
        SELECT location_id, COALESCE(substitute,size_id) AS size_id,
               SUM(CASE WHEN substitute IS NULL THEN quantity ELSE quantity*{RATIO} END) AS quantity,
               SUM(CASE WHEN substitute IS NULL THEN 0 ELSE quantity END) AS replaced
        FROM converted GROUP BY location_id,COALESCE(substitute,size_id);
    """)


def enabled(conn):
    return bool(conn.execute('SELECT 1 FROM bf_qld_rollout_mode WHERE enabled=1').fetchone())


def rollout_counts(conn, state, counts):
    result = Counter(counts)
    if state == 'QLD' and enabled(conn):
        small = conn.execute("SELECT id FROM bf_sizes WHERE litres=240 ORDER BY name='240 L' DESC,id LIMIT 1").fetchone()
        if small:
            for size in conn.execute('SELECT id FROM bf_sizes WHERE litres=1100'):
                if size['id'] in result:
                    result[small['id']] += RATIO * result.pop(size['id'])
    return result


def convert_open_jobs(conn, stamp, user_id):
    """Only change unstarted quantity bookings. Existing scans stay tied to real serials."""
    from binflow_requirements import site_plan
    changed = skipped = 0
    jobs = conn.execute("""SELECT j.* FROM bf_jobs j JOIN bf_locations l ON l.id=j.site_id
        WHERE j.state='QLD' AND l.state='QLD' AND j.scheduled_date>=? AND j.status='scheduled'
        AND j.approval_status!='rejected' AND NOT EXISTS (SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id)
        AND EXISTS (SELECT 1 FROM bf_rollout_slots s JOIN bf_sizes z ON z.id=s.size_id
                    WHERE s.job_id=j.id AND z.litres=1100 AND s.item_id IS NULL)""", (stamp[:10],)).fetchall()
    for job in jobs:
        jid, truck, day = job['id'], job['truck_id'], job['scheduled_date']
        try:
            ensure_run_unstarted(conn, truck, day)
        except ValueError:
            skipped += 1
            continue
        before = Counter(r['size_id'] for r in conn.execute('SELECT size_id FROM bf_rollout_slots WHERE job_id=?', (jid,)))
        after = rollout_counts(conn, 'QLD', before)
        if after == before:
            skipped += 1
            continue
        conn.execute('DELETE FROM bf_rollout_slots WHERE job_id=? AND item_id IS NULL', (jid,))
        _, plan = site_plan(conn, job['site_id'], job['warehouse_id'], initial_delivery=True)
        for row in plan:
            row['selected'] = after[row['size_id']]
            row['shortfall'] = max(0, row['recommended'] - row['selected'])
        schedule_slots(conn, jid, after)
        conn.execute('UPDATE bf_jobs SET bin_plan=? WHERE id=?', (json.dumps(plan), jid))
        reason = 'Temporary QLD rollout · 4 × 240 L per 1100 L'
        allocation_history(conn, jid, reason, 'BinFlow', user_id, stamp, json.dumps(dict(before=before, after=after)))
        if user_id is not None:
            schedule_changed(conn, truck, day, user_id, 'BinFlow', stamp, reason)
        # On initial deployment the existing manifest hash invalidates prior acceptance.
        changed += 1
    return changed, skipped


def set_mode(conn, active, stamp, user_id):
    if active and not conn.execute('SELECT 1 FROM bf_sizes WHERE litres=240').fetchone():
        raise ValueError('Set up a 240 L bin size before enabling the Queensland rollout.')
    conn.execute("""INSERT INTO bf_qld_rollout_mode VALUES(1,?,?,?)
        ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, changed_at=excluded.changed_at,
        changed_by=excluded.changed_by""", (active, stamp, user_id))
    return convert_open_jobs(conn, stamp, user_id) if active else (0, 0)


def summary(conn, day):
    targets = conn.execute("""SELECT COUNT(DISTINCT r.location_id) AS sites,
        COALESCE(SUM(CASE WHEN z.litres=240 THEN r.quantity ELSE 0 END),0) AS target_240,
        COALESCE(SUM(r.replaced),0) AS replaced_1100,
        COALESCE(SUM(CASE WHEN z.litres!=240 THEN r.quantity ELSE 0 END),0) AS other_sizes
        FROM bf_rollout_targets r JOIN bf_sizes z ON z.id=r.size_id
        JOIN bf_site_profiles p ON p.location_id=r.location_id AND p.active=1
        JOIN bf_locations l ON l.id=r.location_id WHERE l.state='QLD' AND r.quantity>0""").fetchone()
    available = conn.execute("""SELECT COUNT(*) FROM bf_bins b JOIN bf_sizes z ON z.id=b.size_id
        JOIN bf_locations l ON l.id=b.location_id WHERE l.state='QLD' AND l.kind='warehouse'
        AND b.state='QLD' AND z.litres=240 AND b.archived=0 AND b.status='empty' AND b.service_status='in_service'
        AND NOT EXISTS (SELECT 1 FROM bf_job_bins i WHERE i.bin_id=b.id AND i.active=1)""").fetchone()[0]
    booked = conn.execute("""SELECT COUNT(DISTINCT j.id) AS jobs_today,COUNT(*) AS outstanding_today,
        COUNT(CASE WHEN z.litres=240 THEN 1 END) AS outstanding_240_today
        FROM bf_rollout_slots s JOIN bf_sizes z ON z.id=s.size_id JOIN bf_jobs j ON j.id=s.job_id
        WHERE s.item_id IS NULL AND j.state='QLD' AND j.status='scheduled' AND j.approval_status!='rejected'
        AND j.scheduled_date=?""", (day,)).fetchone()
    serial_jobs = conn.execute("""SELECT COUNT(DISTINCT j.id) FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id
        WHERE j.state='QLD' AND j.scheduled_date=? AND j.status='scheduled' AND j.approval_status!='rejected'
        AND i.direction='deliver' AND i.active=1 AND i.delivered_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM bf_job_bins c WHERE c.job_id=j.id AND c.direction='collect')""", (day,)).fetchone()[0]
    return dict(targets, **dict(booked), serial_jobs_today=serial_jobs, available_240=available, day=day, enabled=enabled(conn))


def activate_once(conn, stamp):
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        changed = skipped = 0
        if (not conn.execute('SELECT 1 FROM bf_qld_rollout_mode').fetchone()
                and conn.execute('SELECT 1 FROM bf_sizes WHERE litres=240').fetchone()):
            changed, skipped = set_mode(conn, True, stamp, None)
        status = dict(summary(conn, stamp[:10]), converted_jobs=changed, started_or_skipped=skipped)
        if status['enabled']:
            from binflow_rollout import register_view, state_starts
            from datetime import date, timedelta
            today = date.fromisoformat(stamp[:10])
            rows = register_view(conn, today-timedelta(days=today.weekday()), 'QLD', state_starts(conn))
            unbooked = [r for r in rows if not r['booking'] and r['stage'] in ('Needs empty bins','More empties needed')]
            status['unbooked_sites'] = len(unbooked)
            status['on_site'] = sum(r['ready'] for r in rows)
            status['setup_needed'] = sum(r['stage'] in ('Check site details', 'Set bin quantities') for r in rows)
            status['unbooked_240'] = sum(max(0, size['target']-size['at']-size['incoming']-RATIO*size.get('incoming_large',0))
                                         for r in unbooked for size in r['sizes'] if size['name']=='240 L')
        return status
