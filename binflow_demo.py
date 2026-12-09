"""Isolated per-user sample runs using the production journey and scan handlers.

Authentication, CSRF and session checks always use the real application database.
Only explicitly listed BinFlow endpoints may use a session-owned sample database.
No real stock, client, credential or payroll records are copied into it.
"""
import io
import secrets
import sqlite3
from pathlib import Path

from flask import abort, g, has_request_context, redirect, request, send_file, session, url_for
from binflow_permissions import has_binflow_access

DEMO_ENDPOINTS = frozenset({
    'bf_workday','bf_start_workday','bf_workday_vehicle','bf_finish_workday','bf_accept_overview',
    'bf_overview_state','bf_workday_break','bf_clock_state','bf_test_prestart','bf_run','bf_run_state',
    'bf_run_prestart','bf_accept_run','bf_run_action','bf_run_scan','bf_truck','bf_truck_scan',
    'bf_workday_plan_state','bf_load_list','bf_job','bf_pod_record','bf_pod_qr','bf_pod_signature','bf_pod_journey','bf_pod','bf_pod_pdf','bf_daily_pods',
    'bf_demo_labels','bf_demo_qr','bf_demo_inbound','bf_demo_docket',
})
# These routes get a distinct sample URL. Losing a session never turns that URL into a live operation.
WAREHOUSE_ENDPOINTS = frozenset({
    'bf_phone_weigh', 'bf_warehouse_scan', 'bf_bin_weigh', 'bf_weigh', 'bf_pod_materials', 'bf_pod_sign', 'bf_bales', 'bf_bale_new', 'bf_bale_source_scan',
    'bf_bale', 'bf_bale_correct', 'bf_bale_qr', 'bf_bale_label', 'bf_bale_image', 'bf_bale_transfer_new',
    'bf_bale_transfer', 'bf_bale_scan', 'bf_bale_transfer_action', 'bf_bale_note', 'bf_bale_signature',
    'bf_bale_storage_export',
})
SAMPLE_MATERIALS = ('COTTON', 'PC MIX', 'PEF', 'FLAG')
PRACTICE_LOADS = {
    'DEMO-1100-F04': ('COTTON', 100),
    'DEMO-240-F05': ('COTTON', 25),
    'DEMO-660-F06': ('PC MIX', 75),
}
SUBURBS = {
    'QLD': ('North Maclean','Logan Central','Browns Plains'),
    'NSW': ('Wetherill Park','Smithfield','Fairfield'),
    'VIC': ('Laverton','Altona','Sunshine'), 'SA': ('Wingfield','Port Adelaide','Mawson Lakes'),
    'WA': ('Welshpool','Cannington','Kewdale'), 'ACT': ('Fyshwick','Kingston','Mitchell'),
    'TAS': ('Glenorchy','Moonah','Hobart'), 'NT': ('Berrimah','Palmerston','Darwin'),
}


