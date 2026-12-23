"""Operational invoice drafts and fortnightly proof-of-delivery packs."""
import hashlib
import io
import json
import sqlite3
import threading
import time
from urllib.parse import urlencode
import zipfile
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from flask import abort, flash, redirect, request, send_file, url_for

import binflow_xero as xero
import binflow_invoice_profiles as profiles
from binflow_pickup_pricing import rate_text
from binflow_pods import send_smtp
from binflow_rental import report

FORTNIGHT_ANCHOR = date(1970, 1, 5)
# All invoice and calendar views use the last confirmed result from Xero.
INVOICED_SQL = """i.mode='actual' AND i.status='created' AND i.invoice_id!=''
                  AND i.xero_status IN ('DRAFT','SUBMITTED','AUTHORISED','PAID')"""


def fortnight(day):
    start = day - timedelta(days=(day - FORTNIGHT_ANCHOR).days % 14)
    return start.isoformat(), (start + timedelta(days=13)).isoformat()


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_billing_defaults (
            id INTEGER PRIMARY KEY CHECK(id=1), tenant TEXT NOT NULL, account_code TEXT NOT NULL,
            tax_code TEXT NOT NULL, rental_account INTEGER REFERENCES bf_client_accounts(id));
        CREATE TABLE IF NOT EXISTS bf_pod_bill_to (
            client_id INTEGER PRIMARY KEY REFERENCES bf_clients(id), account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id));
        CREATE TABLE IF NOT EXISTS bf_pod_billing_defaults (
            tenant TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id));
        CREATE TABLE IF NOT EXISTS bf_auto_transfer_terms (
            booking_id INTEGER PRIMARY KEY REFERENCES bf_interstate_bookings(id),
            account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id),
            rate_cents INTEGER NOT NULL CHECK(rate_cents>0),fuel_bps INTEGER NOT NULL CHECK(fuel_bps>=0),
            booking_version INTEGER NOT NULL,recorded_at TEXT NOT NULL,recorded_by TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bf_billing_emails (
            account_id INTEGER PRIMARY KEY REFERENCES bf_client_accounts(id), email TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bf_auto_drafts (
            id TEXT PRIMARY KEY, group_key TEXT NOT NULL, kind TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
            account_id INTEGER, client TEXT NOT NULL, lines TEXT NOT NULL, issue TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'open', version TEXT NOT NULL, sent_at TEXT, mail_state TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS bf_auto_open ON bf_auto_drafts(group_key) WHERE state='open';
        CREATE TABLE IF NOT EXISTS bf_auto_claims (
            source TEXT PRIMARY KEY, draft_id TEXT NOT NULL REFERENCES bf_auto_drafts(id));
        CREATE TABLE IF NOT EXISTS bf_xero_status_clock (
            tenant TEXT PRIMARY KEY, stamp TEXT NOT NULL, message TEXT NOT NULL, revision TEXT NOT NULL, until_s INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS bf_xero_draft_checks (
            local_id TEXT PRIMARY KEY, checked TEXT NOT NULL, problem INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS bf_auto_billing_clock (id INTEGER PRIMARY KEY CHECK(id=1), last_run TEXT NOT NULL);
    """)
    profiles.migrate(conn)
    conn.execute("INSERT OR IGNORE INTO bf_invoice_categories(name) VALUES('POD Collections')")


def charge(source, description, net, **fields):
    return dict(source=source,description=description,net=net,tax=(net+5)//10,**fields)


def totals(lines):
    return sum(i['net'] for i in lines), sum(i['tax'] for i in lines)


def reconcile(conn, stamp, *, pods_only=False, requested_transfer=None):
    """Refresh open drafts within the caller's write transaction. Issued lines are immutable."""
    tenant = xero.config(conn)['tenant_id']
    defaults = profiles.defaults(conn, tenant)
    payer_id = profiles.sole_payer(conn)
    groups = {}
    def add(key,kind,first,last,aid,client,lines,issue=''):
        grp = groups.setdefault(key,dict(kind=kind,start=first,end=last,account_id=aid,client=client,lines=[],issues=set()))
        grp['lines'].extend(lines)
        if issue:
            grp['issues'].add(issue)

    pods = conn.execute("""SELECT j.id,j.code,j.site_name,j.pod_client_id,j.client_name,j.pod_signed_at,
        j.scheduled_date,j.reported_net_g,j.pod_version, CASE WHEN j.reported_net_g IS NOT NULL THEN j.reported_net_g WHEN j.pod_override_reason!='' THEN json_extract(j.pod_snapshot,'$.net_g')
            ELSE SUM(i.net_g) END AS net,COUNT(*) AS bins,COUNT(i.net_g) AS weighed,COALESCE(r.units,CASE WHEN test.id IS NOT NULL THEN 16000 END) AS units,
        test.id AS live_test,
        COALESCE(?,m.account_id,pd.account_id) AS account_id,a.name AS payer FROM bf_jobs j JOIN bf_job_bins i ON i.job_id=j.id AND i.direction='collect'
        LEFT JOIN bf_job_pickup_rates p ON p.job_id=j.id LEFT JOIN bf_pickup_rates r ON r.id=p.rate_id
        LEFT JOIN bf_live_cycle test ON test.client_id=j.pod_client_id
        LEFT JOIN bf_pod_bill_to m ON m.client_id=j.pod_client_id
        LEFT JOIN bf_pod_billing_defaults pd ON pd.tenant=?
        LEFT JOIN bf_client_accounts a ON a.id=COALESCE(?,m.account_id,pd.account_id) AND a.active=1
        WHERE j.status='complete' AND j.approval_status='approved' AND j.pod_signed_at IS NOT NULL
          AND j.pod_deleted_at IS NULL AND NOT EXISTS(SELECT 1 FROM bf_auto_claims c WHERE c.source='pod:'||j.id)
        GROUP BY j.id ORDER BY j.pod_signed_at,j.id""",(payer_id,tenant,payer_id))
    for j in pods:
        try:
            signed = date.fromisoformat(j['scheduled_date'] if j['reported_net_g'] is not None else j['pod_signed_at'][:10])
        except ValueError:
            continue
        first,last = fortnight(signed)
        aid = j['account_id'] if j['payer'] else None
        payer = f'a{aid}' if aid else f"c{j['pod_client_id'] or j['client_name']}"
        problem = ('Set the collection billing account in Billing setup.' if not aid else '')
        if j['live_test']:
            aid = None
            payer = 'live-test'
            problem = 'Live test collection. Internal draft only.'
        if payer_id is not None and not j['live_test'] and j['units'] != 16100:
            problem = 'Review the recorded collection rate against the locked national $1.61/kg rate.'
        if j['units'] is None or j['net'] is None or (j['reported_net_g'] is None and j['weighed'] != j['bins']):
            problem = 'A signed POD has no recorded collection rate or final weight. Review the source before billing.'
        net = ((j['net'] or 0)*(j['units'] or 0)+50000)//100000
        desc = f"{j['code']} · {j['site_name']} · {signed.isoformat()} · {(j['net'] or 0)/1000:g} kg × ${rate_text(j['units'])}/kg" + (' · reported combined weight' if j['reported_net_g'] is not None else '')
        add(f'pods:{payer}:{first}','POD Collections',first,last,aid,j['payer'] or j['client_name'],
            [charge(f"pod:{j['id']}",desc,net,job_id=j['id'],pod_version=j['pod_version'],
                    net_g=j['net'],rate_units=j['units'])],problem)

    for m in conn.execute("""SELECT m.*,l.client_id,COALESCE(?,r.account_id,pd.account_id) AS aid,a.name AS payer
        FROM bf_manual_collections m JOIN bf_locations l ON l.id=m.site_id
        LEFT JOIN bf_pod_bill_to r ON r.client_id=l.client_id
        LEFT JOIN bf_pod_billing_defaults pd ON pd.tenant=?
        LEFT JOIN bf_client_accounts a ON a.id=COALESCE(?,r.account_id,pd.account_id) AND a.active=1
        WHERE m.void_at IS NULL AND m.signed_at IS NOT NULL AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=l.client_id)
          AND NOT EXISTS(SELECT 1 FROM bf_auto_claims c WHERE c.source='manual:'||m.id)
        ORDER BY m.collection_date,m.id""",(payer_id,tenant,payer_id)):
        first,last=fortnight(date.fromisoformat(m['collection_date']))
        aid=m['aid'] if m['payer'] else None
        key=f'a{aid}' if aid else f"c{m['client_id'] or m['client_name']}"
        desc=f"MC-{m['id']:06d} · {m['site_name']} · {m['collection_date']} · {m['net_g']/1000:g} kg × ${rate_text(m['rate_units'])}/kg · {m['weight_basis']} reported weight"
        if m['request_key'].startswith('warehouse:'):
            desc=(f"Warehouse drop-off · {m['reference']} · {m['site_name']} · {m['collection_date']} · "
                  f"{m['packaging']} · {m['material']} · {m['net_g']/1000:.3f} kg × ${rate_text(m['rate_units'])}/kg")
        net=(m['net_g']*m['rate_units']+50000)//100000
        add(f'pods:{key}:{first}','POD Collections',first,last,aid,m['payer'] or m['client_name'],
            [charge(f"manual:{m['id']}",desc,net,manual_id=m['id'],net_g=m['net_g'],rate_units=m['rate_units'])],
            ('Review the recorded collection rate against the locked national $1.61/kg rate.' if payer_id is not None and m['rate_units']!=16100 else '') if aid else 'Set the collection billing account in Billing setup.')

    if not pods_only:
        add_transport_and_rental(conn, stamp, add, defaults, requested_transfer)
    query = "SELECT * FROM bf_auto_drafts WHERE state='open'"
    if pods_only:
        query += " AND kind='POD Collections'"
    active = {r['group_key']:r for r in conn.execute(query)}
    for key,group in groups.items():
        raw = json.dumps(group['lines'],ensure_ascii=False)
        issue = ' '.join(sorted(group['issues']))
        data = (group['kind'],group['start'],group['end'],group['account_id'],group['client'],raw,issue)
        version = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        previous = active.pop(key,None)
        if previous and previous['version']==version:
            continue
        if previous:
            conn.execute("UPDATE bf_auto_drafts SET kind=?,start=?,end=?,account_id=?,client=?,lines=?,issue=?,version=? WHERE id=?",
                         (*data,version,previous['id']))
        else:
            conn.execute("""INSERT INTO bf_auto_drafts(id,group_key,kind,start,end,account_id,client,lines,issue,version)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",(str(uuid4()),key,*data,version))
    for old in active.values():
        if old['kind']=='Bin Rental' and old['end']<stamp[:10]:
            # New billing settings can resolve a closed rental without changing its quantities.
            aid = profiles.sole_payer(conn) or (defaults['rental_account'] if defaults else None)
            if aid and (not old['account_id'] or (payer_id is not None and old['account_id']!=aid)):
                payer = conn.execute('SELECT name FROM bf_client_accounts WHERE id=?',(aid,)).fetchone()
                conn.execute("UPDATE bf_auto_drafts SET account_id=?,client=?,version=? WHERE id=?",
                             (aid,payer['name'],str(uuid4()),old['id']))
            continue
        conn.execute('DELETE FROM bf_auto_drafts WHERE id=?',(old['id'],))
    if not pods_only:
        conn.execute('INSERT OR REPLACE INTO bf_auto_billing_clock VALUES(1,?)',(stamp,))


def add_transport_and_rental(conn, stamp, add, defaults, requested_transfer):
    from binflow_invoices import transport_lines
    start,end = fortnight(date.fromisoformat(stamp[:10]))
    transfers = conn.execute("""SELECT b.*,a.name AS payer,p.number AS po,
        COALESCE(b.bulk_delivered_at,t.signed_at,t.received_at,b.pickup_date) AS billing_date,
        (b.bulk_delivered_at IS NOT NULL OR t.id IS NOT NULL) AS delivered
        FROM bf_interstate_bookings b
        LEFT JOIN bf_client_accounts a ON a.id=b.account_id
        LEFT JOIN bf_interstate_purchase_orders p ON p.booking_id=b.id
        LEFT JOIN bf_bale_transfers t ON t.id=(
            SELECT MAX(m.transfer_id) FROM bf_interstate_manifests m JOIN bf_bale_transfers mt ON mt.id=m.transfer_id
            WHERE m.booking_id=b.id AND mt.status IN ('received','handed_over'))
        WHERE b.locked_at IS NOT NULL AND b.cancelled_at IS NULL
          AND (b.bulk_delivered_at IS NOT NULL OR t.id IS NOT NULL OR b.id=? OR EXISTS(
              SELECT 1 FROM bf_auto_drafts d WHERE d.group_key='transfer:'||b.id AND d.state='open'))
        AND NOT EXISTS(SELECT 1 FROM bf_rental_invoices x WHERE x.booking_id=b.id AND x.status!='cancelled')
        AND NOT EXISTS(SELECT 1 FROM bf_auto_claims c WHERE c.source='transfer:'||b.id) ORDER BY b.id""", (requested_transfer,))
    for b in transfers:
        b = dict(b)
        aid, rate, fuel = profiles.billing_terms(conn, b)
        if aid:
            payer = conn.execute('SELECT name FROM bf_client_accounts WHERE id=?', (aid,)).fetchone()
            b['payer'] = payer['name'] if payer else None
        b.update(account_id=aid, rate_cents=rate, fuel_bps=fuel)
        entries = transport_lines(b)
        source = f"transfer:{b['id']}"
        lines = [charge(source,desc,rate,delivered=bool(b['delivered'])) for desc,qty,rate in entries]
        issue = '' if entries else 'The transfer has no confirmed transport price.'
        if not b['account_id']:
            issue = 'The transfer needs a billing account.'
        day = b['billing_date'][:10]
        add(source,'Transport',day,day,b['account_id'],b['payer'] or b['client_name'],lines,issue)
    # Keep the established two-week actual rental calculation, using the last observed stock
    # in each period. Never reconstruct a closed fortnight from today's stock.
    rent_key = 'rental:'+start
    covered = conn.execute("""SELECT 1 FROM bf_rental_invoices WHERE category_id=1 AND mode='actual'
        AND status!='cancelled' AND period_start<=? AND period_end>=?""",(end,start)).fetchone()
    data = report(conn)
    rental = data['totals']
    if not covered and (rental['billable_count'] or rental['review_count']):
        aid = profiles.sole_payer(conn) or (defaults['rental_account'] if defaults else None)
        account = conn.execute('SELECT name FROM bf_client_accounts WHERE id=?',(aid,)).fetchone()
        lines = [charge(rent_key,f"{data['sizes'][sid]['name']} · {qty} bins × 2 weeks at ${rate/100:.2f}/week",
                        qty*2*rate) for sid,qty in sorted(rental['billable'].items())
                 if qty and (rate:=data['sizes'][sid]['weekly_rental_cents']) is not None]
        issue = '' if rental['actual_cents'] is not None else 'Review the unpriced or flagged bins in Bin Rental Income.'
        add(rent_key,'Bin Rental',start,end,aid,account['name'] if account else 'National bin rental',lines,issue)


def pod_billing(conn, job_id, stamp):
    source = f'pod:{job_id}'
    def find_line():
        return conn.execute("""SELECT d.*,line.value AS pod_line FROM bf_auto_drafts d, json_each(d.lines) line
            WHERE d.kind='POD Collections' AND json_extract(line.value,'$.source')=? LIMIT 1""",(source,)).fetchone()
    draft = find_line()
    if not draft:
        # Include older signed PODs created before immediate draft generation.
        conn.execute('BEGIN IMMEDIATE')
        try:
            reconcile(conn,stamp,pods_only=True)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        draft = find_line()
    if not draft:
        return None
    line = json.loads(draft['pod_line'])
    lines = json.loads(draft['lines'])
    return dict(draft=draft,line=line,lines=lines,total=sum(x['net']+x['tax'] for x in lines))


def status_note(conn, stamp):
    cfg=xero.config(conn)
    if not cfg['tenant_id'] or not cfg['token_cipher']:
        return dict(revision='',message='Xero disconnected · Showing saved statuses')
    row=conn.execute('SELECT * FROM bf_xero_status_clock WHERE tenant=?',(cfg['tenant_id'],)).fetchone()
    if not row:
        return dict(revision='',message='Xero · Waiting for first draft check')
    message=row['message']
    if stamp and (datetime.fromisoformat(stamp)-datetime.fromisoformat(row['stamp'])).total_seconds()>660:
        message='Xero check overdue · Showing saved statuses'
    return dict(revision=row['revision'],message=message+' · '+row['stamp'][11:16]+' AEST')


def sync_drafts(app,conn,now):
    """Read one rotating batch per tick. Never post, approve or send an invoice."""
    cfg=xero.config(conn)
    tenant=cfg['tenant_id']
    if not tenant or not cfg['token_cipher']:
        return
    stamp=now()
    with conn:
        claim=conn.execute("""INSERT INTO bf_xero_status_clock(tenant,stamp,message,revision,until_s)
            VALUES(?,?,'Checking Xero drafts','',?)
            ON CONFLICT(tenant) DO UPDATE SET until_s=excluded.until_s
            WHERE until_s<=?""",(tenant,stamp,int(time.time())+295,int(time.time())))
        if not claim.rowcount:
            return
    batch=conn.execute("""SELECT i.id,i.invoice_id,i.xero_status,i.payload_json,i.snapshot_json,q.problem
        FROM bf_rental_invoices i LEFT JOIN bf_xero_draft_checks q ON q.local_id=i.id
        WHERE i.tenant_id=? AND i.mode='actual' AND i.status='created'
        AND i.xero_status IN ('DRAFT','SUBMITTED') AND i.invoice_id!=''
        ORDER BY COALESCE(q.checked,''),i.id LIMIT 40""",(tenant,)).fetchall()
    try:
        docs={}
        if batch:
            ids=','.join(xero.uuid_text(i['invoice_id']) for i in batch)
            result=xero.api(app,conn,'Invoices?'+urlencode(dict(IDs=ids,page=1)),tenant_id=tenant)
            docs={str(d.get('InvoiceID','')).lower():d for d in xero.records(result,'Invoices')}
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if xero.config(conn)['tenant_id']!=tenant:
                return
            changed=0
            flags_changed=False
            for item in batch:
                doc=docs.get(item['invoice_id'].lower(),{})
                status=doc.get('Status')
                try:
                    payload=json.loads(item['payload_json'])['Invoices'][0]
                    snap=json.loads(item['snapshot_json'])
                    matches=(doc.get('Type')=='ACCREC' and not doc.get('HasErrors')
                        and status in ('DRAFT','SUBMITTED','AUTHORISED','PAID','VOIDED','DELETED')
                        and doc.get('CurrencyCode')=='AUD'
                        and doc['Contact']['ContactID']==payload['Contact']['ContactID']
                        and doc.get('Reference','')==payload.get('Reference','')
                        and Decimal(str(doc['Total']))*100==snap['subtotal']+snap['gst'])
                except (ValueError,KeyError,IndexError,TypeError,InvalidOperation):
                    matches=False
                flags_changed |= bool(item['problem']) != (not matches)
                conn.execute('INSERT OR REPLACE INTO bf_xero_draft_checks VALUES(?,?,?)',
                             (item['id'],stamp,int(not matches)))
                if not matches or status==item['xero_status']:
                    continue
                updated=conn.execute("""UPDATE bf_rental_invoices SET xero_status=?,
                    invoice_number=COALESCE(NULLIF(?,''),invoice_number)
                    WHERE id=? AND tenant_id=? AND invoice_id=? AND status='created'
                    AND mode='actual' AND xero_status=? AND payload_json=? AND snapshot_json=?""",
                    (status,doc.get('InvoiceNumber'),item['id'],tenant,item['invoice_id'],
                     item['xero_status'],item['payload_json'],item['snapshot_json']))
                if updated.rowcount:
                    changed+=1
                    if status in ('AUTHORISED','PAID'):
                        conn.execute("UPDATE bf_auto_drafts SET state='approved' WHERE id=? AND state='drafted'",(item['id'],))
            message=f'Xero · {len(batch)} drafts checked · {changed} status changes' if batch else 'Xero · No linked drafts pending'
            conn.execute('UPDATE bf_xero_status_clock SET stamp=?,message=?,revision=CASE WHEN ? THEN ? ELSE revision END WHERE tenant=?',
                         (now(),message,int(bool(changed or flags_changed)),str(uuid4()),tenant))
        app.logger.info('BinFlow Xero draft check: checked=%d changed=%d',len(batch),changed)
    except Exception:
        conn.rollback()
        with conn:
            conn.execute("UPDATE bf_xero_status_clock SET stamp=?,message='Xero check failed · Retrying in 5 min' WHERE tenant=?",(now(),tenant))
        raise


def refresh(conn, stamp, always=False):
    conn.execute('BEGIN IMMEDIATE')
    try:
        last=conn.execute('SELECT last_run FROM bf_auto_billing_clock').fetchone()
        if always or not last or last['last_run'][:13]!=stamp[:13]:
            reconcile(conn,stamp)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def transfer_invoices(conn, booking_ids):
    """Find the active invoice or local draft for each booking in the current view."""
    rows = conn.execute(f"""
        SELECT b.value AS booking_id, COALESCE(i.id,d.id) AS id,i.status,i.xero_status,
               ({INVOICED_SQL}) AS invoiced
        FROM json_each(?) b
        LEFT JOIN bf_rental_invoices i ON i.booking_id=b.value AND i.status!='cancelled'
        LEFT JOIN bf_auto_drafts d ON d.group_key='transfer:'||b.value AND d.state='open'
        WHERE i.id IS NOT NULL OR d.id IS NOT NULL
    """, (json.dumps(booking_ids),))
    return {r['booking_id']:r for r in rows}


def register(app,db,require,render,now,actor):
    from binflow_invoices import issued
    def row(did):
        r=db().execute('SELECT * FROM bf_auto_drafts WHERE id=?',(did,)).fetchone()
        if not r: abort(404)
        return r

    def approval_settings(conn,draft):
        cfg=xero.config(conn)
        defaults=profiles.defaults(conn,cfg['tenant_id'])
        if not defaults or not cfg['tenant_id'] or not cfg['token_cipher'] or defaults['tenant']!=cfg['tenant_id']:
            raise ValueError('Connect Xero and save the billing defaults in Billing setup.')
        profiles.require_sole_payer(conn,draft['account_id'])
        link=profiles.linked_contact(conn,cfg['tenant_id'],draft['account_id'])
        if not link or (profiles.sole_payer(conn) is not None and link['contact_name'].strip().casefold()!='blocktexx pty ltd'): raise ValueError('Link BlockTexx Pty Ltd to its Xero contact in Billing setup.')
        opts=json.loads(cfg['choices_json'])
        account,tax=profiles.ledger(opts,defaults)
        if not account or not tax: raise ValueError('Review the income account and 10% sales GST code in Billing setup.')
        return cfg,link,account,tax

    @app.route('/binflow/setup/invoice-billing',methods=['GET','POST'])
    @require('binflow_office')
    def bf_auto_billing_setup():
        from app import valid_email
        from binflow_invoices import contacts, categories
        conn=db();cfg=xero.config(conn)
        opts,error=xero.directory_for_page(app,conn,cfg,request.args.get('refresh')=='yes')
        if request.method=='POST':
            try:
                conn.execute('BEGIN IMMEDIATE')
                if cfg['tenant_id']!=request.form.get('tenant') or cfg['tenant_id']!=xero.config(conn)['tenant_id']:
                    raise ValueError('The Xero organisation changed. Refresh Billing setup.')
                action=request.form.get('action')
                aid=request.form.get('account_id',type=int)
                if request.form.get('account_id') and aid is None:
                    raise ValueError('Choose a valid billing account.')
                if (action not in ('defaults','collection_default','routing') or aid is not None) and not conn.execute(
                        'SELECT 1 FROM bf_client_accounts WHERE id=? AND active=1',(aid,)).fetchone():
                    raise ValueError('Choose an active client billing account.')
                if action in ('defaults','collection_default','transfer_terms','email'):
                    profiles.require_sole_payer(conn,aid)
                if action=='routing' and aid is not None:
                    profiles.require_sole_payer(conn,aid)
                if action=='defaults':
                    profiles.save_defaults(conn,cfg['tenant_id'],opts,request.form.get('account_code'),
                                           request.form.get('tax_code'),aid)
                elif action=='transfer_terms':
                    transfer = conn.execute('SELECT * FROM bf_interstate_bookings WHERE id=?',
                                            (request.form.get('booking',type=int),)).fetchone()
                    if not transfer or transfer['version']!=request.form.get('version',type=int):
                        raise ValueError('The transfer changed. Reopen its billing details.')
                    profiles.save_terms(conn,transfer,aid,request.form,now(),actor(),edit=True)
                elif action=='forget_rate':
                    conn.execute('''DELETE FROM bf_recurring_freight_terms WHERE account_id=? AND portal=? AND origin=?
                        AND destination=? AND vehicle=? AND job_type=? AND unit_cents=? AND fuel_bps=?''',
                        (aid,*(request.form.get(k) for k in ('portal','origin','destination','vehicle','job_type','unit_cents','fuel_bps'))))
                elif action=='forget_client':
                    conn.execute('DELETE FROM bf_office_billing_clients WHERE portal=? AND booking_name=? AND account_id=?',
                                 (request.form.get('portal'), request.form.get('booking_name'),aid))
                elif action=='collection_default':
                    if not cfg['tenant_id']:
                        raise ValueError('Connect Xero before saving a collection billing default.')
                    if aid is not None and not profiles.linked_contact(conn,cfg['tenant_id'],aid):
                        raise ValueError('Link this billing client to its Xero contact first.')
                    if aid is None:
                        conn.execute('DELETE FROM bf_pod_billing_defaults WHERE tenant=?',(cfg['tenant_id'],))
                    else:
                        conn.execute('INSERT OR REPLACE INTO bf_pod_billing_defaults VALUES(?,?)',(cfg['tenant_id'],aid))
                    reconcile(conn,now(),pods_only=True)
                elif action=='routing':
                    cid=request.form.get('client_id',type=int)
                    if not conn.execute('SELECT 1 FROM bf_clients WHERE id=?',(cid,)).fetchone(): raise ValueError('Choose a collection client.')
                    if aid is None:
                        conn.execute('DELETE FROM bf_pod_bill_to WHERE client_id=?',(cid,))
                    else:
                        conn.execute('INSERT OR REPLACE INTO bf_pod_bill_to VALUES(?,?)',(cid,aid))
                    reconcile(conn,now(),pods_only=True)
                elif action=='email':
                    address=request.form.get('email','').strip()
                    if not valid_email(address): raise ValueError('Enter one valid billing email address.')
                    conn.execute('INSERT OR REPLACE INTO bf_billing_emails VALUES(?,?)',(aid,address))
                else: abort(400)
                conn.commit();flash('Billing setup saved.','success')
                if action=='transfer_terms':
                    draft = transfer_invoices(conn,[transfer['id']]).get(transfer['id'])
                    if draft:
                        return redirect(url_for('bf_auto_review',did=draft['id']))
                if action in ('collection_default','routing'):
                    return redirect(url_for('bf_auto_billing_setup',collection_client=cid if action=='routing' else None,_anchor='collection-billing'),code=303)
                if action=='email':
                    return redirect(url_for('bf_auto_billing_setup',billing_client=aid,_anchor='billing-email'),code=303)
                return redirect(url_for('bf_auto_billing_setup'))
            except ValueError as exc:
                conn.rollback();flash(str(exc),'error')
        cfg=xero.config(conn)
        transfer=conn.execute('SELECT * FROM bf_interstate_bookings WHERE id=?',(request.args.get('booking',type=int),)).fetchone()
        terms = profiles.billing_terms(conn,transfer) if transfer else None
        payer_id = profiles.sole_payer(conn)
        client_accounts = [a for a in contacts(conn,cfg['tenant_id']) if payer_id is None or a['id']==payer_id]
        selected_id = request.args.get('billing_client',type=int)
        selected = next((a for a in client_accounts if a['id']==selected_id),None)
        selected_email = conn.execute('SELECT email FROM bf_billing_emails WHERE account_id=?',(selected_id,)).fetchone()
        collection_default = conn.execute('SELECT account_id FROM bf_pod_billing_defaults WHERE tenant=?',(cfg['tenant_id'],)).fetchone()
        collection_client = request.args.get('collection_client',type=int)
        return render('auto_billing_setup',section='setup',transfer=transfer, terms=terms,
            collection_default=collection_default,collection_client=collection_client,sole_payer_id=payer_id,
            route=profiles.lane(transfer) if transfer else None, defaults=profiles.defaults(conn,cfg['tenant_id']),
            saved_clients=conn.execute('SELECT m.*,a.name FROM bf_office_billing_clients m JOIN bf_client_accounts a ON a.id=m.account_id ORDER BY a.name,m.booking_name'),
            saved_rates=conn.execute('SELECT f.*,a.name FROM bf_recurring_freight_terms f JOIN bf_client_accounts a ON a.id=f.account_id ORDER BY a.name,f.origin,f.destination'),

            categories=categories(conn),accounts=client_accounts,selected=selected,selected_email=selected_email,options=opts,error=error,tenant=cfg['tenant_id'],
            connected=bool(cfg['tenant_id'] and cfg['token_cipher']),clients=conn.execute("""SELECT c.id,c.name,a.name AS payer,m.account_id
            FROM bf_clients c LEFT JOIN bf_pod_bill_to m ON m.client_id=c.id LEFT JOIN bf_client_accounts a ON a.id=m.account_id
            ORDER BY c.name""").fetchall(),emails=conn.execute('SELECT e.email,a.name FROM bf_billing_emails e JOIN bf_client_accounts a ON a.id=e.account_id').fetchall())

    @app.post('/binflow/interstate-transfers/<int:bid>/invoice-draft')
    @require('binflow_office')
    def bf_transfer_invoice_draft(bid):
        conn = db()
        def existing_or_eligible():
            booking = conn.execute('SELECT locked_at,cancelled_at FROM bf_interstate_bookings WHERE id=?',(bid,)).fetchone()
            if not booking:
                abort(404)
            existing = transfer_invoices(conn,[bid]).get(bid)
            if existing and existing['status']:
                return redirect(url_for('bf_rental_invoice',identifier=existing['id']), code=303)
            if not booking['locked_at'] or booking['cancelled_at']:
                abort(409, 'Only confirmed transfers can be invoiced.')
        existing = existing_or_eligible()
        if existing:
            return existing
        try:
            tenant = xero.verify_draft_connection(app,conn,request.form.get('tenant'))
        except xero.XeroError as exc:
            flash('Invoice was not sent. ' + str(exc),'error')
            return redirect(url_for('bf_xero_settings'),code=303)
        conn.execute('BEGIN IMMEDIATE')
        existing = existing_or_eligible()
        if existing:
            conn.rollback()
            return existing
        if not xero.booking_po(conn,bid):
            conn.rollback()
            flash('Add the purchase order number before creating the Xero draft.','error')
            from sbtx import office_detail_url
            return redirect(office_detail_url(conn, bid, _anchor='purchase-order'),code=303)
        reconcile(conn, now(), requested_transfer=bid)
        draft = row(transfer_invoices(conn,[bid])[bid]['id'])
        conn.commit()
        if not draft['issue']:
            try:
                approval_settings(conn,draft)
            except ValueError:
                return redirect(url_for('bf_auto_review',did=draft['id']),code=303)
            return submit_invoice(draft['id'],True,draft['version'],tenant,from_booking=True)
        return redirect(url_for('bf_auto_review',did=draft['id']),code=303)

    def draft_profile(conn, d, selected, opts):
        b = conn.execute('SELECT * FROM bf_interstate_bookings WHERE id=?', (d['group_key'].split(':')[1],)).fetchone()
        tenant = xero.config(conn)['tenant_id']
        aid, rate, fuel = profiles.billing_terms(conn,b,selected)
        payer = conn.execute('SELECT id,name FROM bf_client_accounts WHERE id=? AND active=1',(aid,)).fetchone()
        link = profiles.linked_contact(conn,tenant,aid)
        saved = profiles.defaults(conn,tenant)
        account,tax = profiles.ledger(opts,saved)
        route = profiles.lane(b)
        # A stale tab cannot overwrite another operator's saved profile or bill a different amount.
        signature = (d['version'],b['version'],tenant,aid,rate,fuel,link['contact_id'] if link else None,
                     account['code'] if account else None,tax['code'] if tax else None,xero.booking_po(conn,b['id']))
        revision = hashlib.sha256(json.dumps(signature).encode()).hexdigest()
        return dict(booking=b,payer=payer,aid=aid,rate=rate,fuel=fuel,route=route,link=link,
                    account=account,tax=tax,saved=saved,revision=revision,tenant=tenant)

    @app.post('/binflow/invoices/review/<did>/billing-profile')
    @require('binflow_office')
    def bf_draft_billing_profile(did):
        conn = db()
        d = row(did)
        if d['kind'] != 'Transport':
            abort(404)
        if d['state'] != 'open':
            return redirect(url_for('bf_auto_review',did=did),code=303)
        selected = request.form.get('billing_client',type=int)
        try:
            tenant = request.form.get('tenant','')
            conn.execute('BEGIN IMMEDIATE')
            reconcile(conn,now())
            d = row(did)
            if d['state'] != 'open':
                conn.rollback()
                return redirect(url_for('bf_auto_review',did=did),code=303)
            cfg = xero.config(conn)
            if not tenant or tenant != cfg['tenant_id'] or not cfg['token_cipher']:
                raise ValueError('Reconnect the Xero organisation selected for this draft.')
            opts = json.loads(cfg['choices_json'])
            profile = draft_profile(conn,d,selected,opts)
            if not profile['payer'] or profile['revision'] != request.form.get('profile_revision') or tenant != profile['tenant']:
                raise ValueError('Billing details changed. Review this draft before continuing.')
            b = profile['booking']
            if not xero.booking_po(conn,b['id']):
                raise ValueError('Add the booking’s PO number before creating a Xero draft.')
            if not profile['account'] or not profile['tax']:
                saved = profile['saved']
                profiles.save_defaults(conn, tenant, opts,
                    profile['account']['code'] if profile['account'] else request.form.get('account_code'),
                    profile['tax']['code'] if profile['tax'] else request.form.get('tax_code'),
                    saved['rental_account'] if saved else None)
            aid = profile['aid']
            if not profile['link']:
                profiles.save_contact(conn,tenant,aid,opts,request.form.get('contact'))
            profiles.save_terms(conn,b,aid,request.form,now(),actor())
            reconcile(conn,now(),requested_transfer=b['id'])
            updated = row(did)
            if updated['issue'] or updated['account_id']!=aid:
                raise ValueError(updated['issue'] or 'Review the billing account.')
            _, contact, account, tax = approval_settings(conn,updated)
            profile_settings = (contact['contact_id'],account['code'],tax['code'],xero.booking_po(conn,b['id']))
            conn.commit()
        except ValueError as exc:
            conn.rollback()
            flash(str(exc),'error')
            return bf_auto_review(did),400
        try:
            xero.verify_draft_connection(app,conn,tenant)
        except xero.XeroError as exc:
            flash('Billing profile saved. The draft is ready to retry when Xero reconnects. ' + str(exc),'warning')
            return redirect(url_for('bf_auto_review',did=did),code=303)
        return submit_invoice(did,True,updated['version'],tenant,from_booking=True,expected_settings=profile_settings)

    @app.get('/binflow/invoices/review/<did>')
    @require('binflow_office')
    def bf_auto_review(did):
        conn=db();refresh(conn,now(),True);d=row(did)
        lines=json.loads(d['lines']);net,tax=totals(lines)
        cfg=link=None
        reason = d['issue']
        bid = int(d['group_key'].split(':')[1]) if d['kind']=='Transport' else None
        po = xero.booking_po(conn,bid) if bid else ''
        invoice = conn.execute('SELECT * FROM bf_rental_invoices WHERE id=?',(did,)).fetchone()
        reference = json.loads(invoice['payload_json'])['Invoices'][0]['Reference'] if invoice else None
        if not reason and d['state']=='open':
            try: cfg,link,_,_ = approval_settings(conn,d)
            except ValueError as exc: reason=str(exc)
        profile = None
        options = {}
        clients = []
        if bid and reason and d['state']=='open':
            config = xero.config(conn)
            if config['tenant_id'] and config['token_cipher']:
                options, directory_error = xero.directory_for_page(app,conn,config)
                if directory_error:
                    flash(directory_error,'warning')
                profile = draft_profile(conn,d,request.values.get('billing_client',type=int),options)
                if not d['account_id']:
                    clients = conn.execute('SELECT id,name,username FROM bf_client_accounts WHERE active=1 ORDER BY name,id').fetchall()
        return render('auto_invoice',national_payer_id=profiles.sole_payer(conn),profile=profile,options=options,billing_clients=clients,section='invoices',d=d,lines=lines,net=net,tax=tax,reason=reason,link=link,cfg=cfg,
            ready=d['kind']=='Transport' or d['end']<now()[:10],
            email=conn.execute('SELECT email FROM bf_billing_emails WHERE account_id=?',(d['account_id'],)).fetchone(),
            invoice=invoice,xero_reference=reference,po_number=po)

    def record_remote(conn,did,remote,*,rechecking=False):
        item=conn.execute('SELECT * FROM bf_rental_invoices WHERE id=?',(did,)).fetchone()
        payload=json.loads(item['payload_json'])['Invoices'][0]
        valid_statuses = {'AUTHORISED','PAID'}
        if payload['Status']=='DRAFT':
            valid_statuses = {'DRAFT','AUTHORISED','PAID'} if rechecking else {'DRAFT'}
        if (remote.get('Type')!='ACCREC' or remote.get('Reference')!=payload['Reference']
                or remote.get('Contact',{}).get('ContactID')!=payload['Contact']['ContactID']
                or remote.get('Status') not in valid_statuses or remote.get('HasErrors')):
            raise ValueError('Xero did not confirm the expected invoice status and billing contact.')
        reviewed = json.loads(item['snapshot_json'])
        if remote.get('CurrencyCode') not in (None,'AUD') or (remote.get('Total') is not None and
                Decimal(str(remote['Total']))*100 != reviewed['subtotal']+reviewed['gst']):
            raise ValueError('The confirmed Xero total differs from the reviewed draft.')
        invoice_id=xero.uuid_text(remote.get('InvoiceID'))
        conn.execute("UPDATE bf_rental_invoices SET status='created',xero_status=?,invoice_id=?,invoice_number=?,error='' WHERE id=?",
                     (remote['Status'],invoice_id,str(remote.get('InvoiceNumber','')),did))
        state = 'drafted' if remote['Status']=='DRAFT' else 'approved'
        conn.execute("UPDATE bf_auto_drafts SET state=? WHERE id=?",(state,did))
        conn.commit()

    @app.post('/binflow/invoices/review/<did>/xero-draft',endpoint='bf_auto_xero_draft')
    @app.post('/binflow/invoices/review/<did>/approve')
    @require('binflow_office')
    def bf_auto_approve(did):
        save_draft = request.endpoint=='bf_auto_xero_draft'
        d = row(did)
        if save_draft and d['kind']!='Transport':
            abort(404)
        if d['state']!='open':
            return redirect(url_for('bf_auto_review',did=did))
        tenant = request.form.get('tenant','')
        if save_draft:
            try:
                xero.verify_draft_connection(app,db(),tenant)
            except xero.XeroError as exc:
                flash('Invoice was not sent. ' + str(exc),'error')
                return redirect(url_for('bf_auto_review',did=did))
        return submit_invoice(did,save_draft,request.form.get('version'),tenant)

    def submit_invoice(did,save_draft,version,tenant,*,from_booking=False,expected_settings=None):
        conn=db()
        try:
            conn.execute('BEGIN IMMEDIATE');reconcile(conn,now());d=row(did)
            if d['state']!='open' or version!=d['version']:
                raise ValueError('The draft changed. Review its current lines before continuing.')
            if d['kind']!='Transport' and d['end']>=now()[:10]:
                raise ValueError('This fortnight is still collecting charges.')
            if d['issue']: raise ValueError(d['issue'])
            cfg,link,account,tax=approval_settings(conn,d)
            if tenant!=cfg['tenant_id'] or (not from_booking and request.form.get('contact')!=link['contact_id']):
                raise ValueError('The billing contact or organisation changed. Review the draft again.')
            lines=json.loads(d['lines']);net,gst=totals(lines)
            if not lines or net<=0: raise ValueError('There are no positive billable charges.')
            if d['kind']=='Transport' and not save_draft and not lines[0]['delivered']:
                raise ValueError('This transfer can be saved as a Xero draft before delivery.')
            category=conn.execute('SELECT id FROM bf_invoice_categories WHERE name=? COLLATE NOCASE',(d['kind'],)).fetchone()[0]
            bid=int(d['group_key'].split(':')[1]) if d['kind']=='Transport' else None
            if d['kind']=='Bin Rental' and conn.execute("""SELECT 1 FROM bf_rental_invoices WHERE category_id=1 AND
                 status!='cancelled' AND mode='actual' AND period_start<=? AND period_end>=?""",(d['end'],d['start'])).fetchone():
                raise ValueError('This rental fortnight already has an invoice.')
            ref='BF-'+did
            issued_date=now()[:10]
            invoice=dict(Type='ACCREC',Status='DRAFT' if save_draft else 'AUTHORISED',CurrencyCode='AUD',LineAmountTypes='Exclusive',
                Contact={'ContactID':link['contact_id']},Date=issued_date,DueDate=(date.fromisoformat(issued_date)+timedelta(days=14)).isoformat(),
                LineItems=[dict(Description=i['description'],Quantity=1,UnitAmount=i['net']/100,
                    AccountCode=account['code'],TaxType=tax['code']) for i in lines])
            po = xero.booking_po(conn,bid) if bid else request.form.get('po_number')
            if expected_settings and expected_settings!=(link['contact_id'],account['code'],tax['code'],po):
                raise ValueError('Billing details changed. Review the draft again.')
            xero.set_invoice_po(app,invoice,po,did)
            snapshot=dict(category=d['kind'],contact=dict(id=link['contact_id'],name=link['contact_name']),account=account,tax=tax,
                subtotal=net,gst=gst,lines=[dict(i,quantity=1,rate=i['net']) for i in lines])
            conn.execute("""INSERT INTO bf_rental_invoices(id,tenant_id,tenant_name,period_start,period_end,mode,status,
                reference,snapshot_json,payload_json,created_by,created_at,attempted_at,category_id,portal_account_id,booking_id)
                VALUES(?,?,?,?,?,'actual','sending',?,?,?,?,?,?,?,?,?)""",(did,cfg['tenant_id'],cfg['tenant_name'],d['start'],d['end'],
                ref,json.dumps(snapshot),json.dumps(dict(Invoices=[invoice])),actor(),now(),now(),category,d['account_id'],bid))
            conn.executemany('INSERT INTO bf_auto_claims VALUES(?,?)',[(s,did) for s in {i['source'] for i in lines}])
            conn.execute("UPDATE bf_auto_drafts SET state='sending' WHERE id=?",(did,));conn.commit()
            try:
                result=xero.records(xero.api(app,conn,'Invoices','POST',dict(Invoices=[invoice]),key=did,tenant_id=cfg['tenant_id']),'Invoices')
                if len(result)!=1: raise ValueError('Unexpected invoice response from Xero.')
                record_remote(conn,did,result[0])
            except xero.XeroAuthorisationError as exc:
                # A rejected request is safe to try again after reconnecting.
                conn.execute('BEGIN IMMEDIATE')
                removed = conn.execute("DELETE FROM bf_rental_invoices WHERE id=? AND status='sending'",(did,)).rowcount
                if removed:
                    conn.execute('DELETE FROM bf_auto_claims WHERE draft_id=?',(did,))
                    conn.execute("UPDATE bf_auto_drafts SET state='open' WHERE id=?",(did,))
                conn.commit()
                raise ValueError('Invoice was not sent. ' + str(exc)) from exc
            except (ValueError,OSError) as exc:
                conn.execute("UPDATE bf_rental_invoices SET status='uncertain',error=? WHERE id=? AND status='sending'",(str(exc),did));conn.commit()
                raise ValueError('Check the saved reference in Xero to confirm the result.') from exc
            flash('Draft created in Xero.' if save_draft else 'Invoice approved in Xero.','success')
        except (ValueError,sqlite3.IntegrityError) as exc:
            conn.rollback();flash(str(exc),'error')
        return redirect(url_for('bf_auto_review',did=did))

    @app.post('/binflow/invoices/review/<did>/check')
    @require('binflow_office')
    def bf_auto_check(did):
        conn=db();d=row(did)
        if d['state'] not in ('sending','drafted'): abort(409)
        item=conn.execute('SELECT * FROM bf_rental_invoices WHERE id=?',(did,)).fetchone()
        try:
            remote=xero.find_exported_invoice(app,conn,item)
            record_remote(conn,did,remote,rechecking=True);flash('Xero invoice status confirmed.','success')
        except ValueError as exc: conn.rollback();flash(str(exc),'error')
        return redirect(url_for('bf_auto_review',did=did))

    def package(d):
        from binflow_invoices import pdf_bytes
        conn=db()
        if d['state']!='approved' or d['kind']!='POD Collections': abort(409)
        item=conn.execute('SELECT * FROM bf_rental_invoices WHERE id=?',(d['id'],)).fetchone()
        contact=json.loads(item['snapshot_json'])['contact']['id']
        if xero.config(conn)['tenant_id']!=item['tenant_id']: raise ValueError('Reconnect the original Xero organisation.')
        docs=xero.records(xero.api(app,conn,'Invoices/'+item['invoice_id'],tenant_id=item['tenant_id']),'Invoices')
        if len(docs)!=1 or docs[0].get('InvoiceID')!=item['invoice_id'] or not issued(docs[0],contact):
            raise ValueError('This invoice is no longer available for issue to this client.')
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('Invoice.pdf',pdf_bytes(app,conn,item['tenant_id'],item['invoice_id']))
            for line in json.loads(d['lines']):
                if line.get('manual_id'):
                    from binflow_manual_collections import pdf_bytes as manual_pdf
                    z.writestr(f"PODs/MC-{line['manual_id']:06d}.pdf",manual_pdf(conn,line['manual_id']))
                    continue
                job=conn.execute('SELECT * FROM bf_jobs WHERE id=?',(line['job_id'],)).fetchone()
                if not job or job['pod_deleted_at'] or not job['pod_signed_at']: raise ValueError('A supporting POD was withdrawn. Review the batch.')
                response=app.view_functions['bf_pod_pdf'](job_id=job['id'])
                response.direct_passthrough=False
                try: z.writestr(f"PODs/{job['code']}.pdf",response.get_data())
                finally: response.close()
        return output.getvalue()

    @app.get('/binflow/invoices/review/<did>/batch.zip')
    @require('binflow_office')
    def bf_auto_download(did):
        d=row(did)
        try: data=package(d)
        except ValueError as exc: flash(str(exc),'error');return redirect(url_for('bf_auto_review',did=did))
        return send_file(io.BytesIO(data),mimetype='application/zip',as_attachment=True,download_name=f"POD-invoice-{d['start']}-{d['end']}.zip")

    @app.post('/binflow/invoices/review/<did>/email')
    @require('binflow_office')
    def bf_auto_email(did):
        import smtplib
        conn=db();d=row(did)
        try:
            dest=conn.execute('SELECT email FROM bf_billing_emails WHERE account_id=?',(d['account_id'],)).fetchone()
            if not dest or dest['email']!=request.form.get('email'): raise ValueError('Review the configured billing email address.')
            if not app.config['SMTP_HOST'] or not app.config['SMTP_FROM']: raise ValueError('Connect outgoing email in Settings.')
            data=package(d)
            message=EmailMessage();message['To']=dest['email'];message['From']=app.config['SMTP_FROM']
            message['Subject']=f"SB Empire · collection invoice and signed PODs · {d['start']} to {d['end']}"
            message.set_content(f"Please find the approved collection invoice and its supporting signed PODs for {d['start']} to {d['end']} attached.")
            message.add_attachment(data,maintype='application',subtype='zip',filename=f"POD-invoice-{d['end']}.zip")
            claim=conn.execute("UPDATE bf_auto_drafts SET mail_state='sending' WHERE id=? AND mail_state IS NULL",(did,));conn.commit()
            if not claim.rowcount: raise ValueError('This email has already been sent or is awaiting delivery confirmation.')
            try: send_smtp(app.config,message)
            except (OSError,smtplib.SMTPException) as exc:
                conn.execute("UPDATE bf_auto_drafts SET mail_state='uncertain' WHERE id=?",(did,));conn.commit()
                raise ValueError('Delivery could not be confirmed. Check the sending mailbox before sending another copy.') from exc
            conn.execute("UPDATE bf_auto_drafts SET mail_state='sent',sent_at=? WHERE id=?",(now(),did));conn.commit()
            flash('Invoice and signed PODs emailed to '+dest['email']+'.','success')
        except ValueError as exc: conn.rollback();flash(str(exc),'error')
        return redirect(url_for('bf_auto_review',did=did))

    if not app.testing:
        def observe():
            pause = threading.Event()
            while True:
                try:
                    with app.app_context():
                        refresh(db(),now())
                except Exception:
                    app.logger.exception('Automatic invoice draft refresh failed')
                try:
                    with app.app_context():
                        sync_drafts(app,db(),now)
                except Exception as exc:
                    app.logger.warning('Xero draft check failed (%s)',type(exc).__name__)
                pause.wait(300)
        threading.Thread(target=observe,name='binflow-billing',daemon=True).start()

