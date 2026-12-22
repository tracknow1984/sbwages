"""Weighed bale custody, warehouse capacity and scanned interstate manifests."""
import csv
import io
import json
import math
import secrets
import binflow_offline_scans as device_scans
from decimal import Decimal, InvalidOperation
from binflow_permissions import assigned_roles, is_office
from urllib.parse import urlparse

from flask import abort, g, jsonify, redirect, render_template, request, send_file, session, url_for
from prestart_media import signature_png


def migrate_bale_scans(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_open_bale_sources (
        item_id INTEGER PRIMARY KEY REFERENCES bf_job_bins(id),
        draft_key TEXT NOT NULL, warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id),
        bin_id INTEGER NOT NULL REFERENCES bf_bins(id), bin_code TEXT NOT NULL,
        material_id INTEGER NOT NULL REFERENCES bf_material_classes(id), material_name TEXT NOT NULL,
        net_g INTEGER NOT NULL CHECK(net_g>0), scanned_at TEXT NOT NULL, scanned_by TEXT NOT NULL,
        event_id INTEGER NOT NULL REFERENCES bf_events(id), UNIQUE(draft_key,bin_id))""")

    if 'override_total_g' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_open_bale_sources)')}:
        conn.execute('ALTER TABLE bf_open_bale_sources ADD COLUMN override_total_g INTEGER')

    conn.execute("""CREATE TABLE IF NOT EXISTS bf_receipt_bale_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT, receipt_id INTEGER NOT NULL REFERENCES bf_warehouse_receipts(id),
        draft_key TEXT NOT NULL, bale_id INTEGER REFERENCES bf_bales(id),
        net_g INTEGER NOT NULL CHECK(net_g>0), scanned_at TEXT NOT NULL,
        scanned_by TEXT NOT NULL, override_total_g INTEGER,
        UNIQUE(receipt_id,draft_key))""")
    conn.execute("CREATE INDEX IF NOT EXISTS bf_receipt_bale_draft ON bf_receipt_bale_sources(draft_key,bale_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS bf_receipt_bale_finished ON bf_receipt_bale_sources(bale_id)")


# Includes portions physically moved into open drafts as well as completed bales.
RECEIPT_BALANCE = """r.net_g - COALESCE((SELECT SUM(a.net_g)
    FROM bf_receipt_bale_sources a WHERE a.receipt_id=r.id),0)"""


def receipt_remaining_g(conn, rid):
    row = conn.execute(f'SELECT {RECEIPT_BALANCE} FROM bf_warehouse_receipts r WHERE r.id=?',(rid,)).fetchone()
    return row[0] if row else None


BALE_LIMIT_G = 500_000
BALE_OVERRIDE_LIMIT_G = 550_000


def check_bale_limit(grams):
    if grams > BALE_OVERRIDE_LIMIT_G:
        raise ValueError(f'{grams / 1000:g} kg exceeds the {BALE_OVERRIDE_LIMIT_G / 1000:g} kg maximum.')


VEHICLE_TYPES = ('SINGLE', 'B DOUBLE', 'RIGID')


def migrate_transfer_fields(conn):
    # Older manifests have a mandatory payload. Keep their actual limits and all custody references.
    columns = {r[1]:r for r in conn.execute('PRAGMA table_info(bf_bale_transfers)')}
    if columns['payload_g'][3] or 'vehicle_type' not in columns or 'carrier_supplier_id' not in columns:
        conn.execute('SAVEPOINT bale_transfer_fields')
        try:
            if columns['payload_g'][3]:
                conn.execute('ALTER TABLE bf_bale_transfers ADD COLUMN confirmed_g INTEGER CHECK(confirmed_g>0)')
                conn.execute('UPDATE bf_bale_transfers SET confirmed_g=payload_g')
                conn.execute('ALTER TABLE bf_bale_transfers DROP COLUMN payload_g')
                conn.execute('ALTER TABLE bf_bale_transfers RENAME COLUMN confirmed_g TO payload_g')
            if 'vehicle_type' not in columns:
                conn.execute("ALTER TABLE bf_bale_transfers ADD COLUMN vehicle_type TEXT CHECK(vehicle_type IN ('SINGLE','B DOUBLE','RIGID'))")
            if 'carrier_supplier_id' not in columns:
                conn.execute('ALTER TABLE bf_bale_transfers ADD COLUMN carrier_supplier_id INTEGER REFERENCES bf_supplier_site_profiles(id)')
        except Exception:
            conn.execute('ROLLBACK TO bale_transfer_fields')
            raise
        finally:
            conn.execute('RELEASE bale_transfer_fields')


def migrate(conn):
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS bf_bale_sources (
      bale_id INTEGER NOT NULL REFERENCES bf_bales(id),
      item_id INTEGER NOT NULL UNIQUE REFERENCES bf_job_bins(id),
      bin_id INTEGER NOT NULL REFERENCES bf_bins(id), bin_code TEXT NOT NULL,
      material_id INTEGER NOT NULL, material_name TEXT NOT NULL, net_g INTEGER NOT NULL,
      scanned_at TEXT NOT NULL, scanned_by TEXT NOT NULL,
      PRIMARY KEY(bale_id,bin_id));
    CREATE TABLE IF NOT EXISTS bf_bale_settings (
      warehouse_id INTEGER PRIMARY KEY REFERENCES bf_locations(id),
      max_bales INTEGER, max_g INTEGER, target_g INTEGER, warning_percent INTEGER NOT NULL DEFAULT 90,
      receiving_hub INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL, updated_by TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS bf_bale_managers (
      user_id INTEGER PRIMARY KEY REFERENCES users(id), warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id));
    CREATE TABLE IF NOT EXISTS bf_bales (
      id INTEGER PRIMARY KEY, code TEXT UNIQUE, token TEXT NOT NULL UNIQUE, request_key TEXT NOT NULL UNIQUE,
      origin_id INTEGER NOT NULL REFERENCES bf_locations(id), warehouse_id INTEGER REFERENCES bf_locations(id),
      material_id INTEGER NOT NULL REFERENCES bf_material_classes(id), material_name TEXT NOT NULL,
      net_g INTEGER NOT NULL CHECK(net_g>0), status TEXT NOT NULL DEFAULT 'stored'
        CHECK(status IN ('stored','loading','transit','received','handed_over','void')),
      version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, created_by TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS bf_bales_stock ON bf_bales(warehouse_id,status);
    CREATE TABLE IF NOT EXISTS bf_bale_pickups (
      id INTEGER PRIMARY KEY, warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id), reason TEXT NOT NULL,
      status TEXT NOT NULL CHECK(status IN ('ready','actioned','cleared')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE UNIQUE INDEX IF NOT EXISTS bf_bale_pickup_ready ON bf_bale_pickups(warehouse_id) WHERE status='ready';
    CREATE TABLE IF NOT EXISTS bf_bale_transfers (
      id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, code TEXT UNIQUE,
      origin_id INTEGER NOT NULL REFERENCES bf_locations(id), destination_id INTEGER NOT NULL REFERENCES bf_locations(id),
      origin_name TEXT NOT NULL, destination_name TEXT NOT NULL, carrier TEXT NOT NULL, vehicle TEXT NOT NULL,
      payload_g INTEGER CHECK(payload_g>0),
      vehicle_type TEXT CHECK(vehicle_type IN ('SINGLE','B DOUBLE','RIGID')),
      carrier_supplier_id INTEGER REFERENCES bf_supplier_site_profiles(id), status TEXT NOT NULL DEFAULT 'loading'
        CHECK(status IN ('loading','transit','received','handed_over','cancelled')),
      version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, created_by TEXT NOT NULL,
      departed_at TEXT, departed_by TEXT, received_at TEXT, signed_at TEXT, signed_by TEXT,
      recipient TEXT, signature BLOB, snapshot TEXT, pickup_id INTEGER REFERENCES bf_bale_pickups(id));
    CREATE TABLE IF NOT EXISTS bf_bale_transfer_items (
      transfer_id INTEGER NOT NULL REFERENCES bf_bale_transfers(id), bale_id INTEGER NOT NULL REFERENCES bf_bales(id),
      code TEXT NOT NULL, material_name TEXT NOT NULL, net_g INTEGER NOT NULL,
      loaded_at TEXT NOT NULL, loaded_by TEXT NOT NULL, received_at TEXT, received_by TEXT,
      PRIMARY KEY(transfer_id,bale_id));
    CREATE TABLE IF NOT EXISTS bf_bale_events (
      id INTEGER PRIMARY KEY, bale_id INTEGER REFERENCES bf_bales(id), transfer_id INTEGER REFERENCES bf_bale_transfers(id),
      warehouse_id INTEGER REFERENCES bf_locations(id), action TEXT NOT NULL, details TEXT NOT NULL,
      created_at TEXT NOT NULL, actor TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS bf_bale_storage (
      bale_id INTEGER PRIMARY KEY REFERENCES bf_bales(id), transfer_id INTEGER NOT NULL REFERENCES bf_bale_transfers(id),
      code TEXT NOT NULL, material_name TEXT NOT NULL, net_g INTEGER NOT NULL, signed_at TEXT NOT NULL,
      recipient TEXT NOT NULL, recorded_by TEXT NOT NULL);
    ''')
    migrate_transfer_fields(conn)
    migrate_bale_scans(conn)


def weight(raw, optional=False):
    if optional and not str(raw).strip():return None
    try:
        value=Decimal(str(raw))
        if not value.is_finite() or value<=0 or value>1000000 or value*1000!=int(value*1000):raise ValueError()
        return int(value*1000)
    except (ValueError,InvalidOperation,OverflowError):raise ValueError('Enter a positive weight in kilograms, with up to three decimal places.') from None


def stock(conn,wid):
    return dict(conn.execute("""SELECT COUNT(*) AS count,COALESCE(SUM(net_g),0) AS grams,
      COALESCE(SUM(CASE WHEN status='stored' THEN 1 ELSE 0 END),0) AS available,
      COALESCE(SUM(CASE WHEN status='stored' THEN net_g ELSE 0 END),0) AS available_g
      FROM bf_bales WHERE warehouse_id=? AND status IN ('stored','loading','received')""",(wid,)).fetchone())


def readiness(conn,wid,stamp):
    cfg=conn.execute('SELECT * FROM bf_bale_settings WHERE warehouse_id=?',(wid,)).fetchone()
    s=stock(conn,wid);reasons=[]
    if cfg and not cfg['receiving_hub'] and s['available']:
        if cfg['max_bales'] and s['count']>=math.ceil(cfg['max_bales']*cfg['warning_percent']/100):reasons.append('Bale capacity threshold reached')
        if cfg['max_g'] and s['grams']*100>=cfg['max_g']*cfg['warning_percent']:reasons.append('Warehouse weight threshold reached')
        if cfg['target_g'] and s['available_g']>=cfg['target_g']:reasons.append('Interstate load target reached')
    if conn.execute("SELECT 1 FROM bf_bale_transfers WHERE origin_id=? AND status='loading'",(wid,)).fetchone():reasons=[]
    current=conn.execute("SELECT * FROM bf_bale_pickups WHERE warehouse_id=? AND status='ready'",(wid,)).fetchone()
    if reasons:
        reason=' · '.join(reasons)
        if current:conn.execute('UPDATE bf_bale_pickups SET reason=?,updated_at=? WHERE id=?',(reason,stamp,current['id']))
        else:conn.execute("INSERT INTO bf_bale_pickups(warehouse_id,reason,status,created_at,updated_at) VALUES(?,?,'ready',?,?)",(wid,reason,stamp,stamp))
    elif current:conn.execute("UPDATE bf_bale_pickups SET status='cleared',updated_at=? WHERE id=?",(stamp,current['id']))


TRANSFER_SELECT = """SELECT t.*,m.booking_id,m.expected_bales,b.locked_at AS booking_confirmed_at,COALESCE(m.blocktexx_handover,NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.origin_id=t.origin_id AND x.destination_id=t.destination_id)) AS requires_handover
    FROM bf_bale_transfers t LEFT JOIN bf_interstate_manifests m ON m.transfer_id=t.id
    LEFT JOIN bf_interstate_bookings b ON b.id=m.booking_id"""


def warehouse_locations(conn):
    rows=conn.execute("SELECT * FROM bf_locations WHERE kind='warehouse' ORDER BY state,name").fetchall()
    if g.get('live_cycle'):
        return [w for w in rows if w['id'] in (g.live_cycle['origin_id'],g.live_cycle['destination_id'])]
    if is_office(g.user) or getattr(g,'bf_demo_warehouse',False):return rows
    assigned=conn.execute('SELECT warehouse_id FROM bf_bale_managers WHERE user_id=?',(g.user['id'],)).fetchone()
    return [w for w in rows if w['state']==g.user['working_state'] and (not assigned or assigned['warehouse_id']==w['id'])]


def register(app,db,access,require,render,success,failure,now,actor):
    def warehouse_staff(fn):
        fn.warehouse_work = True
        return access(fn)

    def allowed(wid):
        w=db().execute("SELECT * FROM bf_locations WHERE id=? AND kind='warehouse'",(wid,)).fetchone()
        if not w:abort(404)
        if g.get('live_cycle'):
            if wid not in (g.live_cycle['origin_id'],g.live_cycle['destination_id']):
                abort(403)
            return w
        if not is_office(g.user) and not getattr(g,'bf_demo_warehouse',False):
            assigned=db().execute('SELECT warehouse_id FROM bf_bale_managers WHERE user_id=?',(g.user['id'],)).fetchone()
            if w['state']!=g.user['working_state'] or (assigned and assigned['warehouse_id']!=wid):abort(403)
        return w

    def transfer(tid,side=None):
        t=db().execute(TRANSFER_SELECT+' WHERE t.id=?',(tid,)).fetchone()
        if not t:abort(404)
        if side:allowed(t[side+'_id'])
        elif not is_office(g.user) and not {t['origin_id'],t['destination_id']} & {w['id'] for w in warehouse_locations(db())}:abort(403)
        return t

    def items(tid):
        return db().execute('SELECT * FROM bf_bale_transfer_items WHERE transfer_id=? ORDER BY code',(tid,)).fetchall()

    def event(action,bid=None,tid=None,wid=None,details=''):
        db().execute('INSERT INTO bf_bale_events(bale_id,transfer_id,warehouse_id,action,details,created_at,actor) VALUES(?,?,?,?,?,?,?)',
          (bid,tid,wid,action,details,now(),actor()))

    def check_version(row):
        if str(row['version'])!=request.form.get('version'):raise ValueError('This record changed. Refresh and check it before continuing.')

    def material(mid=None):
        m=db().execute('SELECT * FROM bf_material_classes WHERE id=? AND active=1',(mid if mid is not None else request.form.get('material_id'),)).fetchone()
        if not m:raise ValueError('Choose an active material classification in Setup.')
        return m

    def view(name,**values):
        return render(name,section='bales',bale_mode=True,bale_limit_g=BALE_LIMIT_G,
                      bale_max_g=BALE_OVERRIDE_LIMIT_G,**values)

    def available_bins(ids):
        if not ids:
            return []
        marks=','.join('?' for _ in ids)
        return db().execute(f"""SELECT b.code,l.name AS warehouse,i.id AS item_id,i.material_id,m.name AS classification,
                i.material_name,i.net_g,j.code AS pod
                FROM bf_bins b JOIN bf_locations l ON l.id=b.location_id
                JOIN bf_job_bins i ON i.id=(SELECT MAX(last.id) FROM bf_job_bins last
                    JOIN bf_jobs prior ON prior.id=last.job_id WHERE last.bin_id=b.id
                    AND last.direction='collect' AND prior.status!='cancelled')
                JOIN bf_jobs j ON j.id=i.job_id JOIN bf_material_classes m ON m.id=i.material_id AND m.active=1
                WHERE b.location_id IN ({marks}) AND b.status='weighed' AND b.archived=0 AND b.truck_id IS NULL
                AND i.weighed_at IS NOT NULL AND i.net_g>0 AND i.gross_g IS NOT NULL AND i.tare_g IS NOT NULL
                AND j.pod_signed_at IS NOT NULL AND j.pod_deleted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM bf_job_bins r WHERE r.bin_id=b.id AND r.active=1)
                AND NOT EXISTS (SELECT 1 FROM bf_open_bale_sources o WHERE o.item_id=i.id)
                AND NOT EXISTS (SELECT 1 FROM bf_bale_sources c WHERE c.item_id=i.id)
                ORDER BY l.name,m.name COLLATE NOCASE,b.code""",tuple(ids)).fetchall()

    def receipt_stock(wid):
        if not wid or g.get('live_cycle') or g.get('bf_demo_token'):
            return []
        return db().execute(f"""SELECT r.*, {RECEIPT_BALANCE} AS remaining_g
            FROM bf_warehouse_receipts r JOIN bf_material_classes m ON m.id=r.material_id AND m.active=1
            WHERE r.warehouse_id=? AND r.net_g IS NOT NULL AND {RECEIPT_BALANCE}>0
            ORDER BY r.material_name COLLATE NOCASE,r.id""",(wid,)).fetchall()

    @app.get('/binflow/bales')
    @warehouse_staff
    def bf_bales():
        ws=warehouse_locations(db());selected=request.args.get('warehouse',type=int)
        if selected:allowed(selected)
        state=request.args.get('state','')
        shown=[w for w in ws if (not selected or w['id']==selected) and (not state or w['state']==state)]
        cards=[];totals={}
        for w in shown:
            s=stock(db(),w['id']);cfg=db().execute('SELECT * FROM bf_bale_settings WHERE warehouse_id=?',(w['id'],)).fetchone()
            pending=db().execute("SELECT * FROM bf_bale_pickups WHERE warehouse_id=? AND status='ready'",(w['id'],)).fetchone()
            cards.append(dict(warehouse=w,stock=s,config=cfg,pickup=pending))
            totals.setdefault(w['state'],dict(count=0,grams=0));totals[w['state']]['count']+=s['count'];totals[w['state']]['grams']+=s['grams']
        ids={w['id'] for w in shown}
        transfers=[t for t in db().execute(TRANSFER_SELECT+' ORDER BY t.id DESC') if t['origin_id'] in ids or t['destination_id'] in ids]
        rows=[]
        ready_bins=available_bins(ids)
        if ids:
            marks=','.join('?' for _ in ids)
            rows=db().execute(f"""SELECT b.id,b.code,b.material_name,b.net_g,b.status,b.created_at,b.created_by,
                (SELECT COUNT(*) FROM bf_bale_sources s WHERE s.bale_id=b.id) AS source_bins,
                (SELECT COUNT(*) FROM bf_receipt_bale_sources a WHERE a.bale_id=b.id) AS receipt_sources,
                l.name AS warehouse,l.state FROM bf_bales b JOIN bf_locations l ON l.id=b.warehouse_id
                WHERE b.warehouse_id IN ({marks}) AND b.status IN ('stored','loading','received')
                ORDER BY l.state,l.name,b.id DESC""",tuple(ids)).fetchall()
        from binflow_interstate import PLACES
        regions = {w['state'] for w in shown}
        booked = [r for r in db().execute("""SELECT b.* FROM bf_interstate_bookings b
            WHERE b.locked_at IS NOT NULL AND b.handling='scanned' AND NOT EXISTS
            (SELECT 1 FROM bf_interstate_manifests m JOIN bf_bale_transfers t ON t.id=m.transfer_id
             WHERE m.booking_id=b.id AND t.status!='cancelled') ORDER BY b.pickup_date,b.id""")
            if not g.get('live_cycle') and PLACES[r['origin']][1] in regions]
        return view('bales',booked=booked,places=PLACES,cards=cards,totals=totals,warehouses=ws,selected=selected,state=state,transfers=transfers,bales=rows,ready_bins=ready_bins)

    def source_item(b, wid, mid):
        if b['location_id']!=wid or b['truck_id'] or b['status']!='weighed':
            raise ValueError(f"{b['code']}: receive and weigh this bin at the selected warehouse first.")
        if db().execute('SELECT 1 FROM bf_job_bins WHERE bin_id=? AND active=1',(b['id'],)).fetchone():
            raise ValueError(f"{b['code']}: this bin is reserved for another job.")
        i=db().execute("""SELECT i.*,j.pod_signed_at,j.pod_deleted_at FROM bf_job_bins i
            JOIN bf_jobs j ON j.id=i.job_id WHERE i.bin_id=? AND i.direction='collect'
            AND j.status!='cancelled' ORDER BY i.id DESC LIMIT 1""",(b['id'],)).fetchone()
        if (not i or not i['weighed_at'] or i['gross_g'] is None
                or i['tare_g'] is None or not i['material_id'] or (i['net_g'] is None or i['net_g']<=0)):
            raise ValueError(f"{b['code']}: weigh and classify its collected material on the POD first.")
        if not i['pod_signed_at'] or i['pod_deleted_at']:
            raise ValueError(f"{b['code']}: sign off this collection’s warehouse POD before baling.")
        if mid is not None and i['material_id']!=mid:
            raise ValueError(f"{b['code']}: material is {i['material_name']}. Only bins matching the selected classification can be added.")
        if db().execute("""SELECT 1 FROM bf_bale_sources WHERE item_id=?
            UNION ALL SELECT 1 FROM bf_open_bale_sources WHERE item_id=?""",(i['id'],i['id'])).fetchone():
            raise ValueError(f"{b['code']}: these contents have already been used in a bale.")
        return i

    def draft_rows(key):
        bins = db().execute("""SELECT s.*,s.bin_code AS code,s.material_name AS material,i.job_id
            FROM bf_open_bale_sources s JOIN bf_job_bins i ON i.id=s.item_id
            WHERE s.draft_key=? ORDER BY s.event_id""",(key,)).fetchall()
        receipts = db().execute("""SELECT -a.id AS item_id, NULL AS bin_id, r.id AS receipt_id,
            r.code, r.code AS bin_code, r.warehouse_id, r.material_id, r.material_name, r.material_name AS material,
            r.client_name, r.package_type, a.net_g,a.scanned_at,a.scanned_by,a.override_total_g
            FROM bf_receipt_bale_sources a JOIN bf_warehouse_receipts r ON r.id=a.receipt_id
            WHERE a.draft_key=? AND a.bale_id IS NULL ORDER BY a.id""",(key,)).fetchall()
        return [*bins,*receipts]

    def scan_receipt(r, key, rows, mid, wid, action):
        if r['warehouse_id'] != wid or r['net_g'] is None:
            raise ValueError('Receive and weigh this package at the selected warehouse first.')
        if mid is not None and r['material_id'] != mid:
            raise ValueError('This package has a different material classification.')
        saved = next((s for s in rows if 'receipt_id' in s.keys() and s['receipt_id']==r['id']),None)
        if action=='undo':
            if not saved or request.form.get('source_item',type=int)!=saved['item_id']:
                raise ValueError('Refresh this bale and check the current receipt allocation.')
            db().execute('DELETE FROM bf_receipt_bale_sources WHERE id=? AND bale_id IS NULL',(-saved['item_id'],))
        elif saved and request.form.get('portion_kg') and weight(request.form['portion_kg']) != saved['net_g']:
            raise ValueError(f"This bale already has {saved['net_g']/1000:g} kg from {r['code']}. Undo the allocation to change it.")
        elif not saved:
            material(r['material_id'])
            if len(rows)>=200:
                raise ValueError('Use at most 200 sources per bale.')
            remaining = receipt_remaining_g(db(),r['id'])
            if remaining is None or remaining<=0:
                raise ValueError('This receipt has no stock left to allocate.')
            if not request.form.get('portion_kg'):
                current=sum(s['net_g'] for s in rows)
                db().rollback()
                return jsonify(ok=False,quantity_required=True,code=r['code'],remaining_g=remaining,
                               target_space_g=max(BALE_LIMIT_G-current,0),client_name=r['client_name'],
                               package_type=r['package_type'],material_name=r['material_name'])
            portion = weight(request.form['portion_kg'])
            if portion>remaining:
                raise ValueError(f'Only {remaining/1000:g} kg remains on this receipt. Enter a smaller portion.')
            projected = sum(s['net_g'] for s in rows)+portion
            check_bale_limit(projected)
            override=projected>BALE_LIMIT_G
            if override and (request.form.get('override_total_g',type=int)!=projected
                             or request.form.get('override_item_id',type=int)!=-r['id']):
                db().rollback()
                return jsonify(ok=False,override_required=True,sources=[dict(s) for s in rows],projected_g=projected,
                               item_id=-r['id'],code=r['code'],portion_kg=str(Decimal(portion)/1000),
                               message=f"{r['code']} would take this bale to {projected/1000:g} kg."),409
            db().execute("""INSERT INTO bf_receipt_bale_sources
                (receipt_id,draft_key,net_g,scanned_at,scanned_by,override_total_g)
                VALUES(?,?,?,?,?,?)""",(r['id'],key,portion,now(),actor(),projected if override else None))
        current=[dict(s) for s in draft_rows(key)]
        db().commit()
        return jsonify(ok=True,sources=current,code=r['code'],receipt_id=r['id'],
                       duplicate=bool(saved and action!='undo'))

    def draft_key():
        key = request.form.get('request_key','')
        if not 20 <= len(key) <= 100:
            raise ValueError('Refresh the Create bale page before scanning.')
        return key

    @app.post('/binflow/bales/source-scan')
    @warehouse_staff
    def bf_bale_source_scan():
        try:
            key = draft_key()
            wid = request.form.get('warehouse_id',type=int)
            allowed(wid)
            db().execute('BEGIN IMMEDIATE')
            if db().execute('SELECT 1 FROM bf_bales WHERE request_key=?',(key,)).fetchone():
                raise ValueError('This bale has already been finished. Open a new bale.')
            rows = draft_rows(key)
            mid = request.form.get('material_id',type=int)
            if rows and mid is None:
                mid = rows[0]['material_id']
            if rows and (rows[0]['warehouse_id'] != wid or rows[0]['material_id'] != mid):
                raise ValueError('Open the bale at its original warehouse with its original material.')
            code = request.form.get('code','').strip()
            action=request.form.get('action','scan')
            if action not in ('scan','undo'):
                raise ValueError('Choose scan or undo.')
            if '/binflow/warehouse/receipts/qr/' in code or '/binflow/qr/' in code:
                code=urlparse(code).path.rstrip('/').split('/')[-1]
            b=db().execute('SELECT * FROM bf_bins WHERE code=? OR token=?',(code.upper(),code)).fetchone()
            if not b:
                if not (g.get('live_cycle') or g.get('bf_demo_token')):
                    r=db().execute('SELECT * FROM bf_warehouse_receipts WHERE warehouse_id=? AND (code=? OR token=?)',
                                   (wid,code.upper(),code)).fetchone()
                    if r:
                        return scan_receipt(r,key,rows,mid,wid,action)
                raise ValueError('QR code not recognised. Scan a bin or warehouse receipt from this warehouse.')
            saved = next((row for row in rows if row['bin_id']==b['id']), None)
            undo = action=='undo'
            if undo:
                if not saved or request.form.get('source_item',type=int)!=saved['item_id']:
                    raise ValueError('Refresh the open bale to review its current scans.')
                last_event = db().execute('SELECT MAX(id) FROM bf_events WHERE bin_id=?',(b['id'],)).fetchone()[0]
                reserved = db().execute('SELECT 1 FROM bf_job_bins WHERE bin_id=? AND active=1',(b['id'],)).fetchone()
                if (b['archived'] or b['truck_id'] or b['location_id']!=wid or b['status']!='empty'
                        or reserved or last_event!=saved['event_id']):
                    raise ValueError('This bin has already been used or changed. Its material stays with the open bale.')
                db().execute('DELETE FROM bf_open_bale_sources WHERE item_id=?',(saved['item_id'],))
                db().execute("UPDATE bf_bins SET status='weighed' WHERE id=?",(b['id'],))
                db().execute("""INSERT INTO bf_events(bin_id,job_id,event,from_location,to_location,actor,notes,created_at)
                    VALUES(?,?,'Baling scan reversed',?,?,?,'Contents confirmed back in bin',?)""",
                    (b['id'],saved['job_id'],wid,wid,actor(),now()))
            elif saved and b['status']=='weighed':
                raise ValueError('This bin was already scanned into this bale. Scan a new collection into a separate bale.')
            elif not saved:
                if b['archived'] or len(rows)>=200:
                    raise ValueError('Use a current bin and at most 200 bins per bale.')
                i = source_item(b,wid,mid)
                if 'expected_item' in request.form and request.form.get('expected_item',type=int) != i['id']:
                    raise ValueError('This bin has a new collection. Select it again after reviewing the updated stock.')
                mid = i['material_id']
                material(mid)
                projected = sum(row['net_g'] for row in rows) + i['net_g']
                if projected > BALE_OVERRIDE_LIMIT_G:
                    db().rollback()
                    return jsonify(ok=False,sources=[dict(row) for row in rows],
                        message=f'{projected/1000:g} kg exceeds the {BALE_OVERRIDE_LIMIT_G / 1000:g} kg maximum. Keep the bin full and choose a lighter bin or start another bale.'),409
                override = projected > BALE_LIMIT_G
                note = i['material_name']
                if override:
                    if (request.form.get('override_total_g',type=int) != projected
                            or request.form.get('override_item_id',type=int) != i['id']):
                        db().rollback()
                        return jsonify(ok=False,override_required=True,sources=[dict(row) for row in rows],projected_g=projected,
                            item_id=i['id'],code=b['code'],message=f"{b['code']} would take this bale to {projected/1000:g} kg."),409
                    note += f' · Capacity override approved for {projected/1000:g} kg'
                stamp, who = now(), actor()
                event_id = db().execute("""INSERT INTO bf_events(bin_id,job_id,event,from_location,to_location,actor,notes,created_at)
                    VALUES(?,?,'Emptied into open bale',?,?,?,?,?)""",
                    (b['id'],i['job_id'],wid,wid,who,note,stamp)).lastrowid
                db().execute("""INSERT INTO bf_open_bale_sources
                    (draft_key,warehouse_id,item_id,bin_id,bin_code,material_id,material_name,net_g,scanned_at,scanned_by,event_id,override_total_g)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (key,wid,i['id'],b['id'],b['code'],mid,i['material_name'],i['net_g'],stamp,who,event_id,projected if override else None))
                db().execute("UPDATE bf_bins SET status='empty' WHERE id=?",(b['id'],))
            current = [dict(row) for row in draft_rows(key)]
            result = next((row for row in current if row['bin_id']==b['id']),{})
            db().commit()
            return jsonify(ok=True,sources=current,duplicate=bool(saved and not undo),**result)
        except ValueError as error:
            db().rollback()
            return jsonify(ok=False,message=str(error)),409

    @app.route('/binflow/bales/new',methods=['GET','POST'])
    @warehouse_staff
    def bf_bale_new():
        if request.method=='POST':
            try:
                wid=int(request.form.get('warehouse_id','0'));allowed(wid)
                key=draft_key()
                db().execute('BEGIN IMMEDIATE')
                old=db().execute('SELECT * FROM bf_bales WHERE request_key=?',(key,)).fetchone()
                if old:
                    allowed(old['origin_id']);return success('This bale was already created.','bf_bale',bid=old['id'])
                codes=request.form.getlist('source_code');versions=request.form.getlist('source_item')
                if not codes or len(codes)>200 or len(codes)!=len(versions):
                    raise ValueError('Scan between 1 and 200 stock sources before creating the bale.')
                sources=draft_rows(key)
                if (not sources or sources[0]['warehouse_id']!=wid or
                        sources[0]['material_id']!=request.form.get('material_id',type=int) or
                        sorted(zip(codes,versions))!=sorted((s['bin_code'],str(s['item_id'])) for s in sources)):
                    raise ValueError('The saved scans differ from this form. Reopen the bale and review its bins.')
                if db().execute("""SELECT 1 FROM bf_open_bale_sources s JOIN bf_job_bins i ON i.id=s.item_id
                        JOIN bf_jobs j ON j.id=i.job_id WHERE s.draft_key=? AND
                        (j.pod_signed_at IS NULL OR j.pod_deleted_at IS NOT NULL OR i.weighed_at IS NULL OR i.gross_g IS NULL OR i.tare_g IS NULL
                        OR i.net_g IS NOT s.net_g OR i.material_id IS NOT s.material_id) LIMIT 1""",(key,)).fetchone():
                    raise ValueError('Review the source weights and warehouse POD sign-off before finishing this bale.')
                grams = sum(source['net_g'] for source in sources)
                check_bale_limit(grams)
                approvals = [s for s in sources if s['override_total_g']]
                finish_override = (grams > BALE_LIMIT_G
                    and max((s['override_total_g'] for s in approvals), default=0) < grams)
                if finish_override and request.form.get('approve_draft_g',type=int) != grams:
                    raise ValueError('Confirm the capacity override for this saved draft before creating the bale.')
                bid=db().execute('''INSERT INTO bf_bales(token,request_key,origin_id,warehouse_id,material_id,material_name,net_g,created_at,created_by)
                  VALUES(?,?,?,?,?,?,?,?,?)''',(secrets.token_hex(24),key,wid,wid,sources[0]['material_id'],sources[0]['material_name'],grams,now(),actor())).lastrowid
                db().execute('UPDATE bf_bales SET code=? WHERE id=?',(f'BA{bid:07d}',bid))
                db().execute("""INSERT INTO bf_bale_sources
                    SELECT ?,item_id,bin_id,bin_code,material_id,material_name,net_g,scanned_at,scanned_by
                    FROM bf_open_bale_sources WHERE draft_key=?""",(bid,key))
                db().execute('DELETE FROM bf_open_bale_sources WHERE draft_key=?',(key,))
                receipt_count=db().execute("""UPDATE bf_receipt_bale_sources SET bale_id=?
                    WHERE draft_key=? AND bale_id IS NULL""",(bid,key)).rowcount
                if grams > BALE_LIMIT_G:
                    signers = [s['scanned_by'] for s in approvals]
                    if finish_override:
                        signers.append(actor())
                    event('Capacity override · '+f'{grams/1000:g} kg',bid,wid=wid,
                          details=json.dumps(dict(net_g=grams,approved_by=signers)))
                creation='Bale created from weighed stock' if receipt_count else 'Bale created from weighed bins'
                event(creation,bid,wid=wid,details=json.dumps(dict(net_g=grams,material=sources[0]['material_name'])))
                readiness(db(),wid,now())
                return success('Bale created. Print and attach its label.','bf_bale',bid=bid)
            except (ValueError,InvalidOperation) as error:return failure(error,'bf_bale_new',draft=request.form.get('request_key',''))
        if request.args.get('stock') == '1':
            wid = request.args.get('warehouse',type=int)
            allowed(wid)
            return render_template('binflow/bale_available.html',ready_bins=available_bins((wid,)),ready_receipts=receipt_stock(wid)), 200, {'Cache-Control':'no-store'}
        key=request.args.get('draft') or secrets.token_urlsafe(24)
        closed=db().execute('SELECT id,origin_id FROM bf_bales WHERE request_key=?',(key,)).fetchone()
        if closed:
            allowed(closed['origin_id'])
            return redirect(url_for('bf_bale',bid=closed['id']))
        rows=draft_rows(key)
        selected=request.args.get('warehouse',type=int)
        if rows:
            selected=rows[0]['warehouse_id']
        if selected is not None:
            allowed(selected)
        ws=warehouse_locations(db())
        if selected is None and ws:
            selected = g.live_cycle['origin_id'] if g.get('live_cycle') else ws[0]['id']
        visible={w['id'] for w in ws}
        drafts=[r for r in db().execute("""SELECT s.draft_key,s.warehouse_id,l.name AS warehouse,
            s.material_name,COUNT(*) AS bins,MIN(s.scanned_at) AS first_scan FROM (
                SELECT draft_key,warehouse_id,material_name,scanned_at FROM bf_open_bale_sources
                UNION ALL SELECT a.draft_key,r.warehouse_id,r.material_name,a.scanned_at
                FROM bf_receipt_bale_sources a JOIN bf_warehouse_receipts r ON r.id=a.receipt_id WHERE a.bale_id IS NULL
            ) s JOIN bf_locations l ON l.id=s.warehouse_id GROUP BY s.draft_key ORDER BY first_scan""")
            if r['warehouse_id'] in visible and r['draft_key']!=key]
        mid=rows[0]['material_id'] if rows else None
        receipts=receipt_stock(selected)
        selected_receipt=next((r for r in receipts if r['id']==request.args.get('receipt',type=int)),None)
        return view('bale_new',warehouses=ws,selected=selected,request_key=key,selected_material=mid,
          sources=[dict(s) for s in rows],drafts=drafts,ready_bins=available_bins((selected,)) if selected else [],
          ready_receipts=receipts,selected_receipt=selected_receipt,
          materials=db().execute('SELECT * FROM bf_material_classes WHERE active=1 OR id=? ORDER BY name',(mid,)).fetchall())

    def bale(bid):
        b=db().execute('SELECT * FROM bf_bales WHERE id=?',(bid,)).fetchone()
        if not b:abort(404)
        own={w['id'] for w in warehouse_locations(db())}
        if not is_office(g.user) and not ({b['origin_id'],b['warehouse_id']} & own):
            latest=db().execute('SELECT t.* FROM bf_bale_transfers t JOIN bf_bale_transfer_items i ON i.transfer_id=t.id WHERE i.bale_id=? ORDER BY t.id DESC LIMIT 1',(bid,)).fetchone()
            if not latest or latest['destination_id'] not in own:abort(403)
        return b

    @app.get('/binflow/bales/<int:bid>')
    @warehouse_staff
    def bf_bale(bid):
        b=bale(bid)
        return view('bale',bale=b,warehouse=db().execute('SELECT * FROM bf_locations WHERE id=?',(b['warehouse_id'],)).fetchone(),
          sources=db().execute('SELECT s.*,i.job_id FROM bf_bale_sources s JOIN bf_job_bins i ON i.id=s.item_id WHERE s.bale_id=? ORDER BY s.bin_code',(bid,)).fetchall(),
          receipt_warehouses={w['id'] for w in warehouse_locations(db())},
          receipt_sources=db().execute("""SELECT r.id,r.code,r.warehouse_id,r.material_name,r.client_name,r.package_type,a.net_g
              FROM bf_receipt_bale_sources a JOIN bf_warehouse_receipts r ON r.id=a.receipt_id
              WHERE a.bale_id=? ORDER BY r.code""",(bid,)).fetchall(),
          history=db().execute('SELECT * FROM bf_bale_events WHERE bale_id=? ORDER BY id',(bid,)).fetchall(),
          materials=db().execute('SELECT * FROM bf_material_classes WHERE active=1 ORDER BY name').fetchall())

    def void_bale(b, reason, action='Bale voided'):
        if b['status'] != 'stored':
            raise ValueError('Only unallocated stored bales can be deleted. Remove the bale from its loading manifest first; dispatched or signed-off bales cannot be deleted.')
        if not reason or len(reason) > 500:
            raise ValueError('Enter a deletion reason (up to 500 characters).')
        db().execute("UPDATE bf_bales SET status='void',warehouse_id=NULL,version=version+1 WHERE id=?",(b['id'],))
        event(action,b['id'],wid=b['warehouse_id'],details=reason)
        readiness(db(),b['warehouse_id'],now())

    @app.post('/binflow/bales/<int:bid>/delete')
    @warehouse_staff
    def bf_bale_delete(bid):
        state = None
        try:
            db().execute('BEGIN IMMEDIATE')
            b = bale(bid)
            # Check the current depot, not just permission to view the origin history.
            if b['status'] == 'void':
                raise ValueError('This bale has already been deleted.')
            if b['warehouse_id'] is None:
                raise ValueError('Dispatched or signed-off bales cannot be deleted.')
            depot = allowed(b['warehouse_id'])
            state = depot['state']
            check_version(b)
            void_bale(b, request.form.get('reason','').strip(), 'Bale deleted')
            return success(f"{b['code']} deleted from warehouse stock. Reason saved in bale history.", 'bf_warehouse', state=state)
        except ValueError as error:
            return failure(error, 'bf_warehouse', **({'state':state} if state else {}))

    @app.post('/binflow/bales/<int:bid>/correct')
    @warehouse_staff
    def bf_bale_correct(bid):
        try:
            db().execute('BEGIN IMMEDIATE');b=bale(bid);allowed(b['warehouse_id']);check_version(b)
            if b['status']!='stored':raise ValueError('Only unallocated stored bales can be corrected or voided.')
            reason=request.form.get('reason','').strip()
            if not reason or len(reason)>500:raise ValueError('Enter a correction reason (up to 500 characters).')
            if request.form.get('action')=='void':
                void_bale(b, reason)
            else:
                m=material();grams=weight(request.form.get('weight',''))
                if grams != b['net_g']:
                    check_bale_limit(grams)
                    if grams > BALE_LIMIT_G and request.form.get('approve_correction') != 'yes':
                        raise ValueError(f'Confirm the capacity override for a corrected weight above {BALE_LIMIT_G / 1000:g} kg.')
                    if grams > BALE_LIMIT_G:
                        event(f'Capacity override · {grams/1000:g} kg',bid,wid=b['warehouse_id'],details=reason)
                if m['id']!=b['material_id'] and db().execute("""SELECT 1 FROM bf_bale_sources WHERE bale_id=?
                        UNION ALL SELECT 1 FROM bf_receipt_bale_sources WHERE bale_id=? LIMIT 1""",(bid,bid)).fetchone():
                    raise ValueError('Material is locked to the scanned sources. It cannot be changed.')
                db().execute('UPDATE bf_bales SET net_g=?,material_id=?,material_name=?,version=version+1 WHERE id=?',(grams,m['id'],m['name'],bid))
                event('Bale corrected; label reprint required',bid,wid=b['warehouse_id'],details=json.dumps(dict(reason=reason,old_g=b['net_g'],new_g=grams,old_material=b['material_name'],material=m['name'])))
            readiness(db(),b['warehouse_id'],now())
            return success('Bale updated. Reprint the label if corrected.','bf_bale',bid=bid)
        except ValueError as error:return failure(error,'bf_bale',bid=bid)

    @app.get('/binflow/bales/qr/<token>')
    @warehouse_staff
    def bf_bale_qr(token):
        b=db().execute('SELECT id FROM bf_bales WHERE token=?',(token,)).fetchone()
        if not b:abort(404)
        bale(b['id']);return redirect(url_for('bf_bale',bid=b['id']))

    @app.get('/binflow/bales/<int:bid>/label')
    @warehouse_staff
    def bf_bale_label(bid):
        b=bale(bid)
        if b['status']=='void':abort(410)
        output = request.args.get('output')
        if output in ('thermal', 'thermal-preview'):
            from pathlib import Path
            from binflow_bale_label import thermal_label
            preview = output == 'thermal-preview'
            data = thermal_label(b, url_for('bf_bale_qr', token=b['token'], _external=True),
                                 str(Path(app.static_folder) / 'blocktexx-logo-tagline.png'),
                                 app.jinja_env.filters['display_date'](b['created_at']),
                                 app.jinja_env.filters['bfkg'](b['net_g']),
                                 preview=preview, training=bool(g.get('bf_demo_token')))
            if preview:
                return app.response_class(data, mimetype='image/svg+xml')
            return send_file(io.BytesIO(data), mimetype='application/pdf',
                             download_name=f"{b['code']}-100x150mm.pdf")
        return view('bale_label',bale=b)

    @app.get('/binflow/bales/<int:bid>/qr.png')
    @warehouse_staff
    def bf_bale_image(bid):
        import qrcode
        b=bale(bid);out=io.BytesIO()
        qrcode.make(url_for('bf_bale_qr',token=b['token'],_external=True)).save(out,format='PNG');out.seek(0)
        return send_file(out,mimetype='image/png')

    @app.route('/binflow/bales/settings',methods=['GET','POST'])
    @require('binflow_office')
    def bf_bale_settings():
        if request.method=='POST':
            try:
                wid=int(request.form.get('warehouse_id','0'));w=allowed(wid)
                db().execute('BEGIN IMMEDIATE')
                cfg=db().execute('SELECT * FROM bf_bale_settings WHERE warehouse_id=?',(wid,)).fetchone()
                if request.form.get('version')!=str(cfg['version'] if cfg else 0):raise ValueError('Settings changed. Refresh before saving.')
                count=int(request.form['max_bales']) if request.form.get('max_bales') else None
                if count is not None and not 1<=count<=1000000:raise ValueError('Enter a bale capacity of at least one.')
                percent=int(request.form.get('warning_percent','90'))
                if not 1<=percent<=100:raise ValueError('The warning threshold must be between 1% and 100%.')
                hub=int(request.form.get('receiving_hub')=='yes')
                if hub and w['state']!='QLD':raise ValueError('The Brisbane receiving depot must be in QLD.')
                maxg=weight(request.form.get('max_kg',''),True);target=weight(request.form.get('target_kg',''),True)
                db().execute('''INSERT INTO bf_bale_settings VALUES(?,?,?,?,?,?,1,?,?) ON CONFLICT(warehouse_id) DO UPDATE SET
                  max_bales=excluded.max_bales,max_g=excluded.max_g,target_g=excluded.target_g,warning_percent=excluded.warning_percent,
                  receiving_hub=excluded.receiving_hub,version=bf_bale_settings.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by''',
                  (wid,count,maxg,target,percent,hub,now(),actor()))
                event('Warehouse bale limits updated',wid=wid,details=json.dumps(dict(max_bales=count,max_g=maxg,target_g=target,warning_percent=percent,receiving_hub=hub)))
                readiness(db(),wid,now())
                return success('Warehouse limits saved.','bf_bale_settings')
            except ValueError as error:return failure(error,'bf_bale_settings')
        cfg={r['warehouse_id']:dict(r) for r in db().execute('SELECT * FROM bf_bale_settings')}
        managers=db().execute("SELECT u.id,u.first_name,u.last_name,u.working_state,u.business_role,u.extra_business_roles,m.warehouse_id FROM users u LEFT JOIN bf_bale_managers m ON m.user_id=u.id WHERE u.role='employee' AND u.status='active' ORDER BY u.first_name").fetchall()
        return view('bale_settings',warehouses=warehouse_locations(db()),configs=cfg,managers=[m for m in managers if {'manager','warehouse','driver'}.intersection(assigned_roles(m))])

    @app.post('/binflow/bales/managers')
    @require('binflow_office')
    def bf_bale_managers():
        try:
            uid=int(request.form.get('user_id','0'));wid=int(request.form.get('warehouse_id','0'));w=allowed(wid)
            u=db().execute("SELECT * FROM users WHERE id=? AND role='employee' AND status='active'",(uid,)).fetchone()
            if not u or not {'manager','warehouse','driver'}.intersection(assigned_roles(u)) or u['working_state']!=w['state']:
                raise ValueError('Choose an active driver, manager or warehouse employee in the warehouse’s state.')
            db().execute('INSERT INTO bf_bale_managers VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET warehouse_id=excluded.warehouse_id',(uid,wid))
            event('Warehouse manager assigned',wid=wid,details=str(uid))
            return success('Warehouse assigned. They use their own staff login.','bf_bale_settings')
        except ValueError as error:return failure(error,'bf_bale_settings')

    @app.route('/binflow/bales/transfers/new',methods=['GET','POST'])
    @warehouse_staff
    def bf_bale_transfer_new():
        from binflow_interstate import PLACES
        bid = request.args.get('booking',type=int)
        booking = None
        origins = warehouse_locations(db())
        if g.get('live_cycle'):
            origins=[w for w in origins if w['id']==g.live_cycle['origin_id']]
            destinations=db().execute("SELECT *,1 AS hub FROM bf_locations WHERE id=?",(g.live_cycle['destination_id'],)).fetchall()
        elif 'booking' in request.args:
            booking = db().execute("""SELECT * FROM bf_interstate_bookings WHERE id=?
                AND locked_at IS NOT NULL AND handling='scanned'""",(bid,)).fetchone()
            if not booking: abort(404)
            origins = [w for w in origins if w['state']==PLACES[booking['origin']][1]]
            if not origins and not is_office(g.user): abort(403)
            destinations = db().execute("""SELECT l.*,COALESCE(s.receiving_hub,0) AS hub
                FROM bf_locations l LEFT JOIN bf_bale_settings s ON s.warehouse_id=l.id
                WHERE l.kind='warehouse' AND l.state=? ORDER BY l.name""",(PLACES[booking['destination']][1],)).fetchall()
        else:
            destinations = db().execute("""SELECT l.*,1 AS hub FROM bf_locations l JOIN bf_bale_settings s ON s.warehouse_id=l.id
                WHERE s.receiving_hub=1 AND l.state='QLD' AND l.kind='warehouse' ORDER BY l.name""").fetchall()
        if request.method=='POST':
            try:
                oid=int(request.form.get('origin_id','0'));origin=allowed(oid)
                did=int(request.form.get('destination_id','0'))
                dest = next((w for w in destinations if w['id']==did),None)
                if not dest or oid==did or oid not in {w['id'] for w in origins}:
                    raise ValueError('Choose departure and receiving warehouses on this route.' if booking else 'Choose a different configured Brisbane receiving depot.')
                if booking:
                    expected = request.form.get('expected_bales',type=int)
                    if not expected or not 1<=expected<=10000:
                        raise ValueError('Enter the number of bales expected on this load (1–10,000).')
                    handover = int(request.form.get('storage_handover')=='yes')
                    if handover and not (dest['hub'] and dest['state']=='QLD'):
                        raise ValueError('Select a Brisbane receiving hub for a BlockTexx storage handover.')
                vehicle_type = request.form.get('vehicle_type','')
                if vehicle_type not in VEHICLE_TYPES:
                    raise ValueError('Choose SINGLE, B DOUBLE or RIGID.')
                vehicle = request.form.get('vehicle','').strip()
                if len(vehicle)>150:
                    raise ValueError('Enter a registration of up to 150 characters.')
                payload = weight(request.form.get('payload',''),optional=True)
                key = request.form.get('request_key','')
                if not 20<=len(key)<=100:raise ValueError('Refresh the transfer form and try again.')
                db().execute('BEGIN IMMEDIATE')
                if booking:
                    if not db().execute('SELECT 1 FROM bf_interstate_bookings WHERE id=? AND version=? AND locked_at IS NOT NULL',
                                        (bid,booking['version'])).fetchone():
                        raise ValueError('The booking changed. Review its confirmed dates before creating a manifest.')
                    active = db().execute(TRANSFER_SELECT+" WHERE m.booking_id=? AND t.status!='cancelled'",(bid,)).fetchone()
                    if active:
                        allowed(active['origin_id'])
                        return success('This booking already has a manifest.','bf_bale_transfer',tid=active['id'])
                old=db().execute(TRANSFER_SELECT+' WHERE t.request_key=?',(key,)).fetchone()
                if old:
                    if old['booking_id']!=bid: raise ValueError('Reopen this booking to start a manifest.')
                    allowed(old['origin_id']);return success('Transfer already created.','bf_bale_transfer',tid=old['id'])
                supplier = db().execute("""SELECT id,customer_site FROM bf_supplier_site_profiles
                    WHERE id=? AND category='industry-suppliers'""",(request.form.get('carrier_supplier_id',type=int),)).fetchone()
                if not supplier:
                    raise ValueError('Choose a carrier from Industry Suppliers.')
                pickup=db().execute("SELECT id FROM bf_bale_pickups WHERE warehouse_id=? AND status='ready'",(oid,)).fetchone()
                tid=db().execute('''INSERT INTO bf_bale_transfers(request_key,origin_id,destination_id,origin_name,destination_name,carrier,carrier_supplier_id,vehicle_type,vehicle,payload_g,created_at,created_by,pickup_id)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',(key,oid,did,origin['name'],dest['name'],supplier['customer_site'],supplier['id'],vehicle_type,vehicle,payload,now(),actor(),pickup['id'] if pickup else None)).lastrowid
                db().execute('UPDATE bf_bale_transfers SET code=? WHERE id=?',(f'BT{tid:06d}',tid))
                if booking:
                    db().execute('INSERT INTO bf_interstate_manifests(transfer_id,booking_id,expected_bales,blocktexx_handover) VALUES(?,?,?,?)',
                                 (tid,bid,expected,handover))
                if pickup:db().execute("UPDATE bf_bale_pickups SET status='actioned',updated_at=? WHERE id=?",(now(),pickup['id']))
                event('Transfer opened',tid=tid,wid=oid);readiness(db(),oid,now())
                return success('Transfer ready. Scan each bale as it goes onto the truck.','bf_bale_transfer',tid=tid)
            except ValueError as error:
                return failure(error,'bf_bale_transfer_new',**({'booking':bid} if booking else {}))
        carriers = db().execute("""SELECT id,customer_site,suburb,state,address FROM bf_supplier_site_profiles
            WHERE category='industry-suppliers' ORDER BY customer_site COLLATE NOCASE,state,suburb,address,id""").fetchall()
        if g.get('live_cycle'):
            carriers=[r for r in carriers if r['id']==g.live_cycle['carrier_id']]
        return view('bale_transfer_new',carriers=carriers,vehicle_types=VEHICLE_TYPES,warehouses=origins,selected=request.args.get('warehouse',type=int),
                    request_key=secrets.token_urlsafe(24),destinations=destinations,booking=booking)

    @app.get('/binflow/bales/transfers/<int:tid>')
    @warehouse_staff
    def bf_bale_transfer(tid):
        t=transfer(tid);rows=items(tid);own={w['id'] for w in warehouse_locations(db())}
        return view('bale_transfer',transfer=t,items=rows,total=sum(i['net_g'] for i in rows),
          origin_access=t['origin_id'] in own,destination_access=t['destination_id'] in own)

    @app.post('/binflow/bales/transfers/<int:tid>/scan')
    @warehouse_staff
    def bf_bale_scan(tid):
        try:
            db().execute('BEGIN IMMEDIATE')
            previous = device_scans.previous(db())
            if previous is not None:
                db().rollback()
                return previous
            t=transfer(tid)
            action=request.form.get('action')
            if action not in ('load','receive'):raise ValueError('Choose load or receive.')
            allowed(t['origin_id'] if action=='load' else t['destination_id'])
            code=request.form.get('code','').strip()[:500]
            if '/binflow/bales/qr/' in code:code=urlparse(code).path.rstrip('/').split('/')[-1]
            b=db().execute('SELECT * FROM bf_bales WHERE code=? OR token=?',(code.upper(),code)).fetchone()
            if not b:raise ValueError('Bale not found. Scan its BINFLOW bale label or enter its BA number.')
            existing=db().execute('SELECT * FROM bf_bale_transfer_items WHERE transfer_id=? AND bale_id=?',(tid,b['id'])).fetchone()
            duplicate=bool(existing and (action=='load' or existing['received_at']))
            if action=='load':
                if t['booking_id'] and not t['booking_confirmed_at']:
                    raise ValueError('Loading is on hold until SB Empire confirms the booking dates.')
                if t['status']!='loading':raise ValueError('This manifest is locked after dispatch.')
                if not duplicate:
                    if b['status']!='stored' or b['warehouse_id']!=t['origin_id']:raise ValueError('This bale is not available at the departure warehouse.')
                    loaded=items(tid)
                    if t['expected_bales'] and len(loaded)>=t['expected_bales']:
                        raise ValueError('All expected bales have been scanned for this load.')
                    total=sum(i['net_g'] for i in loaded)
                    if t['payload_g'] is not None and total+b['net_g']>t['payload_g']:raise ValueError('This bale would exceed the confirmed truck payload limit.')
                    db().execute('INSERT INTO bf_bale_transfer_items VALUES(?,?,?,?,?,?,?,?,?)',(tid,b['id'],b['code'],b['material_name'],b['net_g'],now(),actor(),None,None))
                    db().execute("UPDATE bf_bales SET status='loading',version=version+1 WHERE id=?",(b['id'],))
                    event('Scanned onto truck',b['id'],tid,t['origin_id'])
            else:
                if t['status'] not in ('transit','received'):raise ValueError('This transfer is not awaiting warehouse receipt.')
                if not existing:raise ValueError('This bale is not on this truck manifest.')
                if not duplicate:
                    if b['status']!='transit':raise ValueError('This bale is not in transit.')
                    db().execute('UPDATE bf_bale_transfer_items SET received_at=?,received_by=? WHERE transfer_id=? AND bale_id=?',(now(),actor(),tid,b['id']))
                    db().execute("UPDATE bf_bales SET status=?,warehouse_id=?,version=version+1 WHERE id=?",
                                 ('received' if t['requires_handover'] else 'stored',t['destination_id'],b['id']))
                    event('Scanned into Brisbane depot' if t['requires_handover'] else 'Scanned into receiving warehouse',b['id'],tid,t['destination_id'])
                    if not t['requires_handover']: readiness(db(),t['destination_id'],now())
                    if not db().execute('SELECT 1 FROM bf_bale_transfer_items WHERE transfer_id=? AND received_at IS NULL',(tid,)).fetchone():
                        db().execute("UPDATE bf_bale_transfers SET status='received',received_at=? WHERE id=?",(now(),tid))
            if not duplicate:db().execute('UPDATE bf_bale_transfers SET version=version+1 WHERE id=?',(tid,))
            device_scans.record(db(), now())
            db().commit();t=transfer(tid);rows=items(tid)
            return jsonify(ok=True,duplicate=duplicate,message=('Already recorded: ' if duplicate else 'Scan saved: ')+b['code'],version=t['version'],stage=t['status'],redirect=url_for('bf_bale_transfer',tid=tid),
              html=render_template('binflow/bale_manifest.html',transfer=t,items=rows,total=sum(i['net_g'] for i in rows)))
        except ValueError as error:
            db().rollback();return jsonify(ok=False,message=str(error)),409

    @app.post('/binflow/bales/transfers/<int:tid>/action')
    @warehouse_staff
    def bf_bale_transfer_action(tid):
        try:
            db().execute('BEGIN IMMEDIATE');t=transfer(tid);check_version(t)
            action=request.form.get('action');rows=items(tid)
            if action in ('remove','cancel','depart'):
                allowed(t['origin_id'])
                if t['status']!='loading':raise ValueError('The manifest is locked after dispatch.')
                if action=='remove':
                    bid=int(request.form.get('bale_id','0'))
                    if not any(i['bale_id']==bid for i in rows):raise ValueError('Bale is not on this manifest.')
                    db().execute('DELETE FROM bf_bale_transfer_items WHERE transfer_id=? AND bale_id=?',(tid,bid))
                    db().execute("UPDATE bf_bales SET status='stored',version=version+1 WHERE id=?",(bid,))
                    event('Removed from loading manifest',bid,tid,t['origin_id'])
                elif action=='cancel':
                    for i in rows:
                        db().execute("UPDATE bf_bales SET status='stored',version=version+1 WHERE id=?",(i['bale_id'],))
                        event('Loading cancelled; returned to stock',i['bale_id'],tid,t['origin_id'])
                    db().execute("UPDATE bf_bale_transfers SET status='cancelled' WHERE id=?",(tid,))
                else:
                    if t['booking_id'] and not t['booking_confirmed_at']:
                        raise ValueError('Dispatch is on hold until SB Empire confirms the booking dates.')
                    if t['expected_bales'] and len(rows)!=t['expected_bales']:
                        raise ValueError(f"Scan all {t['expected_bales']} booked bales before dispatch.")
                    if not rows or request.form.get('confirm')!='yes':raise ValueError('Load at least one bale and confirm the truck manifest.')
                    if t['payload_g'] is not None and sum(i['net_g'] for i in rows)>t['payload_g']:raise ValueError('Truck payload limit exceeded.')
                    for i in rows:
                        b=db().execute('SELECT * FROM bf_bales WHERE id=?',(i['bale_id'],)).fetchone()
                        if b['status']!='loading' or b['warehouse_id']!=t['origin_id']:raise ValueError('Bale custody changed. Review this manifest.')
                        db().execute("UPDATE bf_bales SET status='transit',warehouse_id=NULL,version=version+1 WHERE id=?",(i['bale_id'],))
                        event('Dispatched interstate',i['bale_id'],tid,t['origin_id'])
                    db().execute("UPDATE bf_bale_transfers SET status='transit',departed_at=?,departed_by=? WHERE id=?",(now(),actor(),tid))
                readiness(db(),t['origin_id'],now())
            elif action=='handover':
                allowed(t['destination_id'])
                if not t['requires_handover']: raise ValueError('This booking delivers into warehouse stock.')
                if t['status']!='received' or not rows or any(not i['received_at'] for i in rows):raise ValueError('Scan every manifested bale into Brisbane before signing the handover.')
                recipient=request.form.get('recipient','').strip()
                if not recipient or len(recipient)>150 or request.form.get('confirm')!='yes':raise ValueError('Enter the BlockTexx recipient and confirm the storage handover.')
                signature=signature_png(request.form.get('signature','[]'))
                stamp=now();snapshot=dict(code=t['code'],origin=t['origin_name'],destination=t['destination_name'],carrier=t['carrier'],vehicle_type=t['vehicle_type'],vehicle=t['vehicle'],
                  departed_at=t['departed_at'],received_at=t['received_at'],signed_at=stamp,recipient=recipient,signed_by=actor(),items=[dict(i) for i in rows],total_g=sum(i['net_g'] for i in rows))
                for i in rows:
                    b=db().execute('SELECT * FROM bf_bales WHERE id=?',(i['bale_id'],)).fetchone()
                    if b['status']!='received' or b['warehouse_id']!=t['destination_id']:raise ValueError('Bale custody changed. Review before sign-off.')
                    db().execute("UPDATE bf_bales SET status='handed_over',warehouse_id=NULL,version=version+1 WHERE id=?",(i['bale_id'],))
                    db().execute('INSERT INTO bf_bale_storage VALUES(?,?,?,?,?,?,?,?)',(i['bale_id'],tid,i['code'],i['material_name'],i['net_g'],stamp,recipient,actor()))
                    event('Handed to BlockTexx storage',i['bale_id'],tid,t['destination_id'],recipient)
                db().execute("UPDATE bf_bale_transfers SET status='handed_over',signed_at=?,signed_by=?,recipient=?,signature=?,snapshot=? WHERE id=?",(stamp,actor(),recipient,signature,json.dumps(snapshot),tid))
                readiness(db(),t['destination_id'],now())
            else:raise ValueError('Choose a valid transfer action.')
            db().execute('UPDATE bf_bale_transfers SET version=version+1 WHERE id=?',(tid,))
            event('Transfer '+action,tid=tid)
            return success('Transfer updated.','bf_bale_transfer',tid=tid)
        except ValueError as error:return failure(error,'bf_bale_transfer',tid=tid)

    @app.get('/binflow/bales/transfers/<int:tid>/note')
    @warehouse_staff
    def bf_bale_note(tid):
        t=transfer(tid)
        if not t['signed_at']:abort(409,'The delivery note becomes final after the signed BlockTexx storage handover.')
        return view('bale_note',transfer=t,note=json.loads(t['snapshot']))

    @app.get('/binflow/bales/transfers/<int:tid>/signature.png')
    @warehouse_staff
    def bf_bale_signature(tid):
        t=transfer(tid)
        if not t['signature']:abort(404)
        return send_file(io.BytesIO(t['signature']),mimetype='image/png')

    @app.get('/binflow/bales/storage.csv')
    @warehouse_staff
    def bf_bale_storage_export():
        own={w['id'] for w in warehouse_locations(db())};out=io.StringIO();writer=csv.writer(out)
        writer.writerow(['Delivery note','Bale','Material','Net kg','Origin','Brisbane depot','Storage handover','Recipient','Recorded by'])
        def safe(v):
            v=str(v);return "'"+v if v.startswith(('=','+','-','@','\t','\r')) else v
        for r in db().execute('SELECT s.*,t.code AS note,t.origin_id,t.destination_id,t.origin_name,t.destination_name FROM bf_bale_storage s JOIN bf_bale_transfers t ON t.id=s.transfer_id ORDER BY s.signed_at,s.bale_id'):
            if r['origin_id'] in own or r['destination_id'] in own:
                writer.writerow([safe(v) for v in (r['note'],r['code'],r['material_name'],str(Decimal(r['net_g'])/1000),r['origin_name'],r['destination_name'],r['signed_at'],r['recipient'],r['recorded_by'])])
        return send_file(io.BytesIO(out.getvalue().encode('utf-8-sig')),mimetype='text/csv',as_attachment=True,download_name='BlockTexx-storage-handovers.csv')