def install_demo_database(app, real_db, now):
    app.extensions['bf_real_db'] = real_db

    @app.before_request
    def select_driver_demo():
        sample_key = (request.view_args or {}).pop('sample_key', None)
        token = sample_key if sample_key is not None else request.args.get('demo')
        if token is None:
            return
        saved = session.get('driver_demo', {})
        warehouse = sample_key is not None and request.endpoint in WAREHOUSE_ENDPOINTS
        if (not g.user or not has_binflow_access(g.user) or (not warehouse and request.endpoint not in DEMO_ENDPOINTS) or
                not token or not token.isascii() or not secrets.compare_digest(token, saved.get('token', '')) or saved.get('uid') != g.user['id'] or
                saved.get('state') not in SUBURBS):
            abort(403, 'This sample run is not available in your session. Open Driver day and start a new sample run.')
        path = demo_path(app, token)
        if not path.is_file():
            abort(410, 'This sample run expired. Open Driver day and start a new sample run.')
        conn = sqlite3.connect(path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        from binflow_live_cycle import migrate as migrate_live_cycle
        migrate_live_cycle(conn)
        from binflow_stop_exceptions import migrate as migrate_stop_exceptions
        migrate_stop_exceptions(conn)
        from binflow_rollout_stock import migrate as migrate_rollout_stock
        migrate_rollout_stock(conn)
        from binflow_day_close import migrate as migrate_day_close
        migrate_day_close(conn)
        from binflow_rest_breaks import migrate as migrate_rest_breaks
        migrate_rest_breaks(conn)
        from binflow_reports import migrate_timings
        migrate_timings(conn)
        from binflow_bin_condition import migrate as migrate_bin_condition
        migrate_bin_condition(conn)
        from binflow_pod_records import migrate as migrate_pod_records
        migrate_pod_records(conn)
        if not conn.execute('SELECT 1 FROM bf_material_classes LIMIT 1').fetchone():
            conn.executemany("INSERT OR IGNORE INTO bf_material_classes(name,updated_at,updated_by) VALUES(?,?,'Sample run')",
                             [(name, now()) for name in SAMPLE_MATERIALS])
        if 'archived_at' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_trucks)')}:
            from binflow_driver import migrate_driver
            migrate_driver(conn)
        if 'vehicle_state' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_run_inspections)')}:
            conn.execute('ALTER TABLE bf_run_inspections ADD COLUMN vehicle_state TEXT')
        if request.endpoint == 'bf_workday':
            conn.execute("""INSERT OR IGNORE INTO bf_trucks(id,name,state,created_at)
                SELECT 2,'SAMPLE · interstate spare',CASE WHEN state='QLD' THEN 'NSW' ELSE 'QLD' END,created_at
                FROM bf_trucks WHERE id=1""")
        if request.endpoint in ('bf_pod_sign','bf_pod'):
            prepare_sample_billing(conn, now())
        conn.commit()
        g.bf_demo_db = conn
        g.bf_demo_token = token
        g.bf_demo_warehouse = warehouse
        g.bf_demo_state = saved['state']
        g.bf_demo_practice = PRACTICE_LOADS
        # Use the sample's operating state only after validating its session and endpoint.
        g.user = dict(g.user, working_state=saved['state'])
        if warehouse or request.endpoint in ('bf_demo_inbound', 'bf_demo_docket'):
            from binflow_bales import migrate_bale_scans, migrate_transfer_fields
            from binflow_supplier_profiles import migrate as migrate_suppliers
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bf_supplier_site_profiles'").fetchone():
                migrate_suppliers(conn)
            from binflow_warehouse_receipts import migrate as migrate_receipts
            migrate_receipts(conn)
            migrate_transfer_fields(conn)
            migrate_bale_scans(conn)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bf_interstate_manifests'").fetchone():
                from binflow_interstate import migrate as migrate_interstate
                migrate_interstate(conn)
            prepare_warehouse(conn, now())
            conn.commit()

    @app.url_defaults
    def preserve_driver_demo(endpoint, values):
        if has_request_context() and getattr(g, 'bf_demo_token', None) and endpoint.startswith('bf_') and endpoint!='bf_demo_start' and 'demo' not in values:
            if endpoint in WAREHOUSE_ENDPOINTS:
                values.setdefault('sample_key', g.bf_demo_token)
            else:
                values['demo'] = g.bf_demo_token

    @app.teardown_appcontext
    def close_driver_demo(error):
        conn = g.pop('bf_demo_db', None)
        if conn is not None:
            conn.close()

    return lambda: g.bf_demo_db if getattr(g, 'bf_demo_db', None) is not None else real_db()


def demo_path(app, token):
    # The token is server-generated and taken from a signed, owner-checked session.
    return Path(app.config['DATABASE']).resolve().parent / 'driver-samples' / (token + '.sqlite')


