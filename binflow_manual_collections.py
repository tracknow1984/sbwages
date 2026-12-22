"""Manual collection records: reported material movements, never synthetic QR bins or signatures."""
import csv
import io
import json
import re
import secrets
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import abort, flash, g, redirect, request, send_file, url_for
from binflow_permissions import is_office

SCHEMA = """
CREATE TABLE IF NOT EXISTS bf_manual_collections (
 id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
 site_id INTEGER NOT NULL REFERENCES bf_locations(id),
 collection_date TEXT NOT NULL, state TEXT NOT NULL, client_name TEXT NOT NULL, site_name TEXT NOT NULL,
 reference TEXT NOT NULL, material TEXT NOT NULL, packaging TEXT NOT NULL,
 weight_basis TEXT NOT NULL CHECK(weight_basis IN ('estimated','documented')),
 source_note TEXT NOT NULL, net_g INTEGER NOT NULL CHECK(net_g>0),
 created_by INTEGER NOT NULL REFERENCES users(id), created_name TEXT NOT NULL, created_at TEXT NOT NULL,
 void_at TEXT, void_by INTEGER REFERENCES users(id), void_reason TEXT
);
CREATE TABLE IF NOT EXISTS bf_manual_collection_weights (
 collection_id INTEGER NOT NULL REFERENCES bf_manual_collections(id), line_no INTEGER NOT NULL,
 net_g INTEGER NOT NULL CHECK(net_g>0), PRIMARY KEY(collection_id,line_no)
);
CREATE INDEX IF NOT EXISTS bf_manual_collection_date ON bf_manual_collections(collection_date,state);
CREATE UNIQUE INDEX IF NOT EXISTS bf_manual_active_reference ON bf_manual_collections(site_id,collection_date,reference COLLATE NOCASE) WHERE void_at IS NULL;
"""

def migrate(conn):
    conn.executescript(SCHEMA)
    columns={r[1] for r in conn.execute('PRAGMA table_info(bf_manual_collections)')}
    for name,definition in [('signed_at','TEXT'),('signed_by','INTEGER REFERENCES users(id)'),('signed_name','TEXT'),('version','INTEGER NOT NULL DEFAULT 0'),('rate_units','INTEGER NOT NULL DEFAULT 16100')]:
        if name not in columns: conn.execute(f'ALTER TABLE bf_manual_collections ADD COLUMN {name} {definition}')
    if 'material_name' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_manual_collection_weights)')}:
        conn.execute("ALTER TABLE bf_manual_collection_weights ADD COLUMN material_name TEXT NOT NULL DEFAULT ''")
    conn.execute('''CREATE TABLE IF NOT EXISTS bf_manual_collection_audit (
        id INTEGER PRIMARY KEY, collection_id INTEGER NOT NULL REFERENCES bf_manual_collections(id),
        action TEXT NOT NULL, actor_id INTEGER NOT NULL REFERENCES users(id), actor_name TEXT NOT NULL,
        created_at TEXT NOT NULL, detail TEXT NOT NULL)''')

def visible():
    return bool(g.get('user') and is_office(g.user) and not g.get('bf_demo_token') and not g.get('live_cycle'))

def admin():
    return visible() and g.user['role']=='admin'

def code(row):
    return f"MC-{row['id']:06d}"

def rows(conn, first, last, state='', query='', void=False, sign_status='all'):
    result = conn.execute("""SELECT m.*, (SELECT COUNT(*) FROM bf_manual_collection_weights w
        WHERE w.collection_id=m.id) AS item_count,
        (SELECT COUNT(*) FROM bf_manual_collection_weights w WHERE w.collection_id=m.id AND w.material_name!='') AS classified_count,
        (SELECT GROUP_CONCAT(DISTINCT w.material_name) FROM bf_manual_collection_weights w WHERE w.collection_id=m.id AND w.material_name!='') AS classifications
        FROM bf_manual_collections m
        WHERE collection_date BETWEEN ? AND ? AND (?='' OR state=?) AND
        (void_at IS NOT NULL)=? AND (?='all' OR (?='signed' AND signed_at IS NOT NULL) OR (?='unfinished' AND signed_at IS NULL)) ORDER BY collection_date DESC,id DESC""",
        (first,last,state,state,int(void),sign_status,sign_status,sign_status)).fetchall()
    terms=query.casefold().split()
    return [dict(r,code=code(r)) for r in result if all(t in
        ' '.join(str(r[k] or '') for k in ('client_name','site_name','state','reference','material','classifications')).casefold()+' '+code(r).casefold() for t in terms)]

