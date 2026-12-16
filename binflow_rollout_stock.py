"""Quantity-based rollout bookings and empty stock in a dated truck manifest."""
import hashlib
import json
from collections import Counter


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_rollout_slots (
            id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES bf_jobs(id) ON DELETE CASCADE,
            size_id INTEGER NOT NULL REFERENCES bf_sizes(id),
            item_id INTEGER UNIQUE REFERENCES bf_job_bins(id));
        CREATE INDEX IF NOT EXISTS bf_rollout_job_size ON bf_rollout_slots(job_id,size_id);
        CREATE TABLE IF NOT EXISTS bf_rollout_loads (
            id INTEGER PRIMARY KEY, bin_id INTEGER NOT NULL REFERENCES bf_bins(id),
            truck_id INTEGER NOT NULL REFERENCES bf_trucks(id), run_date TEXT NOT NULL,
            warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id), loaded_at TEXT NOT NULL,
            delivered_at TEXT, returned_at TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS bf_rollout_onboard ON bf_rollout_loads(bin_id)
            WHERE delivered_at IS NULL AND returned_at IS NULL;
        CREATE INDEX IF NOT EXISTS bf_rollout_run_loads ON bf_rollout_loads(truck_id,run_date);
    """)
    # Keep bookings made under the 2 December rollout exception when upgrading.
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if 'preloaded_for' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_rollout_loads)')}:
            conn.execute('ALTER TABLE bf_rollout_loads ADD COLUMN preloaded_for TEXT')
        if 'nested_rollout' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_jobs)')}:
            conn.execute('ALTER TABLE bf_jobs ADD COLUMN nested_rollout INTEGER NOT NULL DEFAULT 0 CHECK(nested_rollout IN (0,1))')
            conn.execute("""UPDATE bf_jobs SET nested_rollout=1 WHERE scheduled_date='2026-12-02'
                AND status='scheduled' AND approval_status!='rejected'
                AND EXISTS (SELECT 1 FROM bf_rollout_slots s WHERE s.job_id=bf_jobs.id)
                AND NOT EXISTS (SELECT 1 FROM bf_job_bins b WHERE b.job_id=bf_jobs.id AND b.direction='collect')""")


def warehouse_empty_counts(conn, warehouse_id, state):
    """Physical in-service empty stock, independent of future client serial reservations."""
    return {r['size_id']:r['n'] for r in conn.execute("""SELECT size_id,COUNT(*) AS n FROM bf_bins
        WHERE location_id=? AND state=? AND status='empty' AND truck_id IS NULL
        AND archived=0 AND service_status='in_service' GROUP BY size_id""",(warehouse_id,state))}


def parse_delivery_quantities(form, legacy_counts):
    """New forms submit sizes only; old open forms retain counts, never serial reservations."""
    keys = [k for k in form if k.startswith('delivery_qty_')]
    if keys and legacy_counts:
        raise ValueError('Choose delivery quantities only once.')
    counts = dict(legacy_counts)
    for key in keys:
        sid = key.removeprefix('delivery_qty_')
        values = form.getlist(key)
        if (not sid.isascii() or not sid.isdigit() or len(sid)>10 or len(values)!=1
                or not values[0].isascii() or not values[0].isdigit() or len(values[0])>5
                or int(values[0])>10000 or int(sid)<=0):
            raise ValueError('Enter a whole delivery quantity from 0 to 10,000 for each size.')
        if int(sid) in counts:
            raise ValueError('Choose delivery quantities only once.')
        if int(values[0]):
            counts[int(sid)] = int(values[0])
    return counts


def schedule_slots(conn, jid, counts):
    conn.executemany('INSERT INTO bf_rollout_slots(job_id,size_id) VALUES(?,?)',
                     ((jid, sid) for sid, quantity in counts.items() for _ in range(quantity)))


def planned(conn, jid):
    return conn.execute('SELECT 1 FROM bf_rollout_slots WHERE job_id=? LIMIT 1', (jid,)).fetchone()


def outstanding(conn, jid):
    return conn.execute('SELECT 1 FROM bf_rollout_slots WHERE job_id=? AND item_id IS NULL LIMIT 1', (jid,)).fetchone()


def pool(conn, truck, day):
    return conn.execute("""SELECT l.*,b.code AS bin_code,b.size_id,s.name AS size_name,w.name AS warehouse_name
        FROM bf_rollout_loads l JOIN bf_bins b ON b.id=l.bin_id JOIN bf_sizes s ON s.id=b.size_id
        JOIN bf_locations w ON w.id=l.warehouse_id WHERE l.truck_id=? AND l.run_date=?
        AND l.returned_at IS NULL AND l.delivered_at IS NULL AND l.retained_on IS NULL ORDER BY l.id""", (truck,day)).fetchall()


def retained_balance(conn, truck, day):
    """Return the serials still available from a previous close on this truck."""
    rows = conn.execute("""SELECT l.id,b.code,b.size_id,s.name AS size_name,l.warehouse_id,l.retained_on
        FROM bf_rollout_loads l JOIN bf_bins b ON b.id=l.bin_id AND b.truck_id=l.truck_id
        JOIN bf_sizes s ON s.id=b.size_id WHERE l.truck_id=? AND l.retained_on<?
        AND l.delivered_at IS NULL AND l.returned_at IS NULL AND b.status='transit'
        AND b.truck_load='empty' AND b.location_id IS NULL AND b.archived=0 AND b.service_status='in_service'
        AND NOT EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.bin_id=b.id AND i.active=1)
        AND EXISTS(SELECT 1 FROM bf_runs r WHERE r.truck_id=l.truck_id AND r.run_date=? AND r.accepted_at IS NOT NULL)
        AND EXISTS(SELECT 1 FROM bf_jobs j JOIN bf_rollout_slots slot ON slot.job_id=j.id
            WHERE j.truck_id=l.truck_id AND j.scheduled_date=? AND j.state=b.state AND j.status='scheduled'
            AND j.schedule_live=1 AND j.approval_status='approved' AND slot.item_id IS NULL)
        ORDER BY s.litres,b.code""",(truck,day,day,day)).fetchall()
    if not rows:
        return None
    snapshot = json.dumps([dict(row) for row in rows],separators=(',',':'))
    return dict(loads=rows, by_size=Counter(row['size_name'] for row in rows),
                snapshot=snapshot, version=hashlib.sha256(snapshot.encode()).hexdigest())


def use_balance(conn, data, day, version, user_id, actor, stamp):
    """The run action holds a write lock while checking and accepting the displayed serials."""
    truck = data['truck']['id']
    action = 'Truck balance confirmed'
    balance = data['balance']
    if not balance or data['stage']!='truck_balance':
        previous = conn.execute("""SELECT manifest FROM bf_run_acceptance_history WHERE truck_id=? AND run_date=?
            AND user_id=? AND action=? ORDER BY id DESC LIMIT 1""",(truck,day,user_id,action)).fetchone()
        if previous and hashlib.sha256(previous['manifest'].encode()).hexdigest()==version:
            return 'Truck balance already confirmed.'
        raise ValueError('Refresh your driver day to see the current truck balance.')
    if not data['clock_ready'] or data['run']['accepted_by']!=user_id:
        raise ValueError('The driver who accepted this run must confirm its truck balance.')
    if version!=balance['version']:
        raise ValueError('The truck balance changed. Check the updated quantities and confirm again.')
    conn.executemany('UPDATE bf_rollout_loads SET run_date=?,retained_on=NULL WHERE id=?',
                     [(day,row['id']) for row in balance['loads']])
    note = ', '.join(f'{count} × {size}' for size,count in balance['by_size'].items())
    conn.execute("""INSERT INTO bf_run_acceptance_history(truck_id,run_date,action,user_id,actor,manifest,notes,created_at)
        VALUES(?,?,?,?,?,?,?,?)""",(truck,day,action,user_id,actor,balance['snapshot'],note,stamp))
    return f'Truck balance confirmed: {note}.'


def pending_rows(conn, truck, day, loads):
    """Show planned quantities and pooled load progress without attaching serials to sites."""
    available = Counter((r['warehouse_id'], r['size_id']) for r in loads)
    rows = []
    for r in conn.execute("""SELECT s.id AS slot_id,j.id AS job_id,j.warehouse_id,j.warehouse_name,j.site_id,
            j.site_name,j.client_name,s.size_id,z.name AS size_name
        FROM bf_rollout_slots s JOIN bf_jobs j ON j.id=s.job_id JOIN bf_sizes z ON z.id=s.size_id
        WHERE j.truck_id=? AND j.scheduled_date=? AND j.schedule_live=1 AND j.approval_status='approved'
            AND j.status='scheduled' AND s.item_id IS NULL ORDER BY j.run_order,j.id,z.litres,s.id""", (truck,day)):
        key = (r['warehouse_id'], r['size_id'])
        loaded = available[key] > 0
        available[key] -= int(loaded)
        rows.append(dict(r, id=None, direction='deliver', bin_id=None, bin_code='Any matching empty',
                         loaded_at=True if loaded else None, delivered_at=None, picked_up_at=None,
                         returned_at=None, material_name=None))
    return rows


def scan(conn, job, b, action, user, today, stamp, event, loader=None):
    from binflow_runs import guard_movement
    from binflow_journey import complete_scanned_client
    from binflow_reports import begin_current, finish_scan

    truck, day, depot = job['truck_id'], job['scheduled_date'], job['warehouse_id']
    load = conn.execute("""SELECT * FROM bf_rollout_loads WHERE bin_id=? AND truck_id=? AND run_date=?
        ORDER BY id DESC LIMIT 1""", (b['id'], truck, day)).fetchone()
    onboard = load and not load['returned_at'] and not load['delivered_at']
    if action=='load' and load and not load['returned_at']:
        return True, 'Already scanned onto this truck.'
    if action=='unload' and load and load['returned_at']:
        return True, 'Already returned to the warehouse.'
    if action=='deliver' and conn.execute("""SELECT 1 FROM bf_rollout_slots s JOIN bf_job_bins i ON s.item_id=i.id
            WHERE s.job_id=? AND i.bin_id=? AND i.delivered_at IS NOT NULL""", (job['id'],b['id'])).fetchone():
        return True, 'Delivery already recorded for this site.'
    guard_movement(conn,job,action,user,today)
    if b['state']!=job['state'] or b['archived'] or (action!='unload' and b['service_status']!='in_service') or (action!='load' and b['reserved_job']):
        raise ValueError('Scan an available in-service bin from this state.')
    begin_current(conn,user,truck,day,stamp,basis='partial')
    if action=='load':
        if b['status']!='empty' or b['location_id']!=depot or b['truck_id']:
            raise ValueError('Scan an available empty at the scheduled warehouse.')
        loads = pool(conn,truck,day)
        if not any(r['warehouse_id']==depot and r['size_id']==b['size_id'] and not r['loaded_at']
                   for r in pending_rows(conn,truck,day,loads)):
            raise ValueError('This run has no more empty bins of that size to load from this warehouse.')
        from binflow_empty_stock import substitute
        substitute(conn,b,loader or user,stamp,event)
        conn.execute('INSERT INTO bf_rollout_loads(bin_id,truck_id,run_date,warehouse_id,loaded_at) VALUES(?,?,?,?,?)',
                     (b['id'],truck,day,depot,stamp))
        conn.execute("UPDATE bf_bins SET location_id=NULL,truck_id=?,truck_load='empty',status='transit' WHERE id=?", (truck,b['id']))
        event(b['id'],'Empty bin scanned onto truck',origin=depot,to_truck=truck)
        message = 'Loaded onto truck. Scan at the site to assign the bin.'
    else:
        if not onboard or b['truck_id']!=truck or b['truck_load']!='empty' or load['warehouse_id']!=depot:
            raise ValueError('Scan a matching empty loaded for this rollout from the scheduled warehouse.')
        if action=='unload':
            receive(conn,load,stamp,event)
            message = 'Empty bin returned to warehouse stock.'
        elif action=='deliver':
            slot = conn.execute("""SELECT id FROM bf_rollout_slots WHERE job_id=? AND size_id=? AND item_id IS NULL
                ORDER BY id LIMIT 1""", (job['id'],b['size_id'])).fetchone()
            if not slot:
                raise ValueError('This site has no outstanding delivery of that bin size.')
            item = conn.execute("""INSERT INTO bf_job_bins(job_id,bin_id,direction,bin_code,size_name,tare_g,loaded_at,delivered_at)
                VALUES(?,?,'deliver',?,?,?,?,?)""", (job['id'],b['id'],b['code'],b['size_name'],b['tare_g'],load['loaded_at'],stamp)).lastrowid
            conn.execute('UPDATE bf_rollout_slots SET item_id=? WHERE id=?',(item,slot['id']))
            conn.execute('UPDATE bf_rollout_loads SET delivered_at=? WHERE id=?',(stamp,load['id']))
            conn.execute("UPDATE bf_bins SET truck_id=NULL,truck_load=NULL,status='at_client',location_id=? WHERE id=?", (job['site_id'],b['id']))
            event(b['id'],'Empty bin scanned to client',job['id'],target=job['site_id'],from_truck=truck)
            complete_scanned_client(conn,job,user,stamp)
            message = 'Delivered and assigned to '+job['site_name']+'.'
        else:
            raise ValueError('Choose a rollout loading or delivery scan.')
    finish_scan(conn,user,job,action,stamp)
    return False, message


def receive(conn, load, stamp, event):
    moved = conn.execute("""UPDATE bf_bins SET truck_id=NULL,truck_load=NULL,status='empty',location_id=?
        WHERE id=? AND truck_id=? AND status='transit' AND truck_load='empty'""",
        (load['warehouse_id'],load['bin_id'],load['truck_id']))
    if moved.rowcount!=1:
        raise ValueError('This empty is no longer on the truck.')
    conn.execute('UPDATE bf_rollout_loads SET returned_at=? WHERE id=?',(stamp,load['id']))
    event(load['bin_id'],'Unused empty returned to warehouse',target=load['warehouse_id'],from_truck=load['truck_id'])


def loading_match(data, b, selected=None):
    """Keep exact matches. Swap booked serials directly when possible, otherwise use a quantity slot."""
    if not b or data['stage']!='load':
        return None
    candidates = (r for r in data['scan_rows'] if r['warehouse_id']==b['location_id']
                  and r['size_id']==b['size_id'] and (not selected or r['job_id']==selected))
    reserved = 'reserved_job' in b.keys() and bool(b['reserved_job'])
    return min(candidates, key=lambda r: (r['bin_id']!=b['id'], ('slot_id' in r.keys())==reserved), default=None)


def qr_step(conn, b, action, user, today, selected):
    """Resolve a physical label against the signed-in driver's run, including unassigned empties."""
    from binflow_runs import run_data
    from binflow_workday import active_workday
    day = active_workday(conn,user['id'])
    if not day or not day['truck_id'] or action not in ('load','deliver'):
        return None
    truck, date = day['truck_id'], day['work_date']
    data = run_data(conn,truck,date,user['id'],today)
    load = conn.execute("""SELECT * FROM bf_rollout_loads WHERE truck_id=? AND run_date=? AND bin_id=?
        AND returned_at IS NULL ORDER BY id DESC LIMIT 1""", (truck,date,b['id'])).fetchone()
    current = data['current']
    if action=='load':
        if load:
            job = next((j for j in data['jobs'] if j['warehouse_id']==load['warehouse_id'] and planned(conn,j['id'])
                        and (not selected or j['id']==selected)),None)
        else:
            reservation = conn.execute('SELECT job_id FROM bf_job_bins WHERE bin_id=? AND active=1',(b['id'],)).fetchone()
            if reservation and any(j['id']==reservation['job_id'] for j in data['jobs']):
                return None  # The exact item carries the original scan timestamp for retries.
            slot = loading_match(data,dict(b,reserved_job=bool(reservation)),selected)
            job = next((j for j in data['jobs'] if slot and slot['job_id']==j['id']),None)
    else:
        job = current if load and not load['delivered_at'] and data['stage']=='deliver' and current and planned(conn,current['id']) else None
    if not job or selected and job['id']!=selected:
        return None
    pooled = action=='load' and planned(conn,job['id'])
    return dict(job_id=job['id'],truck_id=truck,scheduled_date=date,code=job['code'],active=True,
                client_name=job['warehouse_name'] if pooled else job['client_name'],
                site_name='Assign at delivery' if pooled else job['site_name'],
                loaded_at=load['loaded_at'] if load else None,delivered_at=None,material_name=None)


