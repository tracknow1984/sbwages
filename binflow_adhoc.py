"""Client-entered, itemised collections for the office request queue."""
import re
import secrets
from itertools import groupby, zip_longest

from flask import abort, flash, g, redirect, render_template, request, url_for


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_adhoc_requests (
            id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id),
            token TEXT NOT NULL, site_id INTEGER NOT NULL REFERENCES bf_locations(id),
            client TEXT NOT NULL, site TEXT NOT NULL, address TEXT NOT NULL, state TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Pending', created_at TEXT NOT NULL,
            reviewed_at TEXT, reviewed_by INTEGER REFERENCES users(id), UNIQUE(account_id, token));
        CREATE TABLE IF NOT EXISTS bf_adhoc_items (
            request_id INTEGER NOT NULL REFERENCES bf_adhoc_requests(id), position INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('Bag','Bin')), size_name TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK(quantity > 0), PRIMARY KEY(request_id,position));
    """)


def sites_for(conn, account):
    # The national profile manager can already select sites across the entire directory.
    national = g.client_site_approval and 'profiles.view' in g.client_rights
    return conn.execute("""SELECT l.id,c.name AS client,l.name AS site,l.address,l.state
        FROM bf_locations l JOIN bf_clients c ON c.id=l.client_id
        LEFT JOIN bf_site_profiles p ON p.location_id=l.id
        WHERE l.kind='client' AND COALESCE(p.active,1)=1
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=c.id)
        AND (:national OR EXISTS(SELECT 1 FROM bf_client_site_scope s WHERE s.account_id=:aid AND s.site_id=l.id)
            OR (:legacy AND NOT EXISTS(SELECT 1 FROM bf_interstate_accounts i WHERE i.account_id=:aid)
                AND NOT EXISTS(SELECT 1 FROM bf_client_site_scope s WHERE s.account_id=:aid)
                AND EXISTS(SELECT 1 FROM bf_client_account_scope s WHERE s.account_id=:aid AND s.client_id=l.client_id)))
        ORDER BY c.name COLLATE NOCASE,l.name COLLATE NOCASE,l.state,l.id""",
        dict(national=national, aid=account['id'], legacy=account['username']!='blocktexx')).fetchall()


def requests_for(conn, *, account_id=None, state=''):
    where, params = ('r.account_id=?', [account_id]) if account_id is not None else ('1=1', [])
    if state:
        where += ' AND r.state=?'
        params.append(state)
    rows = conn.execute("""SELECT r.id,r.client,r.site,r.address,r.state,r.status,r.created_at,a.name AS account,
        i.kind,i.size_name,i.quantity FROM bf_adhoc_requests r JOIN bf_client_accounts a ON a.id=r.account_id
        JOIN bf_adhoc_items i ON i.request_id=r.id WHERE """ + where +
        " ORDER BY (r.status='Pending') DESC,r.id DESC,i.position", params)
    result = []
    for _, items in groupby(rows, key=lambda row: row['id']):
        lines = list(items)
        result.append(dict(dict(lines[0]), lines=lines))
    return result


def register_client(app, db, client_access, now):
    @app.route('/binflow/client/adhoc-collection', methods=['GET','POST'])
    @client_access
    def bf_client_adhoc():
        conn = db()
        account = g.bf_client
        error = None
        token = request.form.get('token', '') if request.method == 'POST' else secrets.token_hex(16)
        if request.method == 'POST':
            conn.execute('BEGIN IMMEDIATE')
        sites = sites_for(conn, account)
        sizes = {str(r['id']): r['name'] for r in conn.execute('SELECT id,name FROM bf_sizes ORDER BY litres,name')}
        lines = list(zip_longest(*(request.form.getlist(k) for k in ('kind','size','quantity')), fillvalue=''))
        if request.method == 'POST':
            try:
                if not re.fullmatch(r'[0-9a-f]{32}', token):
                    raise ValueError('Refresh the form before submitting this request.')
                saved = conn.execute('SELECT id FROM bf_adhoc_requests WHERE account_id=? AND token=?',
                                     (account['id'],token)).fetchone()
                if saved:
                    rid = saved['id']
                else:
                    site = next((s for s in sites if str(s['id']) == request.form.get('site_id')), None)
                    if not site:
                        raise ValueError('Choose an available client site.')
                    if not lines:
                        raise ValueError('Add a bag or bin to the request.')
                    items = []
                    for pos, (kind, size, qty) in enumerate(lines, 1):
                        if kind not in ('Bag','Bin') or not re.fullmatch(r'[1-9][0-9]{0,8}', qty):
                            raise ValueError(f'Choose a bag or bin and enter a positive whole quantity on line {pos}.')
                        if (kind == 'Bin' and size not in sizes) or (kind == 'Bag' and size):
                            raise ValueError(f'Choose a size for bins only on line {pos}.')
                        items.append((pos,kind,sizes.get(size,''),int(qty)))
                    rid = conn.execute("""INSERT INTO bf_adhoc_requests
                        (account_id,token,site_id,client,site,address,state,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (account['id'],token,site['id'],site['client'],site['site'],site['address'],site['state'],now())).lastrowid
                    conn.executemany('INSERT INTO bf_adhoc_items VALUES(?,?,?,?,?)', [(rid,*item) for item in items])
                conn.commit()
                flash(f'Collection request AC-{rid} sent to the office.', 'success')
                return redirect(url_for('bf_client_adhoc', _anchor=f'request-{rid}'),303)
            except ValueError as exc:
                conn.rollback()
                error = str(exc)
                if not re.fullmatch(r'[0-9a-f]{32}',token):
                    token = secrets.token_hex(16)
        return render_template('binflow/client_adhoc.html',account=account,sites=sites,sizes=sizes,
            lines=lines or [('Bag','','1')],token=token,error=error,
            bookings=requests_for(conn,account_id=account['id'])), 400 if error else 200


def register_review(app, db, require, success, now):
    @app.post('/binflow/collection-requests/adhoc/<int:rid>')
    @require('binflow_office')
    def bf_review_adhoc(rid):
        decision = request.form.get('decision')
        if decision not in ('Approved','Declined'):
            abort(400)
        changed = db().execute("""UPDATE bf_adhoc_requests SET status=?,reviewed_at=?,reviewed_by=?
            WHERE id=? AND status='Pending'""", (decision,now(),g.user['id'],rid))
        if not changed.rowcount:
            db().rollback()
            abort(409, 'This request has already been reviewed or is unavailable.')
        return success(f'Collection request AC-{rid} {decision.lower()}.','bf_collection_requests',
                       state=request.form.get('state',''))
