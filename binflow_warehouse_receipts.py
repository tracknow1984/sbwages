"""Receive and identify each customer-delivered package before weighing it for baling."""
import io
import re
import secrets
from urllib.parse import urlsplit

import qrcode
from flask import abort, g, jsonify, redirect, request, send_file, url_for

from binflow_bales import RECEIPT_BALANCE, receipt_remaining_g, warehouse_locations
from binflow_permissions import is_office, workspaces


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_warehouse_receipts (
            id INTEGER PRIMARY KEY,
            code TEXT UNIQUE,
            token TEXT NOT NULL UNIQUE,
            request_key TEXT NOT NULL UNIQUE,
            warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id),
            client_id INTEGER NOT NULL REFERENCES bf_clients(id),
            site_id INTEGER NOT NULL REFERENCES bf_locations(id),
            client_name TEXT NOT NULL, site_name TEXT NOT NULL,
            package_type TEXT NOT NULL CHECK(package_type IN ('box','bale')),
            booking_id INTEGER REFERENCES bf_dropoffs(id),
            reference TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, received_by INTEGER NOT NULL REFERENCES users(id),
            material_id INTEGER REFERENCES bf_material_classes(id), material_name TEXT,
            gross_g INTEGER, tare_g INTEGER, net_g INTEGER,
            weighed_at TEXT, weighed_by INTEGER REFERENCES users(id),
            CHECK ((net_g IS NULL AND gross_g IS NULL AND tare_g IS NULL AND material_id IS NULL
                        AND material_name IS NULL AND weighed_at IS NULL AND weighed_by IS NULL)
                OR (net_g IS NOT NULL AND gross_g IS NOT NULL AND tare_g IS NOT NULL AND material_id IS NOT NULL
                        AND material_name IS NOT NULL AND weighed_at IS NOT NULL AND weighed_by IS NOT NULL
                        AND tare_g >= 0 AND gross_g > tare_g AND net_g = gross_g - tare_g))
        );
        CREATE INDEX IF NOT EXISTS bf_receipts_by_depot ON bf_warehouse_receipts(warehouse_id,id);
        CREATE INDEX IF NOT EXISTS bf_receipts_by_booking ON bf_warehouse_receipts(booking_id)
            WHERE booking_id IS NOT NULL;
    """)


def printable_label(receipt, qr_url, depot, weight_text):
    """Print the same receipt identifier before or after weighing on a standard 100 × 150 roll."""
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader, simpleSplit
    from reportlab.pdfgen.canvas import Canvas

    stream = io.BytesIO()
    page = Canvas(stream, pagesize=(100*mm, 150*mm))
    page.setTitle(f"BinFlow warehouse receipt {receipt['code']}")
    def line(y, text, size, bold=False):
        page.setFont('Helvetica-Bold' if bold else 'Helvetica', size)
        page.drawCentredString(50*mm, y*mm, text)
    line(142, 'BINFLOW  /  WAREHOUSE RECEIPT', 11, True)
    line(133, receipt['code'], 20, True)
    image = qrcode.make(qr_url).convert('RGB')
    page.drawImage(ImageReader(image), 23*mm, 76*mm, 54*mm, 54*mm)
    line(72, receipt['package_type'].upper(), 14, True)
    def wrapped(y, value, size, bold=False):
        font = 'Helvetica-Bold' if bold else 'Helvetica'
        for part in simpleSplit(value, font, size, 91*mm)[:2]:
            line(y, part, size, bold)
            y -= 4.7
        return y
    y = wrapped(63, receipt['client_name'], 10, True)
    if receipt['site_name'] != receipt['client_name']:
        y = wrapped(y-1, receipt['site_name'], 10)
    y = wrapped(y-2, depot['name']+' · '+depot['state'], 9)
    line(y-4, receipt['created_at'][:10], 9)
    if receipt['net_g'] is None:
        line(14, 'Scan to weigh', 12, True)
    else:
        wrapped(25, receipt['material_name'], 10)
        line(12, weight_text+' kg net', 14, True)
    page.showPage()
    page.save()
    stream.seek(0)
    return stream


def register(app, db, access, render, success, now, grams, kg):
    def staff(fn):
        fn.warehouse_work = True
        return access(fn)

    def depots():
        if g.get('bf_demo_token') or g.get('live_cycle'):
            abort(403)
        if not is_office(g.user) and 'warehouse' not in workspaces(g.user):
            abort(403)
        return warehouse_locations(db())

    def depot(wid):
        for item in depots():
            if item['id'] == wid:
                return item
        abort(403)

    def receipt(rid):
        row = db().execute('SELECT * FROM bf_warehouse_receipts WHERE id=?', (rid,)).fetchone()
        if not row:
            abort(404)
        return row, depot(row['warehouse_id'])

    def page(name, **values):
        return render(name, section='warehouse', phone_flow=True, **values)

    @app.route('/binflow/warehouse/receipts', methods=['GET','POST'])
    @staff
    def bf_receipts():
        warehouses = depots()
        selected = request.args.get('warehouse', type=int)
        ids = [depot(selected)['id']] if selected is not None else [w['id'] for w in warehouses]
        if request.method=='POST':
            # Scanner URLs identify a receipt. Only redirect to our own scoped detail route.
            raw = request.form.get('code','').strip()[:1000]
            code = raw
            if '/' in raw:
                try:
                    path = urlsplit(raw).path
                except ValueError:
                    path = ''
                match = re.fullmatch(r'/binflow/warehouse/receipts/qr/([a-f0-9]{48})/?',path)
                code = match[1] if match else ''
            scanned = db().execute('SELECT id,warehouse_id FROM bf_warehouse_receipts WHERE code=? OR token=?',
                                   (code.upper(),code)).fetchone()
            if scanned and scanned['warehouse_id'] in ids:
                location = url_for('bf_receipt_detail',rid=scanned['id'])
                return jsonify(ok=True,redirect=location) if request.accept_mimetypes.best=='application/json' else redirect(location,303)
            message = 'Receipt not found at this warehouse. Scan the package QR label or check the WR code.'
            if request.accept_mimetypes.best=='application/json':
                return jsonify(ok=False,message=message),404
            return page('warehouse_receipts',rows=[],more=False,number=1,warehouses=warehouses,selected=selected,
                        search='',bucket='all',scan_error=message),404
        search = request.args.get('q', '').strip()[:160]
        bucket = request.args.get('status', 'all')
        number = max(1, request.args.get('page', default=1, type=int))
        pattern = '%'+search+'%'
        query = f"""SELECT r.*, l.name AS depot_name, l.state, {RECEIPT_BALANCE} AS available_g
                   FROM bf_warehouse_receipts r JOIN bf_locations l ON l.id=r.warehouse_id
                   WHERE r.warehouse_id IN ("""+','.join('?' for _ in ids)+""")"""
        params = list(ids)
        if search:
            query += ' AND (r.code LIKE ? OR r.client_name LIKE ? OR r.site_name LIKE ? OR r.reference LIKE ?)'
            params += [pattern]*4
        if bucket == 'weigh':
            query += ' AND r.net_g IS NULL'
        elif bucket == 'ready':
            query = 'SELECT * FROM ('+query+') WHERE available_g>0'
        rows = db().execute(query+' ORDER BY id DESC LIMIT 51 OFFSET ?', (*params,(number-1)*50)).fetchall() if ids else []
        return page('warehouse_receipts', rows=rows[:50], more=len(rows)>50, number=number,
                    warehouses=warehouses, selected=selected, search=search, bucket=bucket)

    @app.route('/binflow/warehouse/receipts/new', methods=['GET','POST'])
    @staff
    def bf_receipt_new():
        warehouses = depots()
        if not warehouses:
            abort(403,'No warehouse is available for this staff profile.')
        values = request.form if request.method=='POST' else request.args
        wid = values.get('warehouse_id', type=int) if request.method=='POST' else values.get('warehouse',default=warehouses[0]['id'],type=int)
        current = depot(wid)
        site_sql = """SELECT l.id,l.client_id,l.name AS site_name,c.name AS client_name
                      FROM bf_locations l JOIN bf_clients c ON c.id=l.client_id
                      WHERE l.kind='client' AND l.state=? AND NOT EXISTS
                        (SELECT 1 FROM bf_client_site_profiles p WHERE p.location_id=l.id AND p.booking_active=0)"""
        key = values.get('request_key','') if request.method=='POST' else secrets.token_hex(16)
        error = None
        if request.method=='POST':
            try:
                if not re.fullmatch(r'[0-9a-f]{32}',key):
                    raise ValueError('Reopen Receive warehouse stock to start a new package.')
                site_id = values.get('site_id',type=int)
                kind = values.get('package_type','')
                ref = values.get('reference','').strip()
                booking = values.get('booking_id',type=int)
                if values.get('booking_id') and booking is None:
                    raise ValueError('Select a valid approved booking.')
                if kind not in ('box','bale') or len(ref)>160:
                    raise ValueError('Choose Box or Bale and use at most 160 characters for the reference.')
                conn = db()
                conn.execute('BEGIN IMMEDIATE')
                saved = conn.execute('SELECT * FROM bf_warehouse_receipts WHERE request_key=?',(key,)).fetchone()
                if saved:
                    if tuple(saved[k] for k in ('received_by','warehouse_id','site_id','package_type','booking_id','reference')) != (
                            g.user['id'],wid,site_id,kind,booking,ref):
                        raise ValueError('This form has already received a different package. Open a new receipt.')
                    conn.commit()
                    return redirect(url_for('bf_receipt_detail',rid=saved['id']),303)
                site = conn.execute(site_sql+' AND l.id=?',(current['state'],site_id)).fetchone()
                if not site:
                    raise ValueError('Choose an active client site for this warehouse state.')
                if booking is not None and not conn.execute(
                        "SELECT 1 FROM bf_dropoffs WHERE id=? AND state=? AND status='Approved'",
                        (booking,current['state'])).fetchone():
                    raise ValueError('Choose an approved drop-off booking for this warehouse state.')
                rid = conn.execute("""INSERT INTO bf_warehouse_receipts
                          (request_key,token,warehouse_id,client_id,site_id,client_name,site_name,package_type,
                           booking_id,reference,created_at,received_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (key,secrets.token_hex(24),wid,site['client_id'],site_id,site['client_name'],
                           site['site_name'],kind,booking,ref,now(),g.user['id'])).lastrowid
                conn.execute('UPDATE bf_warehouse_receipts SET code=? WHERE id=?',(f'WR{rid:07d}',rid))
                return success('Package received. Attach its QR label before weighing.','bf_receipt_detail',rid=rid)
            except ValueError as exc:
                db().rollback()
                error = str(exc)
        sites = db().execute(site_sql+' ORDER BY c.name COLLATE NOCASE,l.name COLLATE NOCASE',(current['state'],)).fetchall()
        bookings = db().execute("""SELECT id,day,arrival,stock,contact FROM bf_dropoffs
                                   WHERE state=? AND status='Approved' ORDER BY day DESC,arrival DESC""",
                                (current['state'],)).fetchall()
        return page('warehouse_receipt_new', warehouses=warehouses, current=current, sites=sites, bookings=bookings,
                    key=key, values=values, error=error), 400 if error else 200

    def details(row, warehouse, error=None):
        allocations = db().execute("""SELECT s.net_g,s.draft_key,b.id AS bale_id,b.code AS bale_code,b.status
                      FROM bf_receipt_bale_sources s LEFT JOIN bf_bales b ON b.id=s.bale_id
                      WHERE s.receipt_id=? ORDER BY s.id""",(row['id'],)).fetchall()
        return page('warehouse_receipt', r=row, warehouse=warehouse, remaining=receipt_remaining_g(db(),row['id']),
                    materials=db().execute('SELECT id,name FROM bf_material_classes WHERE active=1 ORDER BY name').fetchall(),
                    allocations=allocations, error=error, values=request.form)

    @app.get('/binflow/warehouse/receipts/<int:rid>')
    @staff
    def bf_receipt_detail(rid):
        return details(*receipt(rid))

    @app.post('/binflow/warehouse/receipts/<int:rid>/weigh')
    @staff
    def bf_receipt_weigh(rid):
        conn = db()
        conn.execute('BEGIN IMMEDIATE')
        row,warehouse = receipt(rid)
        try:
            gross = grams(request.form.get('gross_kg',''),'Gross weight')
            tare = grams(request.form.get('tare_kg',''),'Packaging tare')
            if gross <= tare:
                raise ValueError('Gross weight must exceed the packaging tare.')
            mid = request.form.get('material_id',type=int)
            if row['net_g'] is not None:
                if (gross,tare,mid)!=(row['gross_g'],row['tare_g'],row['material_id']):
                    raise ValueError('This package has already been weighed. Its saved weights are shown below.')
            else:
                material = conn.execute('SELECT name FROM bf_material_classes WHERE id=? AND active=1',(mid,)).fetchone()
                if not material:
                    raise ValueError('Select an active material classification.')
                conn.execute("""UPDATE bf_warehouse_receipts SET gross_g=?,tare_g=?,net_g=?,material_id=?,
                                 material_name=?,weighed_at=?,weighed_by=? WHERE id=?""",
                             (gross,tare,gross-tare,mid,material['name'],now(),g.user['id'],rid))
            return success('Weight recorded. This stock is ready for baling.','bf_receipt_detail',rid=rid)
        except ValueError as exc:
            conn.rollback()
            return details(row,warehouse,str(exc)),409 if row['net_g'] is not None else 400

    @app.get('/binflow/warehouse/receipts/qr/<token>')
    @staff
    def bf_receipt_qr(token):
        row = db().execute('SELECT id FROM bf_warehouse_receipts WHERE token=?',(token,)).fetchone()
        if not row:
            abort(404)
        receipt(row['id'])
        return redirect(url_for('bf_receipt_detail',rid=row['id']))

    @app.get('/binflow/warehouse/receipts/<int:rid>/qr.png')
    @staff
    def bf_receipt_qr_image(rid):
        row,_ = receipt(rid)
        out = io.BytesIO()
        qrcode.make(url_for('bf_receipt_qr',token=row['token'],_external=True)).save(out,format='PNG')
        out.seek(0)
        return send_file(out,mimetype='image/png',max_age=0)

    @app.get('/binflow/warehouse/receipts/<int:rid>/label')
    @staff
    def bf_receipt_label(rid):
        row,warehouse = receipt(rid)
        if request.args.get('output')=='thermal':
            data = printable_label(row,url_for('bf_receipt_qr',token=row['token'],_external=True),
                                   warehouse,kg(row['net_g']))
            return send_file(data,mimetype='application/pdf',download_name=row['code']+'-label.pdf',max_age=0)
        return page('warehouse_receipt_label',r=row,warehouse=warehouse)