def convertible(conn, job):
    if (not job['scan_mode'] or job['status']!='scheduled' or job['approval_status']=='rejected'
            or planned(conn,job['id'])):
        return False
    from binflow_day_close import closure
    if job['pod_signed_at'] or job['pod_deleted_at'] or closure(conn,job['state'],job['scheduled_date']):
        return False
    return bool(conn.execute("""SELECT 1 FROM bf_job_bins WHERE job_id=? GROUP BY job_id
        HAVING SUM(direction='deliver')>0
        AND MIN(active=1 AND loaded_at IS NULL AND delivered_at IS NULL
            AND picked_up_at IS NULL AND returned_at IS NULL AND weighed_at IS NULL)=1
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle WHERE client_id=?)
        AND NOT EXISTS(SELECT 1 FROM bf_runs WHERE truck_id=? AND run_date=? AND departed_at IS NOT NULL)""",
        (job['id'],job['pod_client_id'],job['truck_id'],job['scheduled_date'])).fetchone())


def release_preselected(conn, job, event, *, counts=None):
    """Replace untouched delivery lines with quantity slots; leave collections and events intact.

    Caller owns the write transaction and handles the run acceptance audit.
    """
    if not convertible(conn,job):
        raise ValueError('Only an unstarted allocation without movements can release preselected empties.')
    rows = conn.execute("""SELECT i.id,i.bin_id,b.size_id FROM bf_job_bins i
        JOIN bf_bins b ON b.id=i.bin_id WHERE i.job_id=? AND i.direction='deliver'""",
        (job['id'],)).fetchall()
    schedule_slots(conn,job['id'],counts if counts is not None else Counter(r['size_id'] for r in rows))
    conn.executemany("DELETE FROM bf_job_bins WHERE id=?",[(r['id'],) for r in rows])
    for r in rows:
        event(r['bin_id'],'Preselected empty released for size-based delivery',job['id'])
    return len(rows)