def seed_demo(source, target, user, state, stamp):
    schema = source.execute("""SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'
        ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END,name""").fetchall()
    target.executescript(';\n'.join(row['sql'] for row in schema)+';')
    target.execute('PRAGMA foreign_keys=ON')
    target.execute('''INSERT INTO users(id,role,first_name,last_name,email,username,business_role,extra_business_roles,working_state)
        VALUES(?,?,?,?,?,?,?,?,?)''', (user['id'],user['role'],user['first_name'],user['last_name'],
                                   'sample@example.invalid','sample-driver',user['business_role'],user['extra_business_roles'],state))
    places = SUBURBS[state]
    target.execute("INSERT INTO bf_locations(id,kind,name,state,address,created_at) VALUES(1,'warehouse',?,?,?,?)",
                   ('SAMPLE · '+places[0]+' depot',state,places[0]+', '+state+', Australia',stamp))
    target.execute('INSERT INTO bf_trucks(id,name,state,created_at) VALUES(1,?,?,?)', ('SAMPLE · '+state+' truck',state,stamp))
    for sid,litres,tare in ((1,1100,65000),(2,240,13000),(3,660,40000)):
        target.execute('INSERT INTO bf_sizes(id,name,litres,default_tare_g) VALUES(?,?,?,?)',(sid,f'{litres} L',litres,tare))
    for cid in (1,2):
        name = 'SAMPLE · Client '+('One' if cid==1 else 'Two')
        target.execute('INSERT INTO bf_clients(id,name,created_at) VALUES(?,?,?)',(cid,name,stamp))
        target.execute("INSERT INTO bf_locations(id,kind,client_id,name,state,address,created_at) VALUES(?,'client',?,?,?,?,?)",
                       (cid+1,cid,places[cid]+' sample stop',state,places[cid]+', '+state+', Australia',stamp))
        target.execute('''INSERT INTO bf_jobs(id,code,request_key,site_id,warehouse_id,driver_id,scheduled_date,status,
            client_name,site_name,site_address,warehouse_name,state,created_at,created_by,truck_id,scan_mode,run_order,notes)
            VALUES(?,?,?,?,1,?,?,'scheduled',?,?,?,?,?,?,?,1,1,?,?)''',
                       (cid,f'SAMPLE-POD-{cid:02d}',secrets.token_urlsafe(24),cid+1,user['id'],stamp[:10],name,
                        places[cid]+' sample stop',places[cid]+', '+state+', Australia','SAMPLE · '+places[0]+' depot',
                        state,stamp,user['id'],cid,'Sample run only. Suburb centres are used for test navigation.'))
    for bid,sid,jid,direction in ((1,1,1,'deliver'),(2,2,1,'deliver'),(3,3,2,'deliver'),
                                  (4,1,1,'collect'),(5,2,1,'collect'),(6,3,2,'collect')):
        size = target.execute('SELECT * FROM bf_sizes WHERE id=?',(sid,)).fetchone()
        code = f'DEMO-{size["litres"]}-'+('E' if direction=='deliver' else 'F')+f'{bid:02d}'
        target.execute('''INSERT INTO bf_bins(id,code,token,size_id,state,location_id,status,tare_g,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)''',(bid,code,secrets.token_urlsafe(24),sid,state,
            1 if direction=='deliver' else jid+1,'empty' if direction=='deliver' else 'full',size['default_tare_g'],stamp))
        target.execute('INSERT INTO bf_job_bins(job_id,bin_id,direction,bin_code,size_name,tare_g) VALUES(?,?,?,?,?,?)',
                       (jid,bid,direction,code,size['name'],size['default_tare_g']))
    prepare_sample_billing(target, stamp)
    target.commit()


def sample_started(app, saved):
    if not saved.get('token') or not demo_path(app, saved['token']).is_file():
        return False
    with sqlite3.connect(demo_path(app, saved['token'])) as conn:
        return conn.execute('SELECT 1 FROM bf_workdays LIMIT 1').fetchone() is not None


