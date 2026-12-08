"""Client portal permissions, attached to an account ID and checked for each request."""
import hashlib
import json
from flask import abort, flash, g, redirect, request, url_for

SBTX_RIGHTS = {'sbtx.view', 'sbtx.add', 'sbtx.edit'}

DECOMM_RIGHTS = {'decomm.view', 'decomm.add', 'decomm.edit'}

MODULES = (
    ('sbtx','Own SBTX transport jobs',('view','add','edit')),
    ('bookings','Own interstate bookings',('view','add','edit')),
    ('national','National local pickups',('view',)),
    ('profiles','National client profiles',('view','add','edit','schedule')),
    ('decomm','Decomm Partners',('view','add','edit')),
    ('invoices','Own client invoices',('view',)),
    ('pods','Completed PODs',('view',)),
    ('calendar','Approved-site collection calendar',('view',)),
    ('requests','Approved-site collection requests',('view',)),
)
ENDPOINTS = {
    'bf_portal_profile_status':'profiles.edit',
    'bf_client_interstate_pod':'bookings.view', 'bf_client_interstate_pod_pdf':'bookings.view',
    'sbtx_client.pod':'sbtx.view', 'sbtx_client.pod_pdf':'sbtx.view',
    'sbtx_client.calendar':'sbtx.view', 'sbtx_client.new_job':'sbtx.add',
    'sbtx_client.detail':'sbtx.view', 'sbtx_client.edit':'sbtx.edit',
    'sbtx_client.legacy_po':'sbtx.view', 'sbtx_client.reschedule':'sbtx.view', 'sbtx_client.po':'sbtx.view',
    'sbtx_client.job':'sbtx.view', 'sbtx_client.po_file':'sbtx.view',
    'bf_client_decomm_partners':'decomm.view', 'bf_client_decomm_new':'decomm.add',
    'bf_client_decomm_edit':'decomm.edit',
    'bf_client_communications':'communications.view', 'bf_client_message_attachment':'warehouses.view',
    'bf_client_dropoffs':'warehouses.view', 'bf_client_warehouses':'warehouses.view', 'bf_client_warehouse_chat':'warehouses.view',
    'bf_client_reissue':'bookings.add', 'bf_client_booking_details':'bookings.edit','bf_client_interstate_cancel':'bookings.edit',
    'bf_client_interstate_reschedule':'bookings.view',
    'bf_client_rigid_quote':'bookings.view', 'bf_client_interstate':'bookings.view', 'bf_client_interstate_detail':'bookings.view',
    'bf_client_interstate_po':'bookings.view','bf_client_interstate_po_file':'bookings.view',
    'bf_client_interstate_new':'bookings.add','bf_client_interstate_edit':'bookings.edit',
    'bf_client_national':'national.view','bf_client_national_progress':'national.view',
    'bf_client_national_weeks':'national.view','bf_client_profiles_portal':'profiles.view',
    'bf_client_site_schedule':'profiles.schedule','bf_client_site_portal':'profiles.view','bf_client_site_new':'profiles.add','bf_client_site_edit':'profiles.edit',
    'bf_pod_record':'pods.view', 'bf_pod_journey':'pods.view',
    'bf_client_pods':'pods.view','bf_client_pdf':'pods.view','bf_client_example_pod':'pods.view','bf_client_calendar':'calendar.view',
    'bf_client_invoice_pod':'invoices.view',
    'bf_client_invoice_query':'invoices.view','bf_client_invoice_query_file':'invoices.view',
    'bf_client_adhoc':'adhoc.view', 'bf_client_requests':'requests.view', 'bf_client_invoices':'invoices.view', 'bf_client_invoice_pdf':'invoices.view',
}