def migrate_legacy_reservations(conn, stamp):
    """Keep booked sizes and actual custody; remove legacy client serial assignments.

    Run after all BinFlow schema migrations. Each stop is atomic; inconsistent
    custody or a linked record is left unchanged for dispatch to review.
    """
    import sqlite3
    from binflow_acceptance import manifest
    result = dict(released=0, pooled=0, skipped=0, states={})
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("""CREATE TABLE IF NOT EXISTS bf_empty_reservation_migration (
            original_item_id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL,
            original_item TEXT NOT NULL, migrated_at TEXT NOT NULL)""")
        jobs = conn.execute("""SELECT j.* FROM bf_jobs j
            WHERE j.scan_mode=1 AND j.status='scheduled'
              AND j.approval_status IN ('approved','pending')
              AND j.pod_signed_at IS NULL AND j.pod_deleted_at IS NULL
              AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=j.pod_client_id)
              AND NOT EXISTS(SELECT 1 FROM bf_manual_day_closures c
                  WHERE c.state=j.state AND c.work_date=j.scheduled_date)
              AND EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id
                  AND i.direction='deliver' AND i.active=1 AND i.delivered_at IS NULL
                  AND NOT EXISTS(SELECT 1 FROM bf_rollout_slots s WHERE s.item_id=i.id))
            ORDER BY j.scheduled_date,j.id""").fetchall()
        for job in jobs:
            jid = job['id']
            items = conn.execute("""SELECT i.*,b.size_id,b.state AS bin_state,b.status AS bin_status,
                b.location_id AS bin_location,b.truck_id AS bin_truck,b.truck_load AS bin_load
                FROM bf_job_bins i JOIN bf_bins b ON b.id=i.bin_id
                WHERE i.job_id=? AND i.direction='deliver' AND i.active=1 AND i.delivered_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM bf_rollout_slots s WHERE s.item_id=i.id)
                ORDER BY i.id""",(jid,)).fetchall()
            run = conn.execute("SELECT * FROM bf_runs WHERE truck_id=? AND run_date=?",
                               (job['truck_id'],job['scheduled_date'])).fetchone()
            # A returned route or contradictory movement is not safe to rewrite.
            if (run and run['returned_at']) or any(
                i['picked_up_at'] or i['returned_at'] or i['weighed_at'] or
                (i['loaded_at'] and not (job['truck_id'] and i['bin_truck']==job['truck_id']
                    and i['bin_state']==job['state'] and i['bin_status']=='transit'
                    and i['bin_load']=='empty' and i['bin_location'] is None))
                for i in items):
                result['skipped'] += len(items)
                continue
            old_manifest = manifest(conn,job['truck_id'],job['scheduled_date'])[2] if run and run['accepted_at'] else None
            pooled = 0
            conn.execute('SAVEPOINT release_legacy_empty')
            try:
                for i in items:
                    conn.execute("""INSERT INTO bf_empty_reservation_migration
                        VALUES(?,?,?,?)""",(i['id'],jid,json.dumps(dict(i),default=str),stamp))
                    if i['loaded_at']:
                        conn.execute("""INSERT INTO bf_rollout_loads
                            (bin_id,truck_id,run_date,warehouse_id,loaded_at) VALUES(?,?,?,?,?)""",
                            (i['bin_id'],job['truck_id'],job['scheduled_date'],job['warehouse_id'],i['loaded_at']))
                        pooled += 1
                    schedule_slots(conn,jid,{i['size_id']:1})
                    conn.execute("DELETE FROM bf_job_bins WHERE id=?",(i['id'],))
                    conn.execute("""INSERT INTO bf_events(bin_id,job_id,event,actor,notes,created_at)
                        VALUES(?,?,?,?,?,?)""",(i['bin_id'],jid,'Legacy empty reservation released',
                        'BinFlow migration','Booked size retained; physical custody unchanged.',stamp))
                if run and run['accepted_at'] and run['accepted_manifest']==old_manifest:
                    _, snapshot, version = manifest(conn,job['truck_id'],job['scheduled_date'])
                    conn.execute("UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=?",
                                 (version,job['truck_id'],job['scheduled_date']))
                    if run['accepted_by']:
                        conn.execute("""INSERT INTO bf_run_acceptance_history
                            (truck_id,run_date,action,user_id,actor,manifest,notes,created_at)
                            VALUES(?,?,?,?,?,?,?,?)""",(job['truck_id'],job['scheduled_date'],
                            'Legacy empty reservations released',run['accepted_by'],'BinFlow migration',
                            snapshot,'Booked quantities unchanged; warehouse serial allocation removed.',stamp))
            except sqlite3.IntegrityError:
                conn.execute('ROLLBACK TO release_legacy_empty')
                conn.execute('RELEASE release_legacy_empty')
                result['skipped'] += len(items)
                continue
            conn.execute('RELEASE release_legacy_empty')
            result['released'] += len(items)
            result['pooled'] += pooled
            result['states'][job['state']] = result['states'].get(job['state'],0)+len(items)
    return result