def prepare_sample_billing(conn, stamp):
    from binflow_pickup_pricing import migrate as migrate_rates
    from binflow_auto_invoices import migrate as migrate_invoices
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bf_pickup_rates'").fetchone():
        migrate_rates(conn)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bf_auto_drafts'").fetchone():
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bf_invoice_categories'").fetchone():
            from binflow_invoices import migrate as migrate_billing
            migrate_billing(conn)
        migrate_invoices(conn)
    from binflow_invoice_profiles import migrate as migrate_profiles
    migrate_profiles(conn)
    conn.execute("INSERT OR IGNORE INTO bf_xero_config(id) VALUES(1)")
    if conn.execute('SELECT 1 FROM bf_pickup_rates LIMIT 1').fetchone():
        return
    conn.execute("INSERT INTO bf_pickup_rates(id,units,saved_at,saved_by) VALUES(1,16000,?,'Sample run')",(stamp,))
    conn.execute("""INSERT INTO bf_client_accounts(id,username,name,password_hash,active,created_at,updated_at,updated_by)
        VALUES(1,'sample-billing','Sample textile collections','',0,?,?,'Sample run')""",(stamp,stamp))
    conn.execute('INSERT INTO bf_pod_bill_to SELECT id,1 FROM bf_clients')
    conn.execute('UPDATE bf_jobs SET pod_client_id=(SELECT client_id FROM bf_locations WHERE id=bf_jobs.site_id)')
    conn.execute('INSERT OR IGNORE INTO bf_job_pickup_rates SELECT id,1 FROM bf_jobs WHERE collected_at IS NOT NULL')


def prepare_warehouse(conn, stamp):
    conn.execute("""INSERT OR IGNORE INTO bf_supplier_site_profiles(category,group_name,customer_site,updated_at,updated_by)
        VALUES('industry-suppliers','TRANSPORT','Sample carrier',?,'Sample run')""",(stamp,))
    # The first three locations are the sample origin and its two sample client sites.
    if conn.execute('SELECT 1 FROM bf_bale_settings WHERE warehouse_id=4 AND receiving_hub=1').fetchone():
        return
    conn.execute("""INSERT OR IGNORE INTO bf_locations(id,kind,name,state,address,created_at)
        VALUES(4,'warehouse','SAMPLE · Brisbane receiving depot','QLD','Brisbane, QLD, Australia',?)""", (stamp,))
    conn.executemany("""INSERT OR IGNORE INTO bf_bale_settings(warehouse_id,target_g,receiving_hub,updated_at,updated_by)
        VALUES(?,?,?,?,'Sample run')""", [(1,200000,0,stamp),(4,None,1,stamp)])