def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_invoice_readers (
          account_id INTEGER PRIMARY KEY REFERENCES bf_client_accounts(id),
          owner_id INTEGER NOT NULL REFERENCES bf_client_accounts(id), CHECK(account_id!=owner_id));
        CREATE TABLE IF NOT EXISTS bf_client_permissions (
          account_id INTEGER PRIMARY KEY REFERENCES bf_client_accounts(id), rights TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bf_client_named_defaults (
          name TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id));
    """)
    bind_named_default(conn)

def bind_named_default(conn):
    conn.execute("""INSERT OR IGNORE INTO bf_client_named_defaults(name,account_id)
        SELECT 'blocktexx1',id FROM bf_client_accounts WHERE username='blocktexx1'""")

def upgrade_decomm_access(conn, stamp):
    """Extend an existing BlockTexx1 policy once, preserving subsequent admin edits."""
    marker = conn.execute("""INSERT OR IGNORE INTO bf_portal_migrations(id,created_at)
        VALUES('blocktexx1-decomm-partners-v1',?)""", (stamp,))
    if marker.rowcount:
        row = conn.execute("""SELECT p.* FROM bf_client_permissions p JOIN bf_client_named_defaults n
            ON n.account_id=p.account_id WHERE n.name='blocktexx1'""").fetchone()
        if row:
            rights = set(json.loads(row['rights'])) | DECOMM_RIGHTS
            conn.execute('UPDATE bf_client_permissions SET rights=? WHERE account_id=?',
                         (json.dumps(sorted(rights)), row['account_id']))


def upgrade_schedule_access(conn,stamp):
    upgrade_named_profile_rights(conn,stamp,'blocktexx1-schedule-edit-v1',{'profiles.view','profiles.schedule'})


def upgrade_profile_edit_access(conn,stamp):
    upgrade_named_profile_rights(conn,stamp,'blocktexx1-full-profile-edit-v1',{'profiles.view','profiles.edit'})


def upgrade_named_profile_rights(conn,stamp,marker,grant):
    row = conn.execute("""SELECT n.account_id,p.rights FROM bf_client_named_defaults n
        LEFT JOIN bf_client_permissions p ON p.account_id=n.account_id WHERE n.name='blocktexx1'""").fetchone()
    if not row:
        return
    changed = conn.execute("INSERT OR IGNORE INTO bf_portal_migrations(id,created_at) VALUES(?,?)",(marker,stamp))
    if changed.rowcount and row['rights'] is not None:
        rights = set(json.loads(row['rights'])) | grant
        conn.execute('UPDATE bf_client_permissions SET rights=? WHERE account_id=?',(json.dumps(sorted(rights)),row['account_id']))


def defaults(booking_login, national_reader=False):
    rights = {'bookings.view','bookings.add','invoices.view'}
    if not booking_login:
        rights.update(('calendar.view','requests.view','pods.view'))
    if national_reader:
        rights.add('bookings.edit')
        rights.update(DECOMM_RIGHTS)
        rights.update(('pods.view','pods.all','profiles.view','profiles.add','profiles.edit','profiles.schedule','national.view'))
    return rights

def stage_invoice_reader(conn, stamp):
    """Reserve a disabled invoice-only login. Only an administrator can activate it."""
    owner=conn.execute("""SELECT n.account_id FROM bf_client_named_defaults n
        JOIN bf_client_accounts a ON a.id=n.account_id
        WHERE n.name='blocktexx1' AND a.username='blocktexx1'""").fetchone()
    if not owner:
        return
    if not conn.execute("INSERT OR IGNORE INTO bf_portal_migrations VALUES('blocktexx-invoice-reader-v1',?)",(stamp,)).rowcount:
        return
    if conn.execute("SELECT 1 FROM bf_client_accounts WHERE username='jo'").fetchone():
        return 'username already occupied, no changes'
    import secrets
    from werkzeug.security import generate_password_hash
    aid=conn.execute("""INSERT INTO bf_client_accounts(name,username,password_hash,active,created_at,updated_at,updated_by)
        VALUES('Jo · BlockTexx invoices','jo',?,0,?,?,'Portal setup')""",
        (generate_password_hash(secrets.token_urlsafe(48)),stamp,stamp)).lastrowid
    conn.execute('INSERT INTO bf_invoice_readers VALUES(?,?)',(aid,owner[0]))
    conn.execute('INSERT INTO bf_client_permissions VALUES(?,?)',(aid,json.dumps(['invoices.view'])))
    conn.execute("""INSERT INTO bf_client_access_history(account_id,action,scopes,actor,created_at)
        VALUES(?,'Invoice reader pending activation','[]','Portal setup',?)""",(aid,stamp))
    linked=conn.execute("""SELECT 1 FROM bf_invoice_contacts c JOIN bf_xero_config x ON x.tenant_id=c.tenant_id
        WHERE x.id=1 AND c.account_id=?""",(owner[0],)).fetchone()
    return 'pending activation, billing contact '+('linked' if linked else 'missing')


def reader_owner(conn,aid):
    return conn.execute("""SELECT r.owner_id,a.active FROM bf_invoice_readers r
        JOIN bf_client_accounts a ON a.id=r.owner_id WHERE r.account_id=?""",(aid,)).fetchone()


def rights_for(conn, aid):
    owner=reader_owner(conn,aid)
    if owner:
        return {'invoices.view'} if owner['active'] else set()
    row = conn.execute("""SELECT p.rights,i.account_id IS NOT NULL AS booking_login,
        n.account_id IS NOT NULL AS national_reader FROM bf_client_accounts a
        LEFT JOIN bf_client_permissions p ON p.account_id=a.id
        LEFT JOIN bf_interstate_accounts i ON i.account_id=a.id
        LEFT JOIN bf_client_named_defaults n ON n.account_id=a.id WHERE a.id=?""",(aid,)).fetchone()
    return set(json.loads(row['rights'])) if row['rights'] is not None else defaults(row['booking_login'],row['national_reader'])

def set_context(conn, account):
    g.bf_client=account
    reader=reader_owner(conn,account['id'])
    g.invoice_owner_id=reader['owner_id'] if reader else None
    g.client_site_approval = conn.execute(
        "SELECT 1 FROM bf_client_named_defaults WHERE name='blocktexx1' AND account_id=?",
        (account['id'],)).fetchone() is not None
    g.client_rights=rights_for(conn,account['id'])
    # The warehouse directory and the account's own conversations accompany any active portal access.
    if not reader and any(not right.startswith('sbtx.') for right in g.client_rights):
        g.client_rights.update(('warehouses.view','communications.view'))
    if 'requests.view' in g.client_rights or (g.client_site_approval and 'profiles.view' in g.client_rights):
        g.client_rights.add('adhoc.view')
    g.client_section = ENDPOINTS.get(request.endpoint, '').partition('.')[0]
    if request.endpoint == 'bf_client_warehouse_chat' and 'message' in request.args:
        g.client_section = 'communications'
    return g.client_rights

def revision(rights):
    return hashlib.sha256(json.dumps(sorted(rights)).encode()).hexdigest()

def can_edit_credentials(conn, aid):
    if reader_owner(conn,aid):
        return False
    # A password reset on a shared login would also grant entry to SBTX.
    return g.user['role'] == 'admin' or not (rights_for(conn, aid) & SBTX_RIGHTS)


def save_rights(conn, aid, form):
    if reader_owner(conn,aid):
        abort(403)
    rights=set(form.getlist('permission'))
    allowed={module+'.'+action for module,_,actions in MODULES for action in actions}
    if rights-allowed or form.get('pod_scope','scoped') not in ('scoped','national'):
        raise ValueError('Choose valid portal permissions.')
    if g.user['role'] != 'admin':
        if rights & SBTX_RIGHTS:
            abort(403)
        rights.update(rights_for(conn, aid) & SBTX_RIGHTS)
    rights.update(key.split('.')[0]+'.view' for key in list(rights))
    if 'pods.view' in rights and form.get('pod_scope')=='national':
        rights.add('pods.all')
    conn.execute("""INSERT INTO bf_client_permissions VALUES(?,?) ON CONFLICT(account_id)
        DO UPDATE SET rights=excluded.rights""",(aid,json.dumps(sorted(rights))))

def register_site_scope(app, db, require, render, now, actor):
    @app.route('/binflow/interstate-transfers/access/<int:aid>/sites',methods=['GET','POST'])
    @require('binflow_office')
    def bf_portal_sites(aid):
        conn=db()
        if request.method=='POST':
            conn.execute('BEGIN IMMEDIATE')
        account=conn.execute("""SELECT a.id,a.name FROM bf_client_accounts a
            JOIN bf_interstate_accounts i ON i.account_id=a.id WHERE a.id=?""",(aid,)).fetchone()
        if not account:
            abort(404)
        sites=conn.execute("""SELECT id,name,state FROM bf_locations WHERE kind='client'
            ORDER BY state,name,id""").fetchall()
        selected={row[0] for row in conn.execute('SELECT site_id FROM bf_client_site_scope WHERE account_id=?',(aid,))}
        version=revision(selected)
        if request.method=='POST':
            if request.form.get('version')!=version:
                abort(409,'Approved sites have changed. Reopen the login before saving.')
            try:
                selected={int(value) for value in request.form.getlist('site_id')}
            except ValueError:
                abort(400)
            if selected-{row['id'] for row in sites}:
                abort(400)
            conn.execute('DELETE FROM bf_client_site_scope WHERE account_id=?',(aid,))
            conn.executemany('INSERT INTO bf_client_site_scope VALUES(?,?)',[(aid,sid) for sid in selected])
            conn.execute('DELETE FROM bf_client_account_scope WHERE account_id=?',(aid,))
            conn.execute("""INSERT INTO bf_client_account_scope SELECT DISTINCT ?,l.client_id FROM bf_locations l
                JOIN bf_client_site_scope s ON s.site_id=l.id WHERE s.account_id=?""",(aid,aid))
            conn.execute('INSERT INTO bf_client_access_history(account_id,action,scopes,actor,created_at) VALUES(?,?,?,?,?)',
                         (aid,'Approved sites saved',','.join(map(str,sorted(selected))),actor(),now()))
            conn.commit()
            flash('Approved sites saved.','success')
            return redirect(url_for('bf_interstate_accounts',_anchor='login-'+str(aid)),code=303)
        return render('portal_sites',section='interstate',client=account,sites=sites,selected=selected,version=version)