def summary(records):
    return dict(count=len(records), signed_count=sum(bool(r['signed_at']) for r in records), estimated=sum(r['net_g'] for r in records if r['weight_basis']=='estimated'),
                documented=sum(r['net_g'] for r in records if r['weight_basis']=='documented'), value=sum((r['net_g']*r['rate_units']+50000)//100000 for r in records if not r['void_at']))

def weights(raw):
    if len(raw)>40000: raise ValueError('Weight list is too long.')
    groups=[]
    for line in raw.splitlines():
        if not line.strip(): continue
        parts=line.split(',')
        if len(parts)>500: raise ValueError('Use at most 500 weights per load.')
        values=[]
        for part in parts:
            try:
                value=Decimal(part.strip())
                scaled=value*1000
                if not value.is_finite() or value<=0 or value>100000 or scaled!=scaled.to_integral_value(): raise ValueError()
                values.append(int(scaled))
            except (InvalidOperation,ValueError):
                raise ValueError('Enter positive weights in kg, up to three decimal places; separate items with commas.') from None
        if sum(values)>100000000: raise ValueError('A load cannot exceed 100,000 kg in this form.')
        groups.append(values)
    if not 1<=len(groups)<=20: raise ValueError('Enter between one and 20 loads, one load per line.')
    return groups

def save(conn, form, uid, actor, stamp):
    def field(name,maximum):
        value=form.get(name,'').strip()
        if not value or len(value)>maximum: raise ValueError(f'Enter {name.replace("_"," ")} (up to {maximum} characters).')
        return value
    key=field('request_key',80)
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,80}',key): raise ValueError('Refresh the form and try again.')
    day=field('collection_date',10)
    try:
        if date.fromisoformat(day).isoformat()!=day or not '2000-01-01'<=day<=stamp[:10]: raise ValueError()
    except ValueError: raise ValueError('Choose a collection date no later than today.') from None
    try: site_id=int(form.get('site_id',''))
    except ValueError: raise ValueError('Select a valid client site.') from None
    site=conn.execute("""SELECT l.*,c.name AS client_name FROM bf_locations l JOIN bf_clients c ON c.id=l.client_id
        WHERE l.id=? AND l.kind='client' AND NOT EXISTS (SELECT 1 FROM bf_live_cycle x WHERE x.client_id=l.client_id)""",(site_id,)).fetchone()
    if not site: raise ValueError('Select a valid live client site.')
    ref=field('reference',100); material=field('material',100); packaging=field('packaging',80)
    note=field('source_note',1000); basis=form.get('weight_basis','')
    if basis not in ('estimated','documented'): raise ValueError('Choose a weight basis.')
    loads=weights(form.get('weights',''))
    if packaging.casefold()=='loose / bulk' and any(len(v)!=1 for v in loads):
        raise ValueError('For loose / bulk material, enter one total net weight per load.')
    existing=conn.execute("SELECT id FROM bf_manual_collections WHERE request_key=?",(key+'-1',)).fetchone()
    if existing: raise ValueError('This submission has already been recorded. Return to Daily PODs to review it.')
    ids=[]
    for n,values in enumerate(loads,1):
        reference=f'{ref} / {n}' if len(loads)>1 else ref
        if conn.execute("""SELECT 1 FROM bf_manual_collections WHERE site_id=? AND collection_date=?
            AND reference=? COLLATE NOCASE AND void_at IS NULL""",(site_id,day,reference)).fetchone():
            raise ValueError('A load with this date, site and reference already exists. Review it before adding another.')
        cur=conn.execute("""INSERT INTO bf_manual_collections(request_key,site_id,collection_date,state,client_name,site_name,
            reference,material,packaging,weight_basis,source_note,net_g,created_by,created_name,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(f'{key}-{n}',site_id,day,site['state'],site['client_name'],site['name'],
            reference,material,packaging,basis,note,sum(values),uid,actor,stamp))
        lid=cur.lastrowid
        rate=conn.execute('SELECT units FROM bf_pickup_rates ORDER BY id DESC LIMIT 1').fetchone()
        if rate: conn.execute('UPDATE bf_manual_collections SET rate_units=? WHERE id=?',(rate['units'],lid))
        conn.executemany('INSERT INTO bf_manual_collection_weights(collection_id,line_no,net_g) VALUES(?,?,?)',((lid,i,v) for i,v in enumerate(values,1)))
        ids.append(lid)
    return ids

def classify_and_sign(conn, mid, form, uid, actor, stamp):
    entry=conn.execute('SELECT * FROM bf_manual_collections WHERE id=?',(mid,)).fetchone()
    if not entry or entry['void_at'] or entry['signed_at']:
        raise ValueError('This manual POD is signed, voided, or unavailable. Its classifications are locked.')
    try: version=int(form.get('version',''))
    except ValueError: raise ValueError('Refresh the docket before saving.') from None
    if version!=entry['version']: raise ValueError('The docket changed. Refresh before saving.')
    action=form.get('action','')
    if action not in ('classify','sign'): raise ValueError('Choose Save classifications or Sign off POD.')
    lines=conn.execute('SELECT * FROM bf_manual_collection_weights WHERE collection_id=? ORDER BY line_no',(mid,)).fetchall()
    if not lines: raise ValueError('This docket has no recorded items.')
    changes=[]
    for line in lines:
        name=form.get('material_'+str(line['line_no']),'').strip()
        if len(name)>100: raise ValueError('Material classification must be 100 characters or fewer.')
        if action=='sign' and not name: raise ValueError('Classify every item before signing off.')
        if name!=line['material_name']: changes.append(dict(line=line['line_no'],old=line['material_name'],new=name))
    if entry['request_key'].startswith('warehouse:'):
        if changes:
            raise ValueError('The warehouse material must match the weighed receipt.')
        receipt=conn.execute("SELECT * FROM bf_warehouse_receipts WHERE 'warehouse:'||id=?",(entry['request_key'],)).fetchone()
        if (not receipt or receipt['net_g']!=entry['net_g'] or receipt['site_id']!=entry['site_id']
                or receipt['material_name']!=entry['material'] or entry['rate_units']!=16100
                or not conn.execute('SELECT 1 FROM bf_locations WHERE id=? AND client_id=?',
                                    (entry['site_id'],receipt['client_id'])).fetchone()):
            raise ValueError('The receipt or client has changed. Check the warehouse docket before billing.')
    if action=='sign' and form.get('attest')!='yes':
        raise ValueError('Confirm the sign-off declaration before signing.')
    for change in changes:
        conn.execute('UPDATE bf_manual_collection_weights SET material_name=? WHERE collection_id=? AND line_no=?',
                     (change['new'],mid,change['line']))
    conn.execute('UPDATE bf_manual_collections SET version=version+1 WHERE id=?',(mid,))
    if changes:
        conn.execute('INSERT INTO bf_manual_collection_audit(collection_id,action,actor_id,actor_name,created_at,detail) VALUES(?,?,?,?,?,?)',
                     (mid,'Classifications updated',uid,actor,stamp,json.dumps(changes)))
    if action=='sign':
        conn.execute('UPDATE bf_manual_collections SET signed_at=?,signed_by=?,signed_name=? WHERE id=?',(stamp,uid,actor,mid))
        finalized=[dict(r) for r in conn.execute('SELECT line_no,net_g,material_name FROM bf_manual_collection_weights WHERE collection_id=? ORDER BY line_no',(mid,))]
        conn.execute('INSERT INTO bf_manual_collection_audit(collection_id,action,actor_id,actor_name,created_at,detail) VALUES(?,?,?,?,?,?)',
                     (mid,'Office POD signed off',uid,actor,stamp,json.dumps(dict(weight_basis=entry['weight_basis'],net_g=entry['net_g'],lines=finalized))))
    return action

def pdf_bytes(conn, mid):
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from xml.sax.saxutils import escape
    entry=conn.execute('SELECT * FROM bf_manual_collections WHERE id=? AND signed_at IS NOT NULL AND void_at IS NULL',(mid,)).fetchone()
    if not entry: raise ValueError('Manual POD is not signed or was voided.')
    styles=getSampleStyleSheet(); output=io.BytesIO()
    p=lambda v: Paragraph(escape(str(v)),styles['BodyText'])
    dropoff=entry['request_key'].startswith('warehouse:')
    story=[Paragraph(code(entry)+(' · Warehouse drop-off POD' if dropoff else ' · Manual collection POD'),styles['Title']),
        p(entry['client_name']+' · '+entry['site_name']+' · '+entry['state']),p('Service date: '+entry['collection_date']),
        p(('Weighed net: ' if dropoff else 'Reported net: ')+str(Decimal(entry['net_g'])/1000)+' kg · '+entry['weight_basis']),
        p('Reference: '+entry['reference']+' · '+entry['packaging']),p(entry['source_note']),Spacer(1,12)]
    for line in conn.execute('SELECT * FROM bf_manual_collection_weights WHERE collection_id=? ORDER BY line_no',(mid,)):
        story.append(p(f"Item {line['line_no']}: {line['material_name']} · {Decimal(line['net_g'])/1000} kg"))
    story.extend([Spacer(1,12),p('Office signed by '+entry['signed_name']+' at '+entry['signed_at']),
        p('Warehouse weigh-in confirmed by the office. No client signature recorded.' if dropoff else 'Reported weight basis retained. Office sign-off is not a client signature or independent scale verification.')])
    SimpleDocTemplate(output).build(story)
    return output.getvalue()


def register(app,db,access,render,now,actor):
    @app.route('/binflow/manual-collections/new',methods=['GET','POST'])
    @access
    def bf_manual_collection_new():
        if not admin(): abort(403)
        form=request.form if request.method=='POST' else dict(collection_date=request.args.get('date',now()[:10]),request_key=secrets.token_urlsafe(24))
        if request.method=='POST':
            try:
                db().execute('BEGIN IMMEDIATE')
                ids=save(db(),form,g.user['id'],actor(),now())
                db().commit()
                flash(f'{len(ids)} manual collection load(s) recorded. No bin inventory or billing changed.','success')
                return redirect(url_for('bf_daily_pods',date=form['collection_date'],period='day',pod_type='collection',view='active'))
            except ValueError as exc:
                db().rollback(); flash(str(exc),'error')
        sites=db().execute("""SELECT l.id,l.name,l.state,c.name AS client_name FROM bf_locations l JOIN bf_clients c ON c.id=l.client_id
            WHERE kind='client' AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=l.client_id)
            ORDER BY l.state,c.name,l.name""").fetchall()
        return render('manual_collection_new',sites=sites,form=form,today=now()[:10],section='pods')

    @app.get('/binflow/manual-collections/<int:mid>/pod.pdf')
    @access
    def bf_manual_collection_pdf(mid):
        if not visible(): abort(403)
        try: data=pdf_bytes(db(),mid)
        except ValueError as exc: abort(409,str(exc))
        return send_file(io.BytesIO(data),mimetype='application/pdf',download_name=f'MC-{mid:06d}.pdf')

    @app.get('/binflow/manual-collections/<int:mid>')
    @access
    def bf_manual_collection(mid):
        if not visible(): abort(403)
        row=db().execute('SELECT * FROM bf_manual_collections WHERE id=?',(mid,)).fetchone()
        if not row: abort(404)
        lines=db().execute('SELECT * FROM bf_manual_collection_weights WHERE collection_id=? ORDER BY line_no',(mid,)).fetchall()
        materials=[r['name'] for r in db().execute('SELECT name FROM bf_material_classes WHERE active=1 ORDER BY name')]
        if not any(n.casefold()=='linen' for n in materials): materials.append('Linen')
        history=db().execute('SELECT action,actor_name,created_at FROM bf_manual_collection_audit WHERE collection_id=? ORDER BY id DESC',(mid,)).fetchall()
        return render('manual_collection',entry=dict(row,code=code(row)),lines=lines,materials=materials,history=history,manual_admin=admin(),section='pods')

    @app.post('/binflow/manual-collections/<int:mid>/classify')
    @access
    def bf_manual_collection_classify(mid):
        if not admin(): abort(403)
        try:
            db().execute('BEGIN IMMEDIATE')
            action=classify_and_sign(db(),mid,request.form,g.user['id'],actor(),now())
            if action=='sign':
                from binflow_auto_invoices import reconcile
                reconcile(db(),now(),pods_only=True)
            db().commit()
            flash('POD signed off. Invoice draft refreshed for review.' if action=='sign' else 'Material classifications saved.','success')
        except ValueError as exc:
            db().rollback()
            flash(str(exc),'error')
        return redirect(url_for('bf_manual_collection',mid=mid))

    @app.post('/binflow/manual-collections/<int:mid>/void')
    @access
    def bf_manual_collection_void(mid):
        if not admin(): abort(403)
        reason=request.form.get('reason','').strip()
        if not reason or len(reason)>500: abort(400,'Provide a correction reason (max 500 characters).')
        db().execute('BEGIN IMMEDIATE')
        if db().execute('SELECT 1 FROM bf_auto_claims WHERE source=?',('manual:'+str(mid),)).fetchone():
            db().rollback();abort(409,'This manual collection is linked to an invoice. Review the invoice before voiding.')
        result=db().execute('UPDATE bf_manual_collections SET void_at=?,void_by=?,void_reason=? WHERE id=? AND void_at IS NULL',
                            (now(),g.user['id'],reason,mid))
        from binflow_auto_invoices import reconcile
        reconcile(db(),now(),pods_only=True)
        db().commit()
        if not result.rowcount: abort(409,'Record already voided or not found.')
        flash('Manual collection voided; audit history retained.','success')
        return redirect(url_for('bf_manual_collection',mid=mid))

    @app.get('/binflow/manual-collections/export.csv')
    @access
    def bf_manual_collection_export():
        if not visible(): abort(403)
        from binflow_period_reports import period_view
        period=period_view(request.args.get('date') or now()[:10],request.args.get('period','day'))
        records=rows(db(),period['first'],period['last'],request.args.get('state',''),request.args.get('q','')[:150],request.args.get('void')=='1',request.args.get('sign_status','all'))
        buf=io.StringIO(); out=csv.writer(buf)
        out.writerow(['Docket','Collection date','State','Client','Site','Reference','Material','Packaging','Weight basis','Item count','Reported net kg','Source / notes','Entered by','Entered at','Classifications','POD sign-off','Signed by','Signed at','Voided at','Void reason'])
        def safe(v):
            s=str(v or '')
            return "'"+s if s.startswith(('=','+','-','@','\t','\r')) else s
        for r in records:
            out.writerow([safe(v) for v in (r['code'],r['collection_date'],r['state'],r['client_name'],r['site_name'],r['reference'],r['material'],r['packaging'],r['weight_basis'],r['item_count'],Decimal(r['net_g'])/1000,r['source_note'],r['created_name'],r['created_at'],r['classifications'],'Office signed' if r['signed_at'] else 'Awaiting sign-off',r['signed_name'],r['signed_at'],r['void_at'],r['void_reason'])])
        return send_file(io.BytesIO(buf.getvalue().encode('utf-8-sig')),mimetype='text/csv',as_attachment=True,download_name='manual-collections.csv')