def register_demo(app, db, access, render, now):
    for rule in list(app.url_map.iter_rules()):
        if rule.endpoint in WAREHOUSE_ENDPOINTS:
            app.add_url_rule('/training/<sample_key>' + rule.rule, endpoint=rule.endpoint,
                             view_func=app.view_functions[rule.endpoint], methods=rule.methods)

    @app.get('/binflow/driver/test-cycle')
    @access
    def bf_demo_cycle():
        if request.args.get('leave') == '1' and not session.get('testdriver_version'):
            live = app.extensions['bf_real_db']()
            live.execute('UPDATE bf_driver_resume SET in_sample=0 WHERE user_id=?',(g.user['id'],))
            live.commit()
        return render('demo_cycle', section='driver', selected_state='NSW')

    @app.post('/binflow/driver/demo')
    @access
    def bf_demo_start():
        state = request.form.get('state') or 'NSW'
        if state not in SUBURBS:
            abort(400)
        live = app.extensions['bf_real_db']()
        practice = bool(session.get('testdriver_version'))
        if practice:
            if state != 'NSW':
                abort(400)
            from binflow_testdriver import restore_run
            live.execute('BEGIN IMMEDIATE')
            restore_run(live)
        saved = session.get('driver_demo',{})
        stamp = now()
        if (request.form.get('reset')!='yes' and saved.get('uid')==g.user['id'] and (saved.get('date')==stamp[:10] or (practice and sample_started(app,saved)))
                and saved.get('state')==state and saved.get('token') and demo_path(app,saved['token']).is_file()):
            if practice:
                live.commit()
            return redirect(url_for('bf_workday',demo=saved['token']))
        token = secrets.token_hex(24)
        path = demo_path(app,token)
        path.parent.mkdir(parents=True,exist_ok=True)
        try:
            with sqlite3.connect(path) as target:
                target.row_factory = sqlite3.Row
                seed_demo(live,target,g.user,state,stamp)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        session['driver_demo'] = dict(token=token,uid=g.user['id'],state=state,date=stamp[:10])
        if practice:
            live.execute('INSERT OR REPLACE INTO bf_testdriver_run VALUES(1,?,?,?)',(token,state,stamp[:10]))
            live.commit()
        else:
            from binflow_resume import save_sample
            save_sample(live, session['driver_demo'])
        # Reset only this session's previous isolated sample. Never touch live data.
        if saved.get('uid')==g.user['id'] and saved.get('token'):
            demo_path(app,saved['token']).unlink(missing_ok=True)
        return redirect(url_for('bf_workday',demo=token))

    def require_demo():
        if not getattr(g,'bf_demo_token',None):
            abort(404)

    @app.get('/binflow/driver/demo/labels')
    @access
    def bf_demo_labels():
        require_demo()
        return render('demo_labels',section='driver',driver_mode=True,
                      sample_bins=db().execute('''SELECT b.*,s.name AS size_name,j.client_name,i.direction FROM bf_bins b
                          JOIN bf_sizes s ON s.id=b.size_id JOIN bf_job_bins i ON i.bin_id=b.id JOIN bf_jobs j ON j.id=i.job_id
                          ORDER BY b.id''').fetchall())

    @app.get('/binflow/driver/demo/qr/<int:bin_id>')
    @access
    def bf_demo_qr(bin_id):
        require_demo()
        row = db().execute('SELECT code FROM bf_bins WHERE id=?',(bin_id,)).fetchone()
        if not row:
            abort(404)
        import qrcode
        image = qrcode.make(row['code'])
        output = io.BytesIO()
        image.save(output,format='PNG'); output.seek(0)
        return send_file(output,mimetype='image/png')

    @app.get('/binflow/driver/demo/inbound')
    @access
    def bf_demo_inbound():
        require_demo()
        jobs = db().execute("""SELECT j.*, COUNT(i.id) AS expected, COUNT(i.returned_at) AS returned,
            COUNT(i.weighed_at) AS weighed FROM bf_jobs j JOIN bf_job_bins i ON i.job_id=j.id
            WHERE i.direction='collect' GROUP BY j.id ORDER BY j.id""").fetchall()
        sources = db().execute("""SELECT i.bin_code,i.material_name,i.net_g,b.status,bs.bale_id,ba.code AS bale_code,
            j.pod_signed_at,s.draft_key FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id
            JOIN bf_bins b ON b.id=i.bin_id LEFT JOIN bf_open_bale_sources s ON s.item_id=i.id
            LEFT JOIN bf_bale_sources bs ON bs.item_id=i.id
            LEFT JOIN bf_bales ba ON ba.id=bs.bale_id WHERE i.direction='collect' ORDER BY i.bin_id""").fetchall()
        transfers = db().execute('SELECT * FROM bf_bale_transfers ORDER BY id DESC').fetchall()
        bales = db().execute('SELECT * FROM bf_bales ORDER BY id').fetchall()
        return render('demo_inbound', section='driver', jobs=jobs, sources=sources, bales=bales, transfers=transfers)

    @app.get('/binflow/driver/demo/inbound/<int:job_id>')
    @access
    def bf_demo_docket(job_id):
        require_demo()
        job = db().execute('SELECT * FROM bf_jobs WHERE id=?', (job_id,)).fetchone()
        if not job:
            abort(404)
        items = db().execute("SELECT * FROM bf_job_bins WHERE direction='collect' AND job_id=? ORDER BY bin_id",
                             (job_id,)).fetchall()
        return render('demo_docket', section='driver', job=job, items=items, practice=PRACTICE_LOADS,
                      material_classes=db().execute('SELECT * FROM bf_material_classes ORDER BY name').fetchall())
