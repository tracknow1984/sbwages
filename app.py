import hashlib
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for, send_file
from PIL import Image
from company_documents import SCHEMA as COMPANY_DOCUMENT_SCHEMA, register as register_company_documents
from document_uploads import MAX_STAFF_FILES, read_document
from werkzeug.security import check_password_hash, generate_password_hash
from lunch import deduct_lunch, migrate_lunch
from owner_dashboard import owner_overview
from employee_induction import EDITION, enforce_employee_induction, needs_signature, register_induction
from employee_onboarding import enforce_onboarding, onboarding_pending, register_onboarding
from entry_recording import migrate_recording, stamp_entry, recording_details, recording_datetime
from work_weeks import WORK_WEEKS, profile_end, profile_start, saved_period
from binflow_workday import active_entry, matching_day_unlock, pending_clock_reviews
from binflow_permissions import (is_driver, is_manager, is_warehouse, has_binflow_access, can_manage_binflow, assigned_roles,
    role_fields, workspaces, current_workspace, BUSINESS_ROLES, WORKING_STATES)
from prestart_config import ASSETS, DECLARATION, TRUCK_CHECKS, checklist
from prestart_media import signature_png, photo_jpeg, truck_inspection

SCHEMA = '''
CREATE TABLE IF NOT EXISTS rent_months (
 admin_id INTEGER NOT NULL REFERENCES users(id),
 month INTEGER NOT NULL CHECK(month BETWEEN 1 AND 48),
 new_area INTEGER NOT NULL CHECK(new_area BETWEEN 0 AND 40000),
 rate_cents INTEGER NOT NULL CHECK(rate_cents BETWEEN 500 AND 4500),
 PRIMARY KEY(admin_id, month)
);
CREATE TABLE IF NOT EXISTS rent_partners (
 admin_id INTEGER NOT NULL REFERENCES users(id),
 partner INTEGER NOT NULL CHECK(partner BETWEEN 1 AND 4),
 name TEXT NOT NULL,
 share_bps INTEGER NOT NULL CHECK(share_bps BETWEEN 0 AND 10000),
 PRIMARY KEY(admin_id, partner)
);
CREATE TABLE IF NOT EXISTS rent_years (
 admin_id INTEGER NOT NULL REFERENCES users(id),
 year INTEGER NOT NULL CHECK(year BETWEEN 1 AND 4),
 area INTEGER NOT NULL CHECK(area BETWEEN 1 AND 40000),
 rate_cents INTEGER NOT NULL CHECK(rate_cents BETWEEN 500 AND 4500),
 PRIMARY KEY(admin_id, year)
);
CREATE TABLE IF NOT EXISTS licence_photos (
 user_id INTEGER NOT NULL REFERENCES users(id), side TEXT NOT NULL CHECK(side IN ('front','back')),
 data BLOB NOT NULL, uploaded_at TEXT NOT NULL, uploaded_by INTEGER NOT NULL REFERENCES users(id),
 PRIMARY KEY(user_id,side)
);
CREATE TABLE IF NOT EXISTS prestarts (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 employee_name TEXT NOT NULL, asset TEXT NOT NULL, asset_type TEXT NOT NULL,
 reading TEXT NOT NULL, reading_unit TEXT NOT NULL, checks_json TEXT NOT NULL,
 failure_count INTEGER NOT NULL, fit_for_duty TEXT NOT NULL CHECK(fit_for_duty IN ('yes','no')),
 notes TEXT NOT NULL, signature TEXT NOT NULL, declaration TEXT NOT NULL,
 submitted_at TEXT NOT NULL, submission_token TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS prestart_photos (
 prestart_id INTEGER NOT NULL REFERENCES prestarts(id), check_key TEXT NOT NULL,
 data BLOB NOT NULL, PRIMARY KEY(prestart_id,check_key)
);
CREATE INDEX IF NOT EXISTS prestarts_by_user ON prestarts(user_id,id);
CREATE INDEX IF NOT EXISTS prestarts_asset_day ON prestarts(asset,substr(submitted_at,1,10));
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','employee')),
 first_name TEXT NOT NULL, last_name TEXT NOT NULL DEFAULT '', email TEXT NOT NULL COLLATE NOCASE UNIQUE,
 mobile TEXT NOT NULL DEFAULT '', emergency_name TEXT NOT NULL DEFAULT '', emergency_email TEXT NOT NULL DEFAULT '',
 rate_cents INTEGER NOT NULL DEFAULT 0 CHECK(rate_cents >= 0), username TEXT NOT NULL COLLATE NOCASE UNIQUE,
 password_hash TEXT, status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','terminated')),
 week_ending INTEGER NOT NULL DEFAULT 6 CHECK(week_ending IN (4,6)), auth_version INTEGER NOT NULL DEFAULT 0,
 invited_at TEXT
);
CREATE TABLE IF NOT EXISTS sheets (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), week_end TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','submitted')),
 rate_cents INTEGER, total_units INTEGER, total_cents INTEGER, submitted_at TEXT,
 UNIQUE(user_id, week_end)
);
CREATE TABLE IF NOT EXISTS entries (
 user_id INTEGER NOT NULL REFERENCES users(id), work_date TEXT NOT NULL,
 sheet_id INTEGER NOT NULL REFERENCES sheets(id), units INTEGER NOT NULL CHECK(units BETWEEN 0 AND 2400),
 activity TEXT NOT NULL DEFAULT '', PRIMARY KEY(user_id,work_date)
);
CREATE TABLE IF NOT EXISTS invitations (
 token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (key TEXT PRIMARY KEY, count INTEGER NOT NULL, started INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments (
 id INTEGER PRIMARY KEY, sheet_id INTEGER NOT NULL UNIQUE REFERENCES sheets(id),
 user_id INTEGER NOT NULL REFERENCES users(id), admin_id INTEGER NOT NULL REFERENCES users(id),
 employee_name TEXT NOT NULL, employee_username TEXT NOT NULL, processed_by TEXT NOT NULL,
 week_start TEXT NOT NULL, week_end TEXT NOT NULL, total_units INTEGER NOT NULL,
 rate_cents INTEGER NOT NULL, total_cents INTEGER NOT NULL CHECK(total_cents>0),
 cash_cents INTEGER NOT NULL CHECK(cash_cents>=0), transfer_cents INTEGER NOT NULL CHECK(transfer_cents>=0),
 deduction_cents INTEGER NOT NULL DEFAULT 0 CHECK(deduction_cents>=0),
 processed_at TEXT NOT NULL, CHECK(cash_cents+transfer_cents+deduction_cents=total_cents)
);
CREATE INDEX IF NOT EXISTS payments_by_user ON payments(user_id,processed_at);
CREATE TABLE IF NOT EXISTS staff_notices (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 admin_id INTEGER NOT NULL REFERENCES users(id), title TEXT NOT NULL,
 body TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('normal','urgent')),
 sent_at TEXT NOT NULL, read_at TEXT
);
CREATE INDEX IF NOT EXISTS notices_by_user ON staff_notices(user_id,read_at,id);
CREATE TABLE IF NOT EXISTS documents (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), title TEXT NOT NULL,
 filename TEXT NOT NULL, mime_type TEXT NOT NULL, data BLOB NOT NULL,
 uploaded_at TEXT NOT NULL, archived_at TEXT, archived_by INTEGER REFERENCES users(id),
 viewed_at TEXT, viewed_by INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS staff_document_batches (
 user_id INTEGER NOT NULL REFERENCES users(id), uploaded_by INTEGER NOT NULL REFERENCES users(id),
 request_key TEXT NOT NULL, PRIMARY KEY(user_id,uploaded_by,request_key)
);
CREATE TABLE IF NOT EXISTS document_emails (
 id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
 admin_id INTEGER NOT NULL REFERENCES users(id), recipient TEXT NOT NULL, sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS leave_requests (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 start_date TEXT NOT NULL, end_date TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
 requested_at TEXT NOT NULL, decided_at TEXT, decided_by INTEGER REFERENCES users(id),
 admin_notes TEXT NOT NULL DEFAULT '', CHECK(end_date >= start_date)
);
CREATE INDEX IF NOT EXISTS leave_by_user_dates ON leave_requests(user_id,start_date,end_date);
CREATE TABLE IF NOT EXISTS entry_audit (
 id INTEGER PRIMARY KEY, admin_id INTEGER NOT NULL REFERENCES users(id),
 user_id INTEGER NOT NULL REFERENCES users(id), work_date TEXT NOT NULL,
 action TEXT NOT NULL, reason TEXT NOT NULL, before_json TEXT NOT NULL, changed_at TEXT NOT NULL
);
'''


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get('SECRET_KEY'), DATABASE=os.environ.get('DATABASE_PATH', 'data/sbwages.db'),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', 'true').lower() == 'true',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12), MAX_CONTENT_LENGTH=6 * 1024 * 1024, DOCUMENT_MAX_BYTES=5 * 1024 * 1024,
        RENTALS_EMBED_ENABLED=os.environ.get('RENTALS_EMBED_ENABLED', '').lower() == 'true',
        APP_URL=os.environ.get('APP_URL', '').rstrip('/'),
        ADMIN_USERNAME=os.environ.get('ADMIN_USERNAME', 'admin'), ADMIN_EMAIL=os.environ.get('ADMIN_EMAIL', ''),
        ADMIN_PASSWORD=os.environ.get('ADMIN_PASSWORD', ''),
        BINFLOW_TESTDRIVER_HASH=os.environ.get('BINFLOW_TESTDRIVER_HASH', ''),
        SMTP_HOST=os.environ.get('SMTP_HOST', ''), SMTP_PORT=int(os.environ.get('SMTP_PORT', '587')),
        SMTP_USERNAME=os.environ.get('SMTP_USERNAME', ''), SMTP_PASSWORD=os.environ.get('SMTP_PASSWORD', ''),
        SMTP_FROM=os.environ.get('SMTP_FROM', ''), SMTP_SSL=os.environ.get('SMTP_SSL', 'false').lower() == 'true',
    )
    if test_config:
        app.config.update(test_config)
    if not app.config['SECRET_KEY'] or len(app.config['SECRET_KEY']) < 32:
        raise RuntimeError('Set SECRET_KEY to a random value of at least 32 characters.')
    Path(app.config['DATABASE']).parent.mkdir(parents=True, exist_ok=True)

    def db():
        if 'db' not in g:
            g.db = sqlite3.connect(app.config['DATABASE'], timeout=15)
            g.db.row_factory = sqlite3.Row
            g.db.execute('PRAGMA foreign_keys=ON')
            g.db.execute('PRAGMA journal_mode=WAL')
        return g.db

    @app.teardown_appcontext
    def close_db(error):
        conn = g.pop('db', None)
        if conn:
            conn.close()

    with app.app_context():
        db().executescript(SCHEMA + COMPANY_DOCUMENT_SCHEMA)
        # Additive migration: keep every existing timesheet and password intact.
        db().execute('BEGIN IMMEDIATE')
        # Widen the saved rental-rate range while preserving existing yearly scenarios.
        rent_definition = db().execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='rent_years'").fetchone()[0]
        if 'BETWEEN 1500 AND 4500' in rent_definition:
            definition = SCHEMA.split('CREATE TABLE IF NOT EXISTS rent_years (', 1)[1].split(');', 1)[0]
            db().execute('CREATE TABLE rent_years_new (' + definition + ')')
            db().execute('INSERT INTO rent_years_new SELECT admin_id,year,area,rate_cents FROM rent_years')
            db().execute('DROP TABLE rent_years')
            db().execute('ALTER TABLE rent_years_new RENAME TO rent_years')
        # Retain the obsolete week_ending field for compatibility. Profiles use work_week.
        db().execute('UPDATE users SET week_ending=6 WHERE week_ending<>6')
        if 'work_week' not in {row['name'] for row in db().execute('PRAGMA table_info(users)')}:
            db().execute("ALTER TABLE users ADD COLUMN work_week TEXT NOT NULL DEFAULT 'mon_sun' CHECK(work_week IN ('mon_sun','mon_fri','fri_next_sat'))")
        sheet_columns = {row['name'] for row in db().execute('PRAGMA table_info(sheets)')}
        if 'work_week' not in sheet_columns:
            db().execute("ALTER TABLE sheets ADD COLUMN work_week TEXT CHECK(work_week IN ('mon_sun','mon_fri','fri_next_sat'))")
        if 'week_start' not in sheet_columns:
            db().execute('ALTER TABLE sheets ADD COLUMN week_start TEXT')
        # Snapshot old date ranges once; profile changes never reshape existing sheets.
        db().execute("UPDATE sheets SET week_start=date(week_end,'-6 days') WHERE week_start IS NULL")
        # Rebuild the old payment constraint atomically; historical deductions default to zero.
        if 'deduction_cents' not in {row['name'] for row in db().execute('PRAGMA table_info(payments)')}:
            definition = SCHEMA.split('CREATE TABLE IF NOT EXISTS payments (',1)[1].split(');',1)[0]
            db().execute('CREATE TABLE payments_new (' + definition + ')')
            columns = ','.join(row['name'] for row in db().execute('PRAGMA table_info(payments)'))
            db().execute('INSERT INTO payments_new (' + columns + ') SELECT ' + columns + ' FROM payments')
            db().execute('DROP TABLE payments')
            db().execute('ALTER TABLE payments_new RENAME TO payments')
            db().execute('CREATE INDEX payments_by_user ON payments(user_id,processed_at)')
        user_columns = {row['name'] for row in db().execute('PRAGMA table_info(users)')}
        if 'business_role' not in user_columns:
            db().execute("ALTER TABLE users ADD COLUMN business_role TEXT NOT NULL DEFAULT '' CHECK(business_role IN ('','driver','labour','manager','contractor'))")
            # Preserve the existing driver designation, but never guess a working state.
            if db().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bf_access'").fetchone():
                db().execute("UPDATE users SET business_role='driver' WHERE role='employee' AND id IN (SELECT user_id FROM bf_access)")
        if 'extra_business_roles' not in user_columns:
            db().execute("ALTER TABLE users ADD COLUMN extra_business_roles TEXT NOT NULL DEFAULT ''")
        if 'working_state' not in user_columns:
            db().execute("ALTER TABLE users ADD COLUMN working_state TEXT NOT NULL DEFAULT '' CHECK(working_state IN ('','QLD','NSW','VIC','SA','WA','ACT'))")
        if 'emergency_phone' not in user_columns:
            db().execute("ALTER TABLE users ADD COLUMN emergency_phone TEXT NOT NULL DEFAULT ''")
        for name in ('licence_number', 'licence_state', 'licence_expiry', 'licence_class'):
            if name not in user_columns:
                db().execute(f"ALTER TABLE users ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        if 'archived_at' not in {row['name'] for row in db().execute('PRAGMA table_info(staff_notices)')}:
            db().execute('ALTER TABLE staff_notices ADD COLUMN archived_at TEXT')
        if 'archived_at' not in {row['name'] for row in db().execute('PRAGMA table_info(leave_requests)')}:
            db().execute('ALTER TABLE leave_requests ADD COLUMN archived_at TEXT')
        if 'archived_at' not in {row['name'] for row in db().execute('PRAGMA table_info(sheets)')}:
            db().execute('ALTER TABLE sheets ADD COLUMN archived_at TEXT')
        if 'signature_image' not in {row['name'] for row in db().execute('PRAGMA table_info(prestarts)')}:
            db().execute('ALTER TABLE prestarts ADD COLUMN signature_image BLOB')
        columns = {row['name'] for row in db().execute('PRAGMA table_info(entries)')}
        for name, definition in [('start_time', 'TEXT'), ('finish_time', 'TEXT'),
                                 ('committed_at', 'TEXT')]:
            if name not in columns:
                db().execute(f'ALTER TABLE entries ADD COLUMN {name} {definition}')
        db().execute("UPDATE entries SET committed_at=COALESCE((SELECT submitted_at FROM sheets WHERE id=entries.sheet_id), 'Previously submitted') WHERE committed_at IS NULL AND sheet_id IN (SELECT id FROM sheets WHERE status='submitted')")
        migrate_lunch(db())
        migrate_recording(db())
        db().commit()
        if not db().execute("SELECT id FROM users WHERE role='admin'").fetchone():
            pw = app.config['ADMIN_PASSWORD']
            email = app.config['ADMIN_EMAIL']
            if len(pw) < 12 or not valid_email(email):
                raise RuntimeError('First launch requires ADMIN_EMAIL and ADMIN_PASSWORD (at least 12 characters).')
            db().execute("INSERT INTO users(role,first_name,email,username,password_hash) VALUES('admin','SB Empire',?,?,?)",
                         (email, app.config['ADMIN_USERNAME'], generate_password_hash(pw)))
            db().commit()

    def today():
        return datetime.now(ZoneInfo('Australia/Brisbane')).date()

    def csrf_token():
        if 'csrf' not in session:
            session['csrf'] = secrets.token_urlsafe(32)
        return session['csrf']

    @app.before_request
    def protect():
        if request.endpoint == 'install_induction_edition':
            request.max_content_length = 2 * 1024 * 1024
        elif request.endpoint == 'import_blocktexx_weights':
            request.max_content_length = 6 * 1024 * 1024
        elif request.endpoint in ('save_blocktexx', 'validate_blocktexx', 'preview_blocktexx_capacity'):
            request.max_content_length = 4 * 1024 * 1024
        elif request.endpoint == 'save_public_blocktexx_questions':
            request.max_content_length = 512 * 1024
        elif request.endpoint=='bf_delivery_photos':
            request.max_content_length = 12 * 1024 * 1024
        elif request.endpoint in ('bf_job_action',):
            request.max_content_length = 8 * 1024 * 1024
        elif request.endpoint == 'tx_handling':
            request.max_content_length = 6 * 1024 * 1024
        elif request.endpoint in ('employee_prestart', 'bf_run_prestart'):
            request.max_content_length = 32 * 1024 * 1024
        elif request.endpoint in ('upload_staff_documents', 'upload_company_documents', 'fleet_save', 'fleet_history'):
            request.max_content_length = MAX_STAFF_FILES * app.config['DOCUMENT_MAX_BYTES'] + 128 * 1024
        elif request.endpoint == 'upload_licence_photos':
            request.max_content_length = 12 * 1024 * 1024
        elif request.endpoint in ('employee_onboarding_upload', 'admin_onboarding_documents'):
            request.max_content_length = app.config['DOCUMENT_MAX_BYTES'] + 128 * 1024
        elif request.endpoint not in ('employee_documents','bf_client_interstate_po','bf_interstate_po',
                                      'sbtx.po','sbtx_client.po'):
            request.max_content_length = 128 * 1024
        g.user = None
        if not app.testing and ((request.endpoint or '').startswith(('bf_demo_', 'bf_live_'))
                or request.endpoint in ('bf_testdriver_entry','bf_testdriver_login','staff_binflow_retest')
                or request.path.startswith('/training/')
                or (request.path.startswith('/binflow/') and request.args.get('demo'))):
            abort(410, 'Test runs have been retired. Use the live BinFlow workspace.')
        if session.get('uid'):
            user = db().execute('SELECT * FROM users WHERE id=?', (session['uid'],)).fetchone()
            if user and user['status'] == 'active' and user['auth_version'] == session.get('version'):
                modes = workspaces(user)
                selected = session.get('binflow_workspace')
                g.user = dict(user, binflow_workspace=selected if selected in modes else next(iter(modes), None))
            else:
                session.clear()
        if not g.user and not session.get('testdriver_version') and request.endpoint not in ('bf_lunch_worker','bf_testdriver_login') and (request.path.startswith(('/binflow/driver/', '/training/')) or
                           request.args.get('demo') and request.path.startswith('/binflow/')):
            # Never replay an expired scan or restore a training token supplied by a URL.
            if request.method=='GET' and request.endpoint=='bf_demo_cycle':
                session['binflow_next'] = url_for('bf_demo_cycle')
            else:
                session.pop('binflow_next', None)
            login_url = url_for('login', audience='employee', resume=1)
            if request.accept_mimetypes.best == 'application/json':
                return {'ok': False, 'login_url': login_url, 'message': 'Sign in to resume your run.'}, 401
            return redirect(login_url)
        if request.method == 'POST':
            if not secrets.compare_digest(session.get('csrf', ''), request.form.get('csrf', '')) or not session.get('csrf'):
                abort(400, 'Your form expired. Refresh the page and try again.')
        if session.get('testdriver_version'):
            from binflow_testdriver import guard
            return guard(app, db)
        if g.user and session.get('live_test_driver'):
            from binflow_live_cycle import guard
            from binflow_testdriver import credential_version
            g.live_cycle = db().execute('SELECT * FROM bf_live_cycle WHERE driver_id=?',(g.user['id'],)).fetchone()
            if not g.live_cycle or credential_version(app) != session.get('live_test_driver'):
                session.clear()
                return redirect(url_for('login',audience='employee'))
            guard(db(),g.live_cycle)
            return None
        onboarding_response = enforce_onboarding(db)
        if onboarding_response is not None:
            return onboarding_response
        return enforce_employee_induction(db)

    @app.after_request
    def headers(response):
        if response.status_code == 200 and request.method == 'GET' and request.path == session.get('driver_requested_page'):
            session.pop('driver_requested_page')
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
        if request.endpoint in ("employee_induction", "employee_onboarding"):
            response.headers["Content-Security-Policy"] += "; frame-src https://www.youtube-nocookie.com"
        if request.endpoint in ('bf_dashboard','admin_dashboard'):
            # The fleet overview remains available when Google tile access is unavailable.
            response.headers['Content-Security-Policy'] = response.headers['Content-Security-Policy'].replace(
                "img-src 'self' data:", "img-src 'self' data: https://tile.openstreetmap.org")
        if request.endpoint in ('bf_client_warehouses','bf_dashboard','admin_dashboard'):
            response.headers['Content-Security-Policy'] += "; frame-src 'self' https://maps.google.com https://www.google.com"
        if request.endpoint in ('bf_client_interstate_new','bf_client_interstate_edit','bf_interstate_new','bf_interstate_edit',
                                'sbtx.new_job','sbtx.edit','sbtx_client.new_job','sbtx_client.edit'):
            response.headers['Content-Security-Policy'] += "; connect-src 'self' https://photon.komoot.io"
        if request.endpoint in ('document_file', 'company_document_file'):
            response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'; frame-ancestors 'self'"
            response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        elif (request.endpoint in ('bf_interstate_po_file','bf_client_interstate_po_file','sbtx.po_file','sbtx_client.po_file','fleet_file',
                                  'bf_interstate_pod_pdf','bf_client_interstate_pod_pdf','sbtx.pod_pdf','sbtx_client.pod_pdf',
                                  'bf_invoice_pod_preview','bf_invoice_document')
              and response.headers.get('Content-Disposition','').startswith('inline;')):
            # Only authenticated inline files can be embedded by a same-origin page.
            response.headers['Content-Security-Policy'] = "default-src 'none'; object-src 'self'; img-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        elif request.endpoint in ('view_document', 'admin_document_folder', 'fleet_asset'):
            response.headers['Content-Security-Policy'] += "; frame-src 'self'"
        elif request.endpoint == 'admin_rentals':
            response.headers['Content-Security-Policy'] += "; frame-src https://sb-empire-portal.onrender.com"
        if app.config['SESSION_COOKIE_SECURE']:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return response

    def require(role):
        def decorator(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                if not g.user:
                    if role == 'binflow_office' and (request.endpoint or '').startswith('bf_'):
                        if request.method == 'GET':
                            session['binflow_next'] = request.path
                        return redirect(url_for('bf_signin'))
                    if request.endpoint == 'employee_induction':
                        return redirect(url_for('login', audience=role, handbook=1))
                    return redirect(url_for('login', audience='admin' if role == 'binflow_office' else role))
                if role == 'binflow_office':
                    if not can_manage_binflow(g.user):
                        abort(403)
                elif g.user['role'] != role:
                    abort(403)
                return fn(*args, **kwargs)
            return wrapped
        return decorator

    def staff(user_id):
        row = db().execute("SELECT * FROM users WHERE id=? AND role='employee'", (user_id,)).fetchone()
        if not row:
            abort(404)
        return row

    def money(cents):
        return f'${cents / 100:,.2f}'

    def hours(units):
        return f'{units / 100:g}'

    def amount(units, cents):
        return int((Decimal(units) * cents / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

    app.jinja_env.filters.update(money=money, hours=hours, display_date=display_date, display_datetime=display_datetime,
                                recording_datetime=recording_datetime)
    from driver_navigation import driver_navigation
    app.jinja_env.globals['driver_navigation'] = driver_navigation
    app.context_processor(lambda: dict(csrf_token=csrf_token, current_user=g.user, today=today(), mail_ready=mail_ready(), work_weeks=WORK_WEEKS,
                                       business_roles=BUSINESS_ROLES, working_states=WORKING_STATES, assigned_roles=assigned_roles,
                                       binflow_office=can_manage_binflow(g.user), staff_workspaces=workspaces(g.user), active_workspace=current_workspace(g.user)))

    def mail_ready():
        return bool(app.config['SMTP_HOST'] and app.config['SMTP_FROM'] and app.config['APP_URL'].startswith('https://'))

    def limited(key):
        now = int(time.time())
        row = db().execute('SELECT * FROM login_attempts WHERE key=?', (key,)).fetchone()
        if row and now - row['started'] < 900 and row['count'] >= 10:
            return True
        db().execute('INSERT INTO login_attempts(key,count,started) VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET count=CASE WHEN started<? THEN 1 ELSE count+1 END, started=CASE WHEN started<? THEN excluded.started ELSE started END', (key, now, now - 900, now - 900))
        db().execute('DELETE FROM login_attempts WHERE started<?', (now - 86400,))
        db().commit()
        return False

    @app.get('/health')
    def health():
        db().execute('SELECT 1')
        return {'status': 'ok', 'revision': os.environ.get('RENDER_GIT_COMMIT', '')}

    @app.get('/')
    def index():
        if g.user:
            if 'driver' in workspaces(g.user):
                return redirect(url_for('employee_dashboard'))
            if is_warehouse(g.user):
                return redirect(url_for('bf_bales'))
            if is_manager(g.user) and has_binflow_access(g.user):
                return redirect(url_for('bf_dashboard'))
            return redirect(url_for('admin_dashboard' if g.user['role'] == 'admin' else 'employee_dashboard'))
        return redirect(url_for('login', audience='employee'))

    @app.post('/binflow/workspace')
    @require('employee')
    def bf_switch_workspace():
        mode = request.form.get('workspace')
        if mode not in workspaces(g.user):
            abort(403)
        session['binflow_workspace'] = mode
        if mode == 'warehouse':
            task = request.form.get('task')
            if task in ('weigh','sign'):
                return redirect(url_for('bf_phone_weigh',job=request.form.get('job',type=int),sign=1 if task=='sign' else None))
            if task == 'receive':
                return redirect(url_for('bf_receipts'))
            if task == 'bale':
                return redirect(url_for('bf_bale_new', receipt=request.form.get('receipt', type=int),
                                        warehouse=request.form.get('warehouse', type=int)))
        if mode == 'warehouse' and 'warehouse' not in assigned_roles(g.user):
            return redirect(url_for('bf_daily_pods', _anchor='pending-weigh-ins'))
        return redirect(url_for({'manager':'bf_dashboard','driver':'bf_resume','warehouse':'bf_bales'}[mode]))

    @app.get('/binflow/testdriver/login')
    def bf_testdriver_entry():
        return redirect(url_for('login',audience='employee',driver_test=1))

    @app.route('/binflow/driver/practice-login', methods=['GET', 'POST'])
    def bf_testdriver_login():
        from binflow_testdriver import credential_version, restore_run
        if request.method == 'POST':
            version = credential_version(app)
            if limited('practice-login:' + (request.remote_addr or 'unknown')):
                flash('Too many attempts. Try again in 15 minutes.', 'error')
                return render_template('login.html', audience='practice'), 429
            if (version and request.form.get('username','').lower().strip() == 'testdriver'
                    and check_password_hash(app.config['BINFLOW_TESTDRIVER_HASH'], request.form.get('password',''))):
                session.clear()
                session.update(testdriver_version=version)
                session.permanent = True
                restore_run(db())
                return redirect(url_for('bf_demo_cycle'))
            flash('The test driver sign-in details were not recognised.', 'error')
        return render_template('login.html', audience='practice')

    @app.route('/<audience>/login', methods=['GET', 'POST'])
    def login(audience):
        if audience not in ('employee', 'admin'):
            abort(404)
        if request.method == 'POST':
            username = request.form.get('username', '').strip().lower()[:100]
            key = hashlib.sha256(f'login:{audience}:{username}'.encode()).hexdigest()
            ipkey = hashlib.sha256(f'ip:{request.remote_addr}'.encode()).hexdigest()
            if limited(key) or limited(ipkey):
                flash('Too many sign-in attempts. Please try again in 15 minutes.', 'error')
                return render_template('login.html', audience=audience), 429
            user = db().execute('SELECT * FROM users WHERE username=? AND role=?', (username, audience)).fetchone()
            # Perform a password hash check even for unknown users.
            hashed = user['password_hash'] if user and user['password_hash'] else app.config['DUMMY_HASH']
            matched = check_password_hash(hashed, request.form.get('password', ''))
            if user and matched and user['status'] == 'active':
                binflow_next = session.get('binflow_next', '')
                from binflow_driver_board import presence
                presence(db(),g.user,logout=True)
                session.clear()
                session.update(uid=user['id'], version=user['auth_version'])
                presence(db(),user)
                session.permanent = True
                db().execute('DELETE FROM login_attempts WHERE key IN (?,?)', (key, ipkey))
                db().commit()
                from binflow_resume import staff_landing
                requested = binflow_next if binflow_next.startswith('/binflow/') or binflow_next == '/admin/bin-management' else None
                destination = staff_landing(db(), user, requested)
                if audience == 'admin' and request.args.get('area') == 'sbtx':
                    destination = url_for('sbtx.calendar')
                if user['role'] == 'employee' and onboarding_pending(db(), user['id']):
                    return redirect(url_for('employee_onboarding'))
                if user['role'] == 'employee' and needs_signature(db(), user['id']):
                    session['induction_return'] = destination
                    return redirect(url_for('employee_induction'))
                if user['role'] == 'employee' and request.args.get('handbook') == '1':
                    return redirect(url_for('employee_induction'))
                return redirect(destination)
            if audience=='employee' and username=='testdriver':
                from binflow_live_cycle import authenticate
                from binflow_testdriver import credential_version
                from binflow import now
                live_driver=authenticate(db(),app,username,request.form.get('password',''),now())
                if live_driver:
                    session.clear()
                    session.update(uid=live_driver['id'],version=live_driver['auth_version'],live_test_driver=credential_version(app))
                    session.permanent=True
                    db().execute('DELETE FROM login_attempts WHERE key IN (?,?)',(key,ipkey))
                    db().commit()
                    return redirect(url_for('employee_dashboard'))
            flash('Username or password is incorrect, or your account is inactive.', 'error')
        return render_template('login.html', audience=audience)

    app.config['DUMMY_HASH'] = generate_password_hash(secrets.token_urlsafe(32))

    @app.post('/logout')
    def logout():
        from binflow_driver_board import presence
        presence(db(),g.user,logout=True)
        db().commit()
        session.clear()
        return redirect(url_for('index'))

    def parse_staff_assignment():
        roles = set(request.form.getlist('business_role'))
        state = request.form.get('working_state','').strip()
        if not roles or not roles.issubset(BUSINESS_ROLES) or state not in WORKING_STATES:
            raise ValueError('Choose a business role and working state for this employee.')
        return dict(role_fields(roles), working_state=state)

    def parse_details(admin=False):
        fields = ['first_name', 'last_name', 'email', 'mobile', 'emergency_name', 'emergency_email']
        values = {k: request.form.get(k, '').strip() for k in fields}
        if any(len(v) > 200 for v in values.values()):
            raise ValueError('Please keep each contact field under 200 characters.')
        if not all(values[k] for k in fields):
            raise ValueError('Please complete all staff contact fields.')
        if not valid_email(values['email']) or not valid_email(values['emergency_email']):
            raise ValueError('Enter valid contact and emergency contact email addresses.')
        if 'emergency_phone' in request.form:
            phone = request.form.get('emergency_phone', '').strip()
            if len(phone) > 40 or (phone and (not re.fullmatch(r'[+0-9(). \-]+', phone) or not 7 <= sum(c.isdigit() for c in phone) <= 15)):
                raise ValueError('Enter a valid emergency contact phone number, including area code where needed.')
            values['emergency_phone'] = phone
        # Optional fields: omitted keys preserve records from older forms.
        for field in ('licence_number', 'licence_state', 'licence_expiry', 'licence_class'):
            if field in request.form:
                values[field] = request.form.get(field, '').strip()
        if len(values.get('licence_class', '')) > 40:
            raise ValueError('Licence class must be 40 characters or fewer.')
        if len(values.get('licence_number', '')) > 80:
            raise ValueError('Licence number must be 80 characters or fewer.')
        if values.get('licence_state', '') not in ('', 'ACT', 'NSW', 'NT', 'QLD', 'SA', 'TAS', 'VIC', 'WA'):
            raise ValueError('Choose a valid licence state or territory.')
        expiry = values.get('licence_expiry', '')
        if expiry:
            try:
                values['licence_expiry'] = parse_calendar_date(expiry).isoformat()
            except ValueError:
                raise ValueError('Enter a valid licence expiry date.')
        if admin:
            if 'business_role' in request.form or 'working_state' in request.form:
                values.update(parse_staff_assignment())
            values['username'] = request.form.get('username', '').strip().lower()
            if not re.fullmatch(r'[a-z0-9._@+-]{3,80}', values['username']):
                raise ValueError('Username must be 3–80 letters, numbers, or . _ @ + - characters.')
            values['rate_cents'] = decimal_units(request.form.get('hourly_rate', ''), 'Hourly rate', 100000)
            values['status'] = request.form.get('status')
            if values['status'] not in ('active', 'terminated'):
                raise ValueError('Choose active or terminated.')
            values['week_ending'] = 6
            if 'work_week' in request.form:
                values['work_week'] = request.form['work_week']
                if values['work_week'] not in WORK_WEEKS:
                    raise ValueError('Choose a valid timesheet work week.')
        return values

    @app.get('/admin/staff')
    @require('admin')
    def admin_staff():
        archived = request.args.get('archived') == '1'
        status = 'terminated' if archived else 'active'
        counts = dict(db().execute("SELECT status,COUNT(*) FROM users WHERE role='employee' GROUP BY status"))
        people = db().execute("""SELECT u.*,s.id AS induction_id,s.signed_at AS induction_signed_at,
            (SELECT p.side FROM licence_photos p WHERE p.user_id=u.id
             ORDER BY (p.side='front') DESC LIMIT 1) AS licence_preview_side
            FROM users u LEFT JOIN handbook_signatures s ON s.user_id=u.id AND s.version=?
            WHERE u.role='employee' AND u.status=? ORDER BY u.first_name,u.last_name,u.id""", (EDITION, status)).fetchall()
        return render_template('staff.html', people=people, counts=counts, archived=archived, tab='staff')

    @app.post('/admin/staff/<int:user_id>/archive')
    @require('admin')
    def archive_staff(user_id):
        action = request.form.get('action')
        if action not in ('archive', 'restore'):
            abort(400, 'Choose Archive or Restore.')
        target = 'terminated' if action == 'archive' else 'active'
        with db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            person = staff(user_id)
            if person['status'] != target:
                if request.form.get('version', type=int) != person['auth_version']:
                    abort(409, 'This staff record changed. Refresh the staff list and try again.')
                conn.execute('UPDATE users SET status=?,auth_version=auth_version+1 WHERE id=?', (target, user_id))
                conn.execute('DELETE FROM invitations WHERE user_id=?', (user_id,))
        outcome = 'archived' if action == 'archive' else 'restored to active staff'
        flash(f"{person['first_name']} {person['last_name']} {outcome}.", 'success')
        return redirect(url_for('admin_staff', archived=1 if action == 'restore' else None), code=303)

    from binflow_staff_retest import register as register_staff_retest
    register_staff_retest(app, db, require, today)

    @app.route('/admin/staff/new', methods=['GET', 'POST'])
    @require('admin')
    def add_staff():
        return edit_staff(None)

    @app.route('/admin/staff/<int:user_id>/edit', methods=['GET', 'POST'])
    @require('admin')
    def edit_staff(user_id):
        person = staff(user_id) if user_id else None
        assignment_only = bool(person and request.form.get('action') == 'save_assignment')
        if request.method == 'POST':
            try:
                values = parse_staff_assignment() if assignment_only else parse_details(admin=True)
                password = '' if assignment_only else request.form.get('password', '')
                if password and len(password) < 12:
                    raise ValueError('Passwords must have at least 12 characters.')
                db().execute('BEGIN IMMEDIATE')
                if person:
                    person = staff(user_id)
                    if 'access_version' in request.form and request.form.get('access_version', type=int) != person['auth_version']:
                        abort(409, 'Staff access changed. Reopen the profile before saving.')
                    profile_changed = any(key in values and values[key] != person[key] for key in ('business_role', 'extra_business_roles', 'working_state'))
                    active_day = db().execute('''SELECT d.*,t.state AS truck_state FROM bf_workdays d
                        LEFT JOIN bf_trucks t ON t.id=d.truck_id WHERE d.user_id=? AND d.finished_at IS NULL''', (user_id,)).fetchone() if profile_changed else None
                    if active_day:
                        # Legacy drivers may have started a day before working states were introduced.
                        # Assigning their existing state must not leave them locked out of finishing it.
                        initial_state = (not person['working_state'] and
                            person['business_role'] in ('driver', 'contractor') and
                            assigned_roles(values) == assigned_roles(person) and
                            active_day['state'] in ('', values['working_state']) and
                            (not active_day['truck_id'] or active_day['truck_state'] == values['working_state']))
                        if not initial_state:
                            raise ValueError('Finish or reconcile this employee’s active driver day before changing their role or working state.')
                        if not active_day['state']:
                            db().execute('UPDATE bf_workdays SET state=? WHERE id=?', (values['working_state'], active_day['id']))
                        from binflow_workday import workday_event
                        workday_event(db(),active_day['id'],g.user['id'],'Working state allocated',
                            datetime.now(ZoneInfo('Australia/Brisbane')).isoformat(),values['working_state'])
                    db().execute('UPDATE users SET ' + ','.join(f'{k}=?' for k in values) + ' WHERE id=?', (*values.values(), user_id))
                    if profile_changed or person['status'] != values.get('status',person['status']) or person['username'] != values.get('username',person['username']):
                        db().execute('UPDATE users SET auth_version=auth_version+1 WHERE id=?', (user_id,))
                else:
                    cursor = db().execute("INSERT INTO users(role," + ','.join(values) + ") VALUES('employee'," + ','.join('?' for _ in values) + ')', tuple(values.values()))
                    user_id = cursor.lastrowid
                if password:
                    db().execute('UPDATE users SET password_hash=?,auth_version=auth_version+1 WHERE id=?', (generate_password_hash(password), user_id))
                if password or (person and (person['email'] != values.get('email',person['email']) or person['status'] != values.get('status',person['status']))):
                    db().execute('DELETE FROM invitations WHERE user_id=?', (user_id,))
                db().commit()
                flash('Role and working state saved.' if assignment_only else 'Staff details saved.', 'success')
                return redirect(url_for('edit_staff',user_id=user_id) if assignment_only else
                                url_for('admin_staff', archived=1 if values['status']=='terminated' else None))
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                flash(str(error) if isinstance(error, ValueError) else 'That username or email is already in use.', 'error')
                person = dict(person or {})
                if not assignment_only:
                    person.update(request.form)
                if assignment_only or 'working_state' in request.form or 'business_role' in request.form:
                    person.update(role_fields(request.form.getlist('business_role')), working_state=request.form.get('working_state',''))
        return render_template('staff_form.html', person=person, editing=bool(user_id), tab='staff',
                               licence_user_id=user_id, licence_photos=licence_photo_rows(user_id),
                               documents=document_rows(user_id=user_id) if user_id else [],
                               upload_key=secrets.token_urlsafe(24), max_staff_files=MAX_STAFF_FILES)

    @app.post('/admin/staff/<int:user_id>/invite')
    @require('admin')
    def invite(user_id):
        person = staff(user_id)
        if person['status'] != 'active':
            flash('Only active employees can be invited.', 'error')
            return redirect(url_for('admin_staff'))
        if not mail_ready():
            flash('Email is not connected yet. Configure the email settings listed on the Settings tab.', 'error')
            return redirect(url_for('admin_settings'))
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        link = app.config['APP_URL'] + url_for('activate', token=token)
        msg = EmailMessage()
        msg['Subject'] = 'Your SB EMPIRE employee account'
        msg['From'] = app.config['SMTP_FROM']
        msg['To'] = person['email']
        msg.set_content(f"Hi {person['first_name']},\n\nYour SB EMPIRE employee account is ready.\nUsername: {person['username']}\nEmail: {person['email']}\n\nSet your password using this single-use link (expires in 48 hours):\n{link}\n\nEmployee login: {app.config['APP_URL']}/employee/login\n\nYou can update your contact details, record daily hours and activities, and submit your weekly timesheet to admin.\n\nSB EMPIRE")
        issued = db().execute('''INSERT INTO invitations(token_hash,user_id,expires_at)
            SELECT ?,id,? FROM users WHERE id=? AND status='active' AND auth_version=?''',
            (digest, int(time.time()) + 48 * 3600, user_id, person['auth_version']))
        if not issued.rowcount:
            db().rollback()
            abort(409, 'Staff access changed. Reopen the staff list before sending an invitation.')
        db().commit()
        try:
            cls = smtplib.SMTP_SSL if app.config['SMTP_SSL'] else smtplib.SMTP
            with cls(app.config['SMTP_HOST'], app.config['SMTP_PORT'], timeout=15) as smtp:
                if not app.config['SMTP_SSL']:
                    smtp.starttls(context=ssl.create_default_context())
                if app.config['SMTP_USERNAME']:
                    smtp.login(app.config['SMTP_USERNAME'], app.config['SMTP_PASSWORD'])
                smtp.send_message(msg)
        except (OSError, smtplib.SMTPException):
            db().execute('DELETE FROM invitations WHERE token_hash=?', (digest,))
            db().commit()
            flash('The invitation could not be sent. Check the email connection and try again.', 'error')
        else:
            db().execute('DELETE FROM invitations WHERE user_id=? AND token_hash<>?', (user_id, digest))
            db().execute('UPDATE users SET invited_at=? WHERE id=?', (datetime.now().isoformat(), user_id))
            db().commit()
            flash(f"Invitation emailed to {person['email']}.", 'success')
        return redirect(url_for('admin_staff'))

    @app.route('/activate/<token>', methods=['GET', 'POST'])
    def activate(token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        invitation = db().execute("SELECT i.*,u.first_name,u.username FROM invitations i JOIN users u ON u.id=i.user_id WHERE token_hash=? AND expires_at>? AND u.status='active'", (digest, int(time.time()))).fetchone()
        if not invitation:
            return render_template('error.html', message='This invitation has expired or has already been used. Ask your admin to send a new invitation.'), 400
        if request.method == 'POST':
            pw = request.form.get('password', '')
            if len(pw) < 12 or pw != request.form.get('confirm_password'):
                flash('Use at least 12 characters and make sure both passwords match.', 'error')
            else:
                hashed = generate_password_hash(pw)
                db().execute('BEGIN IMMEDIATE')
                valid = db().execute('SELECT user_id FROM invitations WHERE token_hash=? AND expires_at>?', (digest, int(time.time()))).fetchone()
                if not valid:
                    db().rollback()
                    abort(400, 'Invitation has already been used.')
                db().execute('UPDATE users SET password_hash=?,auth_version=auth_version+1 WHERE id=?', (hashed, invitation['user_id']))
                db().execute('DELETE FROM invitations WHERE user_id=?', (invitation['user_id'],))
                db().commit()
                session.clear()
                flash('Your password is set. You can now sign in.', 'success')
                return redirect(url_for('login', audience='employee'))
        return render_template('activate.html', invitation=invitation)

    @app.get('/employee/my-details')
    @require('employee')
    def employee_details_menu():
        if not is_driver(db(), g.user):
            return redirect(url_for('employee_details'))
        return render_template('driver_details_menu.html', tab='details-menu')

    @app.route('/employee/details', methods=['GET', 'POST'])
    @require('employee')
    def employee_details():
        person = g.user
        if request.method == 'POST':
            try:
                values = parse_details()
                db().execute('UPDATE users SET ' + ','.join(f'{k}=?' for k in values) + ' WHERE id=?', (*values.values(), g.user['id']))
                if values['email'] != g.user['email']:
                    db().execute('DELETE FROM invitations WHERE user_id=?', (g.user['id'],))
                db().commit()
                flash('Your details have been updated.', 'success')
                return redirect(url_for('employee_details'))
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                flash(str(error) if isinstance(error, ValueError) else 'That email is already in use.', 'error')
                person = dict(g.user) | dict(request.form)
        return render_template('details.html', person=person, tab='details', licence_user_id=g.user['id'], licence_photos=licence_photo_rows(g.user['id']))

    def licence_photo_rows(user_id):
        return {row['side']: row for row in db().execute('SELECT side,uploaded_at FROM licence_photos WHERE user_id=?', (user_id,))} if user_id else {}

    def private_staff_owner(user_id):
        if not g.user:
            abort(403)
        if g.user['role'] != 'admin' and g.user['id'] != user_id:
            abort(404)
        return staff(user_id)

    @app.post('/staff/<int:user_id>/licence-photos')
    def upload_licence_photos(user_id):
        private_staff_owner(user_id)
        try:
            photos = {}
            for side in ('front','back'):
                upload = request.files.get(side)
                if upload and upload.filename:
                    photos[side] = photo_jpeg(upload)
            if not photos:
                raise ValueError('Choose a front or back licence photo to upload.')
            for side,data in photos.items():
                db().execute('INSERT INTO licence_photos(user_id,side,data,uploaded_at,uploaded_by) VALUES(?,?,?,?,?) ON CONFLICT(user_id,side) DO UPDATE SET data=excluded.data,uploaded_at=excluded.uploaded_at,uploaded_by=excluded.uploaded_by',
                             (user_id,side,data,timestamp(),g.user['id']))
            db().commit()
            flash('Licence photos saved.', 'success')
        except ValueError as error:
            db().rollback()
            flash(str(error), 'error')
        return redirect(url_for('edit_staff',user_id=user_id) if g.user['role']=='admin' else url_for('employee_details'))

    @app.get('/staff/<int:user_id>/licence-photos/<side>')
    def licence_photo(user_id,side):
        private_staff_owner(user_id)
        if side not in ('front','back'):
            abort(404)
        photo = db().execute('SELECT data FROM licence_photos WHERE user_id=? AND side=?', (user_id,side)).fetchone()
        if not photo:
            abort(404)
        stream = io.BytesIO(photo['data'])
        if request.args.get('thumbnail') == '1':
            with Image.open(stream) as image:
                image.thumbnail((144, 96))
                preview = io.BytesIO()
                image.save(preview, format='JPEG', quality=80)
            preview.seek(0)
            return send_file(preview, mimetype='image/jpeg')
        return send_file(stream,mimetype='image/jpeg',as_attachment=request.args.get('download')=='1',download_name=f'licence-{side}.jpg')

    def week_end(day, ending):
        return day + timedelta(days=(ending - day.weekday()) % 7)

    def sheet_data(person, ending):
        sheet = db().execute('SELECT * FROM sheets WHERE user_id=? AND week_end=?', (person['id'], ending.isoformat())).fetchone()
        rows = db().execute('SELECT * FROM entries WHERE sheet_id=? ORDER BY work_date', (sheet['id'],)).fetchall() if sheet else []
        by_day = {row['work_date']: row for row in rows}
        if sheet:
            start, _, period_label = saved_period(sheet)
        else:
            start = profile_start(ending, person['work_week'])
            period_label = WORK_WEEKS[person['work_week']]['label']
        days = [start + timedelta(days=i) for i in range((ending - start).days + 1)]
        units = sum(r['units'] for r in rows)
        rate = sheet['rate_cents'] if sheet and sheet['status'] == 'submitted' else person['rate_cents']
        total = sheet['total_cents'] if sheet and sheet['status'] == 'submitted' else amount(units, rate)
        # One staff/date entry across all profiles and overlapping periods.
        booked = db().execute('SELECT e.work_date,s.week_end FROM entries e JOIN sheets s ON s.id=e.sheet_id WHERE e.user_id=? AND e.work_date BETWEEN ? AND ? AND s.week_end<>?',
            (person['id'], days[0].isoformat(), ending.isoformat(), ending.isoformat())).fetchall()
        return dict(sheet=sheet, days=days, entries=by_day, total_units=units, rate=rate, total_cents=total,
                    entry_recordings={row['work_date']: recording_details(db(), row) for row in rows},
                    clock_reviews=pending_clock_reviews(db(), sheet['id']) if sheet else {},
                    booked_days={row['work_date']: row['week_end'] for row in booked},
                    driver_dates={r['work_date'] for r in db().execute('''SELECT e.work_date FROM bf_workday_entries e JOIN bf_workdays d ON d.id=e.workday_id
                        WHERE d.user_id=? AND d.finished_at IS NULL''',(person['id'],))},
                    period_label=period_label, saved_profile=bool(sheet and (sheet['work_week'] != person['work_week'] or period_label != WORK_WEEKS[person['work_week']]['label'])),
                    overlap_week=(ending - start).days == 8,
                    payment=db().execute('SELECT * FROM payments WHERE sheet_id=?',(sheet['id'],)).fetchone() if sheet else None)

    def parse_day():
        start = request.form.get('start_time', '').strip()
        finish = request.form.get('finish_time', '').strip()
        activity = request.form.get('activity', '').strip()
        if len(activity) > 2000:
            raise ValueError('Activity notes must be no more than 2,000 characters per day.')
        if not start and not finish:
            units = 0
        else:
            if not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', start) or not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', finish):
                raise ValueError('Enter valid start and finish times.')
            sh, sm = map(int, start.split(':'))
            fh, fm = map(int, finish.split(':'))
            if sh > 23 or fh > 24 or (fh == 24 and fm != 0):
                raise ValueError('Enter valid start and finish times.')
            minutes = fh * 60 + fm - sh * 60 - sm
            if minutes <= 0:
                raise ValueError('Finish time must be after start time. Split overnight work across the two dates.')
            units = int((Decimal(minutes) * 100 / 60).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        units, lunch_units = deduct_lunch(units)
        return start or None, finish or None, units, activity, lunch_units

    @app.route('/employee/timesheet', methods=['GET', 'POST'])
    @require('employee')
    def employee_timesheet():
        person = g.user
        profile = person['work_week']
        current_ending = profile_end(today(), profile)
        try:
            ending = date.fromisoformat(request.values.get('week', current_ending.isoformat()))
        except ValueError:
            abort(400, 'Invalid week date.')
        existing = db().execute('SELECT * FROM sheets WHERE user_id=? AND week_end=?', (person['id'], ending.isoformat())).fetchone()
        if not existing and ending.weekday() != WORK_WEEKS[profile]['ending']:
            abort(400, 'Choose a week ending that matches your saved work-week profile.')
        # Saved records retain their ending day even when a profile is corrected.
        allowed_ending = week_end(today(), ending.weekday()) if existing else current_ending
        if ending > allowed_ending:
            abort(400, 'Future timesheets are not available yet.')
        data = sheet_data(person, ending)
        if request.method == 'POST':
            try:
                action = request.form.get('action')
                if action not in ('save_day', 'commit_day', 'submit'):
                    raise ValueError('Choose Save day, Commit day or Submit to admin.')
                db().execute('BEGIN IMMEDIATE')
                current = db().execute('SELECT * FROM sheets WHERE user_id=? AND week_end=?', (person['id'], ending.isoformat())).fetchone()
                latest_profile = db().execute('SELECT work_week FROM users WHERE id=?', (person['id'],)).fetchone()['work_week']
                if not current and latest_profile != profile:
                    raise ValueError('Your work-week profile changed. Refresh your timesheet before saving.')
                if current and current['status'] == 'submitted':
                    raise ValueError('This timesheet has been submitted and is locked.')
                if action == 'submit':
                    rows = db().execute('SELECT * FROM entries WHERE sheet_id=?', (current['id'],)).fetchall() if current else []
                    units = sum(row['units'] for row in rows)
                    if current and pending_clock_reviews(db(), current['id']):
                        raise ValueError('Review and commit the date with an unlocked driver clock before submitting the week.')
                    if not units:
                        raise ValueError('Enter some worked hours before submitting.')
                    if any(not row['committed_at'] for row in rows if row['units'] or row['activity'] or row['start_time']):
                        raise ValueError('Commit each entered day before submitting the week.')
                    rate = db().execute('SELECT rate_cents FROM users WHERE id=?', (person['id'],)).fetchone()['rate_cents']
                    db().execute("UPDATE sheets SET status='submitted',rate_cents=?,total_units=?,total_cents=?,submitted_at=? WHERE id=?",
                                 (rate, units, amount(units, rate), datetime.now(ZoneInfo('Australia/Brisbane')).isoformat(), current['id']))
                else:
                    try:
                        day = date.fromisoformat(request.form.get('work_date', ''))
                    except ValueError:
                        raise ValueError('Choose a valid work date.')
                    if day not in data['days'] or day > today():
                        raise ValueError('Choose a day in this week that is not in the future.')
                    old = db().execute('SELECT * FROM entries WHERE user_id=? AND work_date=?', (person['id'], day.isoformat())).fetchone()
                    if old and (not current or old['sheet_id'] != current['id']):
                        raise ValueError('This date belongs to another timesheet. Ask admin to check the week ending.')
                    if active_entry(db(),person['id'],day.isoformat()):
                        raise ValueError('This driver day is in progress. Use Finish day in BINFLOW to complete its timesheet.')
                    if old and old['committed_at']:
                        raise ValueError('This day is committed and locked. Only an administrator can change it.')
                    start, finish, units, activity, lunch_units = parse_day()
                    if old and (old['units'] or old['lunch_units']) and not old['start_time'] and not start and not finish:
                        raise ValueError('This day has previous hours. Enter start and finish times before saving or committing it.')
                    if not current:
                        sid = db().execute('INSERT INTO sheets(user_id,week_end,week_start,work_week) VALUES(?,?,?,?)', (person['id'], ending.isoformat(), data['days'][0].isoformat(), profile)).lastrowid
                    else:
                        sid = current['id']
                    committed = datetime.now(ZoneInfo('Australia/Brisbane')).isoformat() if action == 'commit_day' else None
                    db().execute("""INSERT INTO entries(user_id,work_date,sheet_id,units,activity,start_time,finish_time,committed_at,lunch_units)
                        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,work_date) DO UPDATE SET
                        units=excluded.units,activity=excluded.activity,start_time=excluded.start_time,
                        finish_time=excluded.finish_time,committed_at=excluded.committed_at,lunch_units=excluded.lunch_units""",
                        (person['id'], day.isoformat(), sid, units, activity, start, finish, committed, lunch_units))
                    if committed:
                        db().execute('UPDATE bf_workday_entries SET reviewed_at=? WHERE sheet_id=? AND work_date=? AND unlock_id IS NOT NULL AND reviewed_at IS NULL',
                                     (committed, sid, day.isoformat()))
                    saved_entry = stamp_entry(db(), person['id'], day.isoformat(), old, person['id'])
                db().commit()
                if request.accept_mimetypes.best == 'application/json' and action != 'submit':
                    return {'ok': True, 'work_date': day.isoformat(), 'units': units,
                            'start_time': start or '', 'finish_time': finish or '',
                            'activity': activity, 'lunch_units': lunch_units, 'committed': bool(committed),
                            'recording': recording_details(db(), saved_entry),
                            'message': 'Day committed and locked.' if committed else 'Day saved.'}
                flash({'save_day': 'Day saved.', 'commit_day': 'Day committed and locked.', 'submit': 'Timesheet submitted to admin.'}[action], 'success')
                return redirect(url_for('employee_timesheet', week=ending.isoformat()))
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                message = str(error) if isinstance(error, ValueError) else 'This date overlaps existing hours. Please contact admin.'
                if request.accept_mimetypes.best == 'application/json':
                    return {'ok': False, 'message': message}, 400
                flash(message, 'error')
        return render_template('timesheet.html', **data, person=person, ending=ending, tab='timesheet', admin_view=False,
                               previous=ending - timedelta(days=(ending.weekday() - WORK_WEEKS[profile]['ending']) % 7 or 7),
                               following=ending + timedelta(days=(WORK_WEEKS[profile]['ending'] - ending.weekday()) % 7 or 7), current_ending=current_ending)

    @app.get('/employee/history')
    @require('employee')
    def history():
        sheets = db().execute("""SELECT s.*,u.first_name,u.last_name,p.id AS payment_id,
            (SELECT MAX(COALESCE(e.last_updated_at,e.first_logged_at)) FROM entries e WHERE e.sheet_id=s.id) AS hours_logged_at
            FROM sheets s JOIN users u ON u.id=s.user_id LEFT JOIN payments p ON p.sheet_id=s.id WHERE s.user_id=? ORDER BY week_end DESC""", (g.user['id'],)).fetchall()
        sheets = [dict(row) for row in sheets]
        for row in sheets:
            if row['status'] == 'draft':
                row['total_units'] = db().execute('SELECT COALESCE(SUM(units),0) FROM entries WHERE sheet_id=?', (row['id'],)).fetchone()[0]
                row['rate_cents'] = g.user['rate_cents']
                row['total_cents'] = amount(row['total_units'], row['rate_cents'])
        return render_template('submissions.html', sheets=sheets, week_groups=group_timesheets(sheets), tab='history', admin_view=False)

    @app.get('/admin/timesheets')
    @require('admin')
    def admin_timesheets():
        archived = request.args.get('archived') == '1'
        sheets = db().execute("""SELECT s.id,s.user_id,s.week_end,s.week_start,s.work_week,s.status,s.submitted_at,s.archived_at,u.first_name,u.last_name,
            (SELECT MAX(COALESCE(e.last_updated_at,e.first_logged_at)) FROM entries e WHERE e.sheet_id=s.id) AS hours_logged_at,
            CASE WHEN s.status='submitted' THEN s.total_units ELSE COALESCE((SELECT SUM(e.units) FROM entries e WHERE e.sheet_id=s.id),0) END total_units,
            CASE WHEN s.status='submitted' THEN s.rate_cents ELSE u.rate_cents END rate_cents,
            s.total_cents,p.id AS payment_id FROM sheets s JOIN users u ON u.id=s.user_id LEFT JOIN payments p ON p.sheet_id=s.id WHERE (s.archived_at IS NOT NULL)=? ORDER BY s.week_end DESC,u.first_name""", (int(archived),)).fetchall()
        sheets = [dict(row) for row in sheets]
        for row in sheets:
            if row["status"] == "draft":
                row["total_cents"] = amount(row["total_units"], row["rate_cents"])
        return render_template('submissions.html', sheets=sheets, week_groups=group_timesheets(sheets), tab='submissions', admin_view=True, archived=archived)

    @app.post('/admin/timesheets/<int:sheet_id>/archive')
    @require('admin')
    def archive_sheet(sheet_id):
        restore = request.form.get('action') == 'restore'
        db().execute('BEGIN IMMEDIATE')
        if not restore and db().execute('''SELECT 1 FROM bf_workday_entries e JOIN bf_workdays d ON d.id=e.workday_id WHERE e.sheet_id=? AND d.finished_at IS NULL''',(sheet_id,)).fetchone():
            db().rollback()
            flash('Finish the active BINFLOW driver day before archiving its timesheet.','error')
            return redirect(url_for('view_sheet',sheet_id=sheet_id))
        cursor = db().execute('UPDATE sheets SET archived_at=? WHERE id=?', (None if restore else timestamp(), sheet_id))
        if not cursor.rowcount:
            abort(404)
        db().commit()
        flash('Timesheet restored.' if restore else 'Timesheet archived.', 'success')
        return redirect(url_for('admin_timesheets', archived='1' if restore else '0'))

    @app.route('/admin/timesheets/<int:sheet_id>/delete', methods=['GET','POST'])
    @require('admin')
    def delete_sheet(sheet_id):
        if request.method == 'POST':
            if request.form.get('confirm_delete') != 'yes':
                abort(400, 'Confirm deletion before continuing.')
            db().execute('BEGIN IMMEDIATE')
        sheet = db().execute('SELECT s.*,u.first_name,u.last_name FROM sheets s JOIN users u ON u.id=s.user_id WHERE s.id=?', (sheet_id,)).fetchone()
        if not sheet:
            db().rollback()
            abort(404)
        payment = db().execute('SELECT * FROM payments WHERE sheet_id=?', (sheet_id,)).fetchone()
        if request.method == 'POST':
            if db().execute('''SELECT 1 FROM bf_workday_entries e JOIN bf_workdays d ON d.id=e.workday_id WHERE e.sheet_id=? AND d.finished_at IS NULL''',(sheet_id,)).fetchone():
                db().rollback()
                flash('Finish the active BINFLOW driver day before deleting its timesheet.','error')
                return redirect(url_for('view_sheet',sheet_id=sheet_id))
            # Do not delete a newly processed payment that was absent from the confirmation page.
            if request.form.get('payment_id','') != (str(payment['id']) if payment else ''):
                db().rollback()
                flash('Payment details changed. Review the timesheet again before deleting.', 'error')
                return redirect(url_for('delete_sheet',sheet_id=sheet_id))
            db().execute('DELETE FROM payments WHERE sheet_id=?', (sheet_id,))
            db().execute('DELETE FROM entry_audit WHERE EXISTS (SELECT 1 FROM entries e WHERE e.sheet_id=? AND e.user_id=entry_audit.user_id AND e.work_date=entry_audit.work_date)', (sheet_id,))
            db().execute('DELETE FROM entries WHERE sheet_id=?', (sheet_id,))
            db().execute('DELETE FROM sheets WHERE id=?', (sheet_id,))
            db().commit()
            flash('Timesheet deleted.' + (' Its payment record and pay slip were also deleted.' if payment else ''), 'success')
            return redirect(url_for('admin_timesheets',archived='1' if sheet['archived_at'] else '0'))
        return render_template('delete_sheet.html',sheet=sheet,payment=payment,tab='submissions')

    @app.get('/admin/staff/<int:user_id>/timesheet')
    @require('admin')
    def staff_timesheet(user_id):
        person = staff(user_id)
        latest = db().execute('SELECT week_end FROM sheets WHERE user_id=? ORDER BY week_end DESC LIMIT 1',
                              (user_id,)).fetchone()
        ending = date.fromisoformat(latest['week_end']) if latest else profile_end(today(), person['work_week'])
        return render_template('timesheet.html', **sheet_data(person, ending), person=person, ending=ending,
                               tab='staff', admin_view=True, from_staff=True)

    @app.get('/admin/timesheets/<int:sheet_id>')
    @require('admin')
    def view_sheet(sheet_id):
        sheet = db().execute("SELECT * FROM sheets WHERE id=?", (sheet_id,)).fetchone()
        if not sheet:
            abort(404)
        person = staff(sheet['user_id'])
        ending = date.fromisoformat(sheet['week_end'])
        return render_template('timesheet.html', **sheet_data(person, ending), person=person, ending=ending, tab='submissions', admin_view=True)

    @app.route('/admin/timesheets/<int:sheet_id>/days/<work_date>', methods=['GET', 'POST'])
    @require('admin')
    def edit_day(sheet_id, work_date):
        sheet = db().execute('SELECT * FROM sheets WHERE id=?', (sheet_id,)).fetchone()
        if not sheet:
            abort(404)
        entry = db().execute('SELECT * FROM entries WHERE sheet_id=? AND work_date=?', (sheet_id, work_date)).fetchone()
        if not entry:
            abort(404)
        person = staff(sheet['user_id'])
        if db().execute('SELECT id FROM payments WHERE sheet_id=?',(sheet_id,)).fetchone():
            flash('Payment has been processed. This timesheet is locked to preserve the payment record.', 'error')
            return redirect(url_for('view_sheet',sheet_id=sheet_id))
        if request.method == 'POST':
            try:
                action = request.form.get('action')
                reason = request.form.get('reason', '').strip()
                if action not in ('correct', 'unlock'):
                    raise ValueError('Choose Save correction or Unlock day.')
                if not reason or len(reason) > 1000:
                    raise ValueError('Enter a reason for the change (up to 1,000 characters).')
                values = parse_day() if action == 'correct' else None
                db().execute('BEGIN IMMEDIATE')
                if db().execute('SELECT id FROM payments WHERE sheet_id=?',(sheet_id,)).fetchone():
                    raise ValueError('Payment has been processed. This timesheet is locked.')
                if active_entry(db(),person['id'],work_date):
                    raise ValueError('This driver day is in progress. Finish the BINFLOW day before correcting its hours.')
                before = db().execute('SELECT * FROM entries WHERE sheet_id=? AND work_date=?', (sheet_id, work_date)).fetchone()
                current = db().execute('SELECT * FROM sheets WHERE id=?', (sheet_id,)).fetchone()
                now = datetime.now(ZoneInfo('Australia/Brisbane')).isoformat()
                db().execute('INSERT INTO entry_audit(admin_id,user_id,work_date,action,reason,before_json,changed_at) VALUES(?,?,?,?,?,?,?)',
                    (g.user['id'], person['id'], work_date, action, reason, json.dumps({'entry': dict(before), 'sheet': dict(current)}), now))
                if action == 'unlock':
                    db().execute('UPDATE entries SET committed_at=NULL WHERE sheet_id=? AND work_date=?', (sheet_id, work_date))
                    db().execute("UPDATE sheets SET status='draft',rate_cents=NULL,total_units=NULL,total_cents=NULL,submitted_at=NULL WHERE id=?", (sheet_id,))
                else:
                    start, finish, units, activity, lunch_units = values
                    db().execute('UPDATE entries SET start_time=?,finish_time=?,units=?,activity=?,committed_at=?,lunch_units=? WHERE sheet_id=? AND work_date=?',
                        (start, finish, units, activity, now, lunch_units, sheet_id, work_date))
                    stamp_entry(db(), person['id'], work_date, before, g.user['id'])
                    db().execute('UPDATE bf_workday_entries SET reviewed_at=? WHERE sheet_id=? AND work_date=? AND unlock_id IS NOT NULL AND reviewed_at IS NULL',
                                 (now, sheet_id, work_date))
                    if current['status'] == 'submitted':
                        total = db().execute('SELECT COALESCE(SUM(units),0) AS units FROM entries WHERE sheet_id=?', (sheet_id,)).fetchone()['units']
                        db().execute('UPDATE sheets SET total_units=?,total_cents=? WHERE id=?', (total, amount(total, current['rate_cents']), sheet_id))
                db().commit()
                flash('Day unlocked. The employee must commit it again and resubmit the week.' if action == 'unlock' else 'Correction saved. The day remains locked.', 'success')
                return redirect(url_for('view_sheet', sheet_id=sheet_id))
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                flash(str(error) if isinstance(error, ValueError) else 'The correction could not be saved.', 'error')
        audit = db().execute('SELECT a.*,u.first_name,u.last_name FROM entry_audit a JOIN users u ON u.id=a.admin_id WHERE a.user_id=? AND a.work_date=? ORDER BY a.id DESC', (person['id'], work_date)).fetchall()
        active_driverday=db().execute('''SELECT d.* FROM bf_workdays d JOIN bf_workday_entries e ON e.workday_id=d.id
            WHERE e.sheet_id=? AND e.work_date=? AND d.finished_at IS NULL''',(sheet_id,work_date)).fetchone()
        start_unlocked = (sheet['status'] == 'draft' and not sheet['archived_at'] and matching_day_unlock(db(), entry)
                          and not db().execute('SELECT 1 FROM bf_workdays WHERE user_id=? AND work_date=?',
                                               (person['id'], work_date)).fetchone())
        return render_template('day_edit.html', sheet=sheet, entry=entry, person=person, audit=audit,
                               start_unlocked=start_unlocked, clock_review=pending_clock_reviews(db(), sheet_id).get(work_date),
                               recording=recording_details(db(), entry), active_driverday=active_driverday, tab='submissions')

    @app.route('/admin/timesheets/<int:sheet_id>/payment', methods=['GET','POST'])
    @require('admin')
    def process_payment(sheet_id):
        sheet=db().execute('SELECT * FROM sheets WHERE id=?',(sheet_id,)).fetchone()
        if not sheet:
            abort(404)
        person=staff(sheet['user_id'])
        existing=db().execute('SELECT id FROM payments WHERE sheet_id=?',(sheet_id,)).fetchone()
        if existing:
            flash('Payment has already been processed for this timesheet.', 'error')
            return redirect(url_for('payslip',payment_id=existing['id']))
        if sheet['status'] != 'submitted':
            flash('The staff member must submit this timesheet before payment can be processed.', 'error')
            return redirect(url_for('view_sheet',sheet_id=sheet_id))
        if request.method == 'POST':
            try:
                cash=decimal_units(request.form.get('cash_amount',''), 'Cash amount', 100000000)
                transfer=decimal_units(request.form.get('transfer_amount',''), 'Transfer amount', 100000000)
                deductions=decimal_units(request.form.get('deductions_amount','0'), 'Deductions', 100000000)
                db().execute('BEGIN IMMEDIATE')
                current=db().execute('SELECT * FROM sheets WHERE id=?',(sheet_id,)).fetchone()
                if db().execute('SELECT id FROM payments WHERE sheet_id=?',(sheet_id,)).fetchone():
                    raise ValueError('Payment has already been processed for this timesheet.')
                if current['status'] != 'submitted':
                    raise ValueError('This timesheet was reopened. It must be submitted again before payment.')
                if cash+transfer+deductions != current['total_cents'] or current['total_cents'] <= 0:
                    raise ValueError('Cash, transfer and deductions must add up to the full amount due: ' + money(current['total_cents']) + '.')
                if request.form.get('expected_total') != str(current['total_cents']):
                    raise ValueError('The amount due changed. Reload this payment page and check the new amount.')
                ending=date.fromisoformat(current['week_end'])
                payment_id=db().execute("""INSERT INTO payments(sheet_id,user_id,admin_id,employee_name,employee_username,processed_by,
                    week_start,week_end,total_units,rate_cents,total_cents,cash_cents,transfer_cents,deduction_cents,processed_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(sheet_id,person['id'],g.user['id'],person['first_name']+' '+person['last_name'],
                    person['username'],g.user['first_name']+' '+g.user['last_name'],saved_period(current)[0].isoformat(),
                    current['week_end'],current['total_units'],current['rate_cents'],current['total_cents'],cash,transfer,deductions,timestamp())).lastrowid
                db().commit()
                flash('Payment processed. The payment slip is now available to the staff member.', 'success')
                return redirect(url_for('payslip',payment_id=payment_id))
            except (ValueError,sqlite3.IntegrityError) as error:
                db().rollback()
                flash(str(error) if isinstance(error,ValueError) else 'A payment is already recorded for this timesheet.', 'error')
        return render_template('process_payment.html',sheet=sheet,person=person,tab='submissions')

    @app.get('/payments/<int:payment_id>/slip')
    def payslip(payment_id):
        if not g.user:
            abort(403)
        payment=db().execute('SELECT * FROM payments WHERE id=?',(payment_id,)).fetchone()
        if not payment or (g.user['role'] != 'admin' and payment['user_id'] != g.user['id']):
            abort(404)
        return render_template('payslip.html',sheet=db().execute('SELECT * FROM sheets WHERE id=?',(payment['sheet_id'],)).fetchone(),payment=payment,admin_view=g.user['role']=='admin',tab='submissions' if g.user['role']=='admin' else 'payslips')

    @app.get('/employee/payslips')
    @require('employee')
    def employee_payslips():
        payments=db().execute('SELECT * FROM payments WHERE user_id=? ORDER BY week_end DESC,id DESC',(g.user['id'],)).fetchall()
        return render_template('payslips.html',payments=payments,tab='payslips')

    def timestamp():
        return datetime.now(ZoneInfo('Australia/Brisbane')).isoformat()

    def notice_rows(user_id=None, limit=-1, archived=False):
        sql = """SELECT n.*,u.first_name,u.last_name,a.first_name AS sender_name,
            d.id AS dispatch_id,d.decision AS dispatch_decision,
            (d.id=(SELECT max(last.id) FROM bf_load_dispatches last WHERE last.booking_id=d.booking_id)
             AND b.locked_at IS NOT NULL AND b.cancelled_at IS NULL AND b.bulk_delivered_at IS NULL
             AND NOT EXISTS(SELECT 1 FROM bf_interstate_manifests m JOIN bf_bale_transfers t ON t.id=m.transfer_id
                WHERE m.booking_id=b.id AND t.status IN ('received','handed_over'))) AS can_respond
            FROM staff_notices n JOIN users u ON u.id=n.user_id JOIN users a ON a.id=n.admin_id
            LEFT JOIN bf_load_dispatches d ON d.notice_id=n.id AND d.event IN ('Assigned','Updated','Reassigned')
            LEFT JOIN bf_interstate_bookings b ON b.id=d.booking_id"""
        if user_id is None:
            return db().execute(sql + ' WHERE (n.archived_at IS NOT NULL)=? ORDER BY n.id DESC LIMIT ?', (int(archived),limit)).fetchall()
        return db().execute(sql + ' WHERE n.user_id=? AND n.archived_at IS NULL ORDER BY (n.read_at IS NULL) DESC,n.id DESC LIMIT ?', (user_id,limit)).fetchall()

    def notice_summary():
        return dict(db().execute('SELECT COUNT(*) AS total,COALESCE(SUM(read_at IS NULL),0) AS unread,COALESCE(MAX(id),0) AS latest FROM staff_notices WHERE user_id=? AND archived_at IS NULL', (g.user['id'],)).fetchone())

    @app.route('/admin/hit-me', methods=['GET','POST'])
    @require('admin')
    def admin_hit_me():
        if request.method == 'POST':
            try:
                try:
                    recipient_id = int(request.form.get('user_id', ''))
                except ValueError:
                    raise ValueError('Choose a staff member.')
                title = request.form.get('title', '').strip() or 'Work update'
                body = request.form.get('body', '').strip()
                priority = request.form.get('priority', 'normal')
                if len(title) > 150 or not body or len(body) > 10000:
                    raise ValueError('Enter job details up to 10,000 characters and a title up to 150 characters.')
                if priority not in ('normal','urgent'):
                    raise ValueError('Choose Normal or Urgent priority.')
                db().execute('BEGIN IMMEDIATE')
                recipient = db().execute("SELECT id FROM users WHERE id=? AND role='employee' AND status='active'", (recipient_id,)).fetchone()
                if not recipient:
                    raise ValueError('Choose an active staff member.')
                db().execute('INSERT INTO staff_notices(user_id,admin_id,title,body,priority,sent_at) VALUES(?,?,?,?,?,?)',
                             (recipient_id,g.user['id'],title,body,priority,timestamp()))
                db().commit()
                flash('EMPIRE WIRE notice sent to the staff member’s dashboard.', 'success')
                return redirect(url_for('admin_hit_me'))
            except ValueError as error:
                db().rollback()
                flash(str(error),'error')
        people = db().execute("SELECT id,first_name,last_name FROM users WHERE role='employee' AND status='active' ORDER BY first_name,last_name").fetchall()
        return render_template('hit_me.html', people=people, notices=notice_rows(archived=request.args.get('archived') == '1'), archived=request.args.get('archived') == '1', admin_view=True, tab='hit-me')

    @app.post('/admin/hit-me/<int:notice_id>/archive')
    @require('admin')
    def archive_notice(notice_id):
        restore = request.form.get('action') == 'restore'
        result = db().execute('UPDATE staff_notices SET archived_at=? WHERE id=?',
                              (None if restore else timestamp(), notice_id))
        if not result.rowcount:
            abort(404)
        db().commit()
        flash('Notice restored to the staff board.' if restore else 'Notice archived and removed from the staff board.', 'success')
        return redirect(url_for('admin_hit_me', archived='1' if restore else '0'))

    @app.route('/admin/hit-me/<int:notice_id>/delete', methods=['GET','POST'])
    @require('admin')
    def delete_notice(notice_id):
        item = db().execute('SELECT n.*,u.first_name,u.last_name FROM staff_notices n JOIN users u ON u.id=n.user_id WHERE n.id=?', (notice_id,)).fetchone()
        if not item:
            abort(404)
        if request.method == 'POST':
            if request.form.get('confirm_delete') != 'yes':
                abort(400, 'Confirm deletion before continuing.')
            db().execute('DELETE FROM staff_notices WHERE id=?', (notice_id,))
            db().commit()
            flash('EMPIRE WIRE notice permanently deleted.', 'success')
            return redirect(url_for('admin_hit_me', archived='1' if item['archived_at'] else '0'))
        return render_template('delete_notice.html', item=item, tab='hit-me')

    @app.get('/employee/hit-me')
    @require('employee')
    def employee_hit_me():
        return render_template('hit_me.html', notices=notice_rows(g.user['id']), summary=notice_summary(), admin_view=False, tab='hit-me')

    @app.post('/employee/hit-me/<int:notice_id>/read')
    @require('employee')
    def read_notice(notice_id):
        row=db().execute('SELECT id FROM staff_notices WHERE id=? AND user_id=? AND archived_at IS NULL', (notice_id,g.user['id'])).fetchone()
        if not row:
            abort(404)
        db().execute('UPDATE staff_notices SET read_at=? WHERE id=? AND user_id=? AND read_at IS NULL', (timestamp(),notice_id,g.user['id']))
        db().commit()
        flash('Notice marked as read.', 'success')
        return redirect(url_for('employee_dashboard' if request.form.get('return_to') == 'dashboard' else 'employee_hit_me'))

    @app.get('/employee/hit-me/status')
    @require('employee')
    def hit_me_status():
        return notice_summary()

    @app.get('/employee/dashboard')
    @require('employee')
    def employee_dashboard():
        if g.get('live_cycle'):
            return render_template('employee_dashboard.html',tab='home',summary={})
        if is_driver(db(), g.user):
            return render_template('employee_dashboard.html', tab='home', summary=notice_summary())
        day=today()
        ending=profile_end(day,g.user['work_week'])
        entry=db().execute('SELECT e.*,s.status AS sheet_status FROM entries e JOIN sheets s ON s.id=e.sheet_id WHERE e.user_id=? AND e.work_date=?', (g.user['id'],day.isoformat())).fetchone()
        sheet=db().execute('SELECT status FROM sheets WHERE user_id=? AND week_end=?', (g.user['id'],ending.isoformat())).fetchone()
        if entry and (entry['committed_at'] or entry['sheet_status']=='submitted'):
            timesheet_state='committed'
        elif entry:
            timesheet_state='draft'
        elif g.user['work_week'] == 'mon_fri' and day.weekday() > 4:
            timesheet_state='outside_profile'
        elif sheet and sheet['status']=='submitted':
            timesheet_state='submitted'
        else:
            timesheet_state='missing'
        expiry=g.user['licence_expiry']
        try:
            expiry_days=(date.fromisoformat(expiry)-day).days if expiry else None
        except ValueError:
            expiry_days=None
        leave_pending=db().execute("SELECT COUNT(*) FROM leave_requests WHERE user_id=? AND status='pending'", (g.user['id'],)).fetchone()[0]
        return render_template('employee_dashboard.html', tab='home', admin_view=False, summary=notice_summary(),
                               notices=notice_rows(g.user['id'],limit=6), timesheet_state=timesheet_state,
                               expiry_days=expiry_days, expiry=expiry, leave_pending=leave_pending,
                               latest_payment=db().execute('SELECT * FROM payments WHERE user_id=? ORDER BY id DESC LIMIT 1',(g.user['id'],)).fetchone())

    def prestart_rows(user_id=None, failed=False):
        clauses, args = [], []
        if user_id is not None:
            clauses.append('user_id=?')
            args.append(user_id)
        if failed:
            clauses.append("(failure_count>0 OR fit_for_duty='no')")
        return db().execute('SELECT * FROM prestarts' + (' WHERE ' + ' AND '.join(clauses) if clauses else '') + ' ORDER BY id DESC', args).fetchall()

    def daily_prestart(asset, day=None):
        return db().execute('SELECT id,user_id,employee_name,submitted_at FROM prestarts WHERE asset=? AND substr(submitted_at,1,10)=? ORDER BY id DESC LIMIT 1',
                            (asset, day or today().isoformat())).fetchone()

    @app.route('/employee/prestart', methods=['GET', 'POST'])
    @require('employee')
    def employee_prestart():
        asset = request.form.get('asset', '') if request.method == 'POST' else request.args.get('asset', '')
        if asset not in ASSETS:
            asset = ''
        if request.method == 'POST':
            try:
                token = request.form.get('submission_token', '')
                existing = db().execute('SELECT id FROM prestarts WHERE submission_token=? AND user_id=?', (token, g.user['id'])).fetchone()
                if existing:
                    return redirect(url_for('employee_prestart_detail', prestart_id=existing['id']))
                if not token or not secrets.compare_digest(token, session.get('prestart_token', '')):
                    raise ValueError('This prestart form expired. Reopen PRESTART and try again.')
                if not asset:
                    raise ValueError('Choose a machine or vehicle.')
                if daily_prestart(asset):
                    flash('A prestart has already been completed for this equipment today. No duplicate was saved.', 'error')
                    return redirect(url_for('employee_prestart', asset=asset))
                reading = request.form.get('reading', '').strip()
                if not re.fullmatch(r'\d{1,8}(\.\d{1,2})?', reading):
                    raise ValueError('Enter a valid non-negative meter reading with up to two decimal places.')
                answers = []
                photos = {}
                vehicle = ASSETS[asset]=='vehicle'
                if vehicle:
                    answers, photos = truck_inspection(request.form, request.files)
                for key, label, allow_na in checklist(asset):
                    if vehicle and key in TRUCK_CHECKS:
                        continue
                    value = request.form.get('check_' + key, '')
                    allowed = ('yes', 'no') if key == 'greased' else ('pass', 'fail', 'na') if allow_na else ('pass', 'fail')
                    note = request.form.get('note_' + key, '').strip()
                    if value not in allowed:
                        raise ValueError('Answer every checklist item.')
                    if len(note) > 500 or (value in ('fail', 'no') and not note):
                        raise ValueError('Describe each failed item in up to 500 characters.')
                    photo = request.files.get('photo_' + key)
                    if photo and photo.filename:
                        photos[key] = photo_jpeg(photo)
                    answers.append(dict(key=key, label=label, value=value, note=note))
                fit = request.form.get('fit_for_duty', '')
                notes = request.form.get('notes', '').strip()
                signature = (g.user['first_name'] + ' ' + g.user['last_name']).strip()
                signature_image = signature_png(request.form.get('signature_strokes', ''))
                if fit not in ('yes', 'no'):
                    raise ValueError('Select your fit-for-duty status.')
                if len(notes) > 2000 or (fit == 'no' and not notes):
                    raise ValueError('Add notes for a not-fit-for-duty report (up to 2,000 characters).')
                if request.form.get('signed') != 'yes':
                    raise ValueError('Tick the sign-off declaration.')
                failures = sum(a['value'] in ('fail', 'no') for a in answers)
                try:
                    # Serialise the date check and insert so simultaneous operators cannot both submit.
                    db().execute('BEGIN IMMEDIATE')
                    submitted_at = timestamp()
                    if daily_prestart(asset, submitted_at[:10]):
                        db().rollback()
                        flash('A prestart has already been completed for this equipment today. No duplicate was saved.', 'error')
                        return redirect(url_for('employee_prestart', asset=asset))
                    cursor = db().execute('INSERT INTO prestarts(user_id,employee_name,asset,asset_type,reading,reading_unit,checks_json,failure_count,fit_for_duty,notes,signature,declaration,submitted_at,submission_token,signature_image) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (g.user['id'], (g.user['first_name'] + ' ' + g.user['last_name']).strip(), asset, ASSETS[asset], reading,
                         'hours' if ASSETS[asset] == 'machine' else 'km', json.dumps(answers), failures, fit, notes,
                         signature, DECLARATION, submitted_at, token, signature_image))
                    record_id = cursor.lastrowid
                    for key, data in photos.items():
                        db().execute('INSERT INTO prestart_photos(prestart_id,check_key,data) VALUES(?,?,?)', (record_id,key,data))
                    db().commit()
                except sqlite3.IntegrityError:
                    db().rollback()
                    duplicate = db().execute('SELECT id FROM prestarts WHERE submission_token=? AND user_id=?', (token, g.user['id'])).fetchone()
                    if not duplicate:
                        raise
                    record_id = duplicate['id']
                flash('Prestart submitted to admin.' + (' Do not operate until defects or fitness concerns have been addressed with your supervisor.' if failures or fit == 'no' else ''), 'success')
                return redirect(url_for('employee_prestart_detail', prestart_id=record_id))
            except ValueError as error:
                flash(str(error) + ' Please reselect any photos before resubmitting.', 'error')
        if request.method == 'GET' or not session.get('prestart_token'):
            session['prestart_token'] = secrets.token_hex(24)
        completed = daily_prestart(asset) if asset else None
        completed_assets = {r['asset'] for r in db().execute('SELECT DISTINCT asset FROM prestarts WHERE substr(submitted_at,1,10)=?', (today().isoformat(),))}
        equipment_failed = bool(asset and db().execute('SELECT 1 FROM prestarts WHERE asset=? AND substr(submitted_at,1,10)=? AND failure_count>0 LIMIT 1', (asset,today().isoformat())).fetchone())
        return render_template('prestart_form.html', completed=completed, completed_assets=completed_assets, equipment_failed=equipment_failed, tab='prestart', assets=ASSETS, asset=asset,
                               checks=checklist(asset) if asset else [], truck_checks=TRUCK_CHECKS if ASSETS.get(asset)=="vehicle" else {}, declaration=DECLARATION,
                               token=session['prestart_token'], records=prestart_rows(g.user['id']), admin_view=False)

    @app.get('/admin/prestart')
    @require('admin')
    def admin_prestart():
        failed = request.args.get('failed') == '1'
        counts = db().execute("SELECT COUNT(*) AS total, COALESCE(SUM(failure_count>0 OR fit_for_duty='no'),0) AS failed FROM prestarts").fetchone()
        rows=db().execute("""SELECT p.id,p.employee_name,p.asset,p.reading,p.reading_unit,p.submitted_at,
            p.failure_count,p.fit_for_duty,i.truck_id,COALESCE(i.vehicle_state,t.state) AS home_state
            FROM prestarts p LEFT JOIN bf_run_inspections i ON i.prestart_id=p.id
            LEFT JOIN bf_trucks t ON t.id=i.truck_id
            WHERE ?=0 OR p.failure_count>0 OR p.fit_for_duty='no' ORDER BY p.id DESC""",(int(failed),)).fetchall()
        groups={}
        for row in rows:
            label=(row['home_state'] or 'Unassigned state') if row['truck_id'] else 'Yard prestarts'
            groups.setdefault(label,[]).append(row)
        return render_template('prestart_admin.html', tab='prestart', admin_view=True, failed=failed,
                               counts=counts, groups=groups)

    def prestart_detail(prestart_id, admin_view):
        row = db().execute('SELECT * FROM prestarts WHERE id=?', (prestart_id,)).fetchone()
        if not row or (not admin_view and row['user_id'] != g.user['id']):
            abort(404)
        inspection = db().execute('SELECT * FROM bf_run_inspections WHERE prestart_id=? AND passed=0', (prestart_id,)).fetchone() if admin_view else None
        preview = request.args.get('preview') == '1'
        return render_template('prestart_preview.html' if preview else 'prestart_detail.html', preview=preview, tab='prestart', admin_view=admin_view,
                               record=row, inspection=inspection, checks=json.loads(row['checks_json']),
                               photo_keys={p['check_key'] for p in db().execute('SELECT check_key FROM prestart_photos WHERE prestart_id=?', (prestart_id,))})

    @app.get('/prestart/<int:prestart_id>/media/<key>')
    def prestart_media(prestart_id, key):
        if not g.user:
            abort(403)
        row = db().execute('SELECT user_id,signature_image FROM prestarts WHERE id=?', (prestart_id,)).fetchone()
        if not row or (g.user['role'] != 'admin' and row['user_id'] != g.user['id']):
            abort(404)
        if key == 'signature':
            data, mime = row['signature_image'], 'image/png'
        else:
            photo = db().execute('SELECT data FROM prestart_photos WHERE prestart_id=? AND check_key=?', (prestart_id,key)).fetchone()
            data, mime = (photo['data'] if photo else None), 'image/jpeg'
        if not data:
            abort(404)
        return send_file(io.BytesIO(data), mimetype=mime)

    @app.get('/employee/prestart/<int:prestart_id>')
    @require('employee')
    def employee_prestart_detail(prestart_id):
        return prestart_detail(prestart_id, False)

    @app.get('/admin/prestart/<int:prestart_id>')
    @require('admin')
    def admin_prestart_detail(prestart_id):
        return prestart_detail(prestart_id, True)

    def document_rows(archived=False, user_id=None, limit=-1):
        sql = "SELECT d.id,d.user_id,d.title,d.filename,d.mime_type,length(d.data) AS size,d.uploaded_at,d.archived_at,d.viewed_at,u.first_name,u.last_name FROM documents d JOIN users u ON u.id=d.user_id"
        if user_id is not None:
            return db().execute(sql + ' WHERE d.user_id=? ORDER BY d.id DESC LIMIT ?', (user_id, limit)).fetchall()
        return db().execute(sql + (' WHERE d.archived_at IS NOT NULL' if archived else ' WHERE d.archived_at IS NULL') + ' ORDER BY d.id DESC LIMIT ?', (limit,)).fetchall()

    def leave_rows(user_id=None, pending=False, limit=-1, archived=False):
        sql = 'SELECT l.*,u.first_name,u.last_name FROM leave_requests l JOIN users u ON u.id=l.user_id'
        if user_id is not None:
            return db().execute(sql + ' WHERE l.user_id=? ORDER BY l.id DESC LIMIT ?', (user_id, limit)).fetchall()
        return db().execute(sql + " WHERE (l.archived_at IS NOT NULL)=?" + (" AND l.status='pending'" if pending else '') + ' ORDER BY l.id DESC LIMIT ?', (int(archived),limit)).fetchall()

    def rent_monthly_revision():
        records = [tuple(row) for row in db().execute('SELECT month,new_area,rate_cents FROM rent_months WHERE admin_id=? ORDER BY month', (g.user['id'],))]
        return hashlib.sha256(json.dumps(records).encode()).hexdigest()

    @app.post('/admin/rent-calculator/monthly')
    @require('admin')
    def admin_rent_monthly():
        ajax = request.headers.get('Accept') == 'application/json'
        try:
            rows = []
            for month in range(1, 49):
                area = int(request.form.get(f'month_area_{month}', ''))
                rate = Decimal(request.form.get(f'month_rate_{month}', ''))
                if not 0 <= area <= 40000 or not rate.is_finite() or not Decimal('5') <= rate <= Decimal('45') or rate != rate.quantize(Decimal('0.01')):
                    raise ValueError('Each month needs 0–40,000 new sqm and an annual rate of $5–$45.')
                rows.append((g.user['id'], month, area, int(rate * 100)))
            if sum(row[2] for row in rows) > 40000:
                raise ValueError('Total newly rented area across all 48 months cannot exceed 40,000 sqm.')
            db().execute('BEGIN IMMEDIATE')
            if ajax and request.form.get('revision') != rent_monthly_revision():
                db().rollback()
                return {'ok': False, 'error': 'This forecast changed in another tab or device. Your draft is retained. Reload to compare before saving.'}, 409
            db().executemany('INSERT OR REPLACE INTO rent_months(admin_id,month,new_area,rate_cents) VALUES(?,?,?,?)', rows)
            saved_revision = rent_monthly_revision()
            db().commit()
            if ajax:
                return {'ok': True, 'revision': saved_revision}
            flash('48-month forecast saved.', 'success')
        except (ValueError, InvalidOperation) as exc:
            db().rollback()
            if ajax:
                return {'ok': False, 'error': str(exc) if isinstance(exc, ValueError) else 'Enter valid monthly rent rates.'}, 400
            flash(str(exc) if isinstance(exc, ValueError) else 'Enter valid monthly rent rates.', 'error')
        return redirect(url_for('admin_rent_calculator') + '#monthly-forecast')

    @app.route('/admin/rent-calculator', methods=['GET', 'POST'])
    @require('admin')
    def admin_rent_calculator():
        if request.method == 'POST' and request.form.get('action') == 'save_partners':
            try:
                partners = []
                for i in range(1, 5):
                    name = request.form.get(f'partner_name_{i}', '').strip()
                    share = Decimal(request.form.get(f'partner_share_{i}', ''))
                    if not name or len(name) > 80 or not share.is_finite() or not 0 <= share <= 100 or share != share.quantize(Decimal('0.01')):
                        raise ValueError('Enter all four partner names and percentages from 0 to 100 with up to two decimal places.')
                    partners.append((g.user['id'], i, name, int(share * 100)))
                if sum(p[3] for p in partners) != 10000:
                    raise ValueError('Partner ownership must total exactly 100%.')
                db().executemany('INSERT OR REPLACE INTO rent_partners(admin_id,partner,name,share_bps) VALUES(?,?,?,?)', partners)
                db().commit()
                flash('Partner ownership saved. All years use these percentages.', 'success')
            except (ValueError, InvalidOperation) as exc:
                db().rollback()
                flash(str(exc) if isinstance(exc, ValueError) else 'Enter valid ownership percentages.', 'error')
            return redirect(url_for('admin_rent_calculator'))
        if request.method == 'POST':
            try:
                db().execute('BEGIN IMMEDIATE')
                count = db().execute('SELECT COUNT(*) FROM rent_years WHERE admin_id=?', (g.user['id'],)).fetchone()[0]
                expected = int(request.form.get('year', '0'))
                if expected != count + 1:
                    raise ValueError('The saved years changed. Please review them and try again.')
                if request.form.get('action') == 'remove_last':
                    db().execute('DELETE FROM rent_years WHERE admin_id=? AND year=?', (g.user['id'], count))
                else:
                    area = int(request.form.get('area', ''))
                    rate = Decimal(request.form.get('rate', ''))
                    if count >= 4:
                        raise ValueError('All four years are saved. Remove the last year to revise it.')
                    if not rate.is_finite() or not 1 <= area <= 40000 or not Decimal('5') <= rate <= Decimal('45') or rate != rate.quantize(Decimal('0.01')):
                        raise ValueError('Enter 1–40,000 sqm and a rate of $5–$45 with up to two decimal places.')
                    db().execute('INSERT INTO rent_years(admin_id,year,area,rate_cents) VALUES(?,?,?,?)',
                                 (g.user['id'], count + 1, area, int(rate * 100)))
                db().commit()
            except (ValueError, InvalidOperation) as exc:
                db().rollback()
                flash(str(exc) if isinstance(exc, ValueError) else 'Enter a valid rent rate.', 'error')
            return redirect(url_for('admin_rent_calculator'))
        years = db().execute('SELECT * FROM rent_years WHERE admin_id=? ORDER BY year', (g.user['id'],)).fetchall()
        total_cents = sum(row['area'] * row['rate_cents'] for row in years)
        actual_cents = len(years) * 100000000
        subsidy_cents = sum(max(0, 100000000 - row['area'] * row['rate_cents']) for row in years)
        surplus_cents = sum(max(0, row['area'] * row['rate_cents'] - 100000000) for row in years)
        partners = db().execute('SELECT * FROM rent_partners WHERE admin_id=? ORDER BY partner', (g.user['id'],)).fetchall()
        if not partners:
            partners = [dict(partner=i, name=f'Partner {i}', share_bps=0) for i in range(1, 5)]
        saved_months = {row['month']: row for row in db().execute('SELECT * FROM rent_months WHERE admin_id=?', (g.user['id'],))}
        months = [saved_months.get(i, dict(month=i, new_area=0, rate_cents=1500)) for i in range(1, 49)]
        return render_template('rent_calculator.html', tab='rent-calculator', years=years, total_cents=total_cents,
                               actual_cents=actual_cents, subsidy_cents=subsidy_cents, surplus_cents=surplus_cents, partners=partners, months=months,
                               monthly_revision=rent_monthly_revision())

    @app.get('/admin/dashboard')
    @require('admin')
    def admin_dashboard():
        business_date = today()
        conn = db()
        with conn:
            conn.execute('BEGIN')
            from binflow_driver_board import board
            from binflow import now as binflow_now
            overview = owner_overview(conn, business_date, request.args.get('dispatch'))
            overview['driver_board'] = board(conn,binflow_now())
            overview['fleet_notice_count'] = len(fleet_assets.due_notices(conn, business_date.isoformat()))
            documents = document_rows(limit=10)
            requests = leave_rows(pending=True, limit=10)
        return render_template('dashboard.html', **overview, today=business_date, documents=documents,
                               requests=requests, admin_view=True, tab='dashboard')

    @app.post('/staff/<int:user_id>/documents')
    def upload_staff_documents(user_id):
        person = private_staff_owner(user_id)
        office = g.user['role'] == 'admin'
        destination = (url_for('edit_staff', user_id=user_id, _anchor='staff-documents') if office
                       else url_for('employee_documents', _anchor='staff-documents'))
        files = request.files.getlist('document')
        key = request.form.get('upload_key', '')
        title = request.form.get('title', '').strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,80}', key):
            abort(400, 'Reopen the upload form and select the files again.')
        try:
            if not files or not any(f.filename for f in files):
                raise ValueError('Choose at least one licence or document.')
            if len(files) > MAX_STAFF_FILES:
                raise ValueError(f'Choose up to {MAX_STAFF_FILES} files per upload.')
            if len(title) > 150:
                raise ValueError('Document titles can be up to 150 characters.')
            conn = db()
            with conn:
                batch = conn.execute("""INSERT INTO staff_document_batches(user_id,uploaded_by,request_key)
                    VALUES(?,?,?) ON CONFLICT(user_id,uploaded_by,request_key) DO NOTHING""",
                    (user_id, g.user['id'], key))
                if not batch.rowcount:
                    return redirect(destination, code=303)
                stamp = timestamp()
                for upload in files:
                    try:
                        filename, mime, data = read_document(upload, app.config['DOCUMENT_MAX_BYTES'], verify_contents=True)
                    except ValueError as exc:
                        raise ValueError(f'{Path(upload.filename or "File").name}: {exc} No files were saved.') from exc
                    label = title or Path(filename).stem.replace('_', ' ')[:150]
                    conn.execute("""INSERT INTO documents(user_id,title,filename,mime_type,data,uploaded_at)
                        VALUES(?,?,?,?,?,?)""", (user_id,label,filename,mime,data,stamp))
            employee_name = (person['first_name'] + ' ' + person['last_name']).strip()
            count = len(files)
            flash(f'{count} {"file" if count == 1 else "files"} added to {employee_name}’s documents.', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(destination, code=303)

    @app.route('/employee/documents', methods=['GET', 'POST'])
    @require('employee')
    def employee_documents():
        if request.method == 'POST':
            try:
                title = request.form.get('title', '').strip()
                upload = request.files.get('document')
                if not title or len(title) > 150:
                    raise ValueError('Enter a document title of up to 150 characters.')
                filename, mime, data = read_document(upload,app.config['DOCUMENT_MAX_BYTES'])
                db().execute('INSERT INTO documents(user_id,title,filename,mime_type,data,uploaded_at) VALUES(?,?,?,?,?,?)',
                             (g.user['id'], title, filename, mime, data, timestamp()))
                db().commit()
                flash('Document uploaded to the admin dashboard.', 'success')
                return redirect(url_for('employee_documents'))
            except ValueError as error:
                flash(str(error), 'error')
        return render_template('documents.html', documents=document_rows(user_id=g.user['id']), admin_view=False, tab='documents',
                               person=g.user, upload_key=secrets.token_urlsafe(24), max_staff_files=MAX_STAFF_FILES)

    register_company_documents(app, db, require, timestamp, document_rows)

    @app.get('/admin/rentals')
    @require('admin')
    def admin_rentals():
        return render_template('admin_rentals.html', tab='rentals')

    def accessible_document(document_id):
        if not g.user:
            abort(403)
        doc = db().execute('SELECT * FROM documents WHERE id=?', (document_id,)).fetchone()
        if not doc or (g.user['role'] != 'admin' and doc['user_id'] != g.user['id']):
            abort(404)
        return doc

    @app.get('/documents/<int:document_id>/view')
    def view_document(document_id):
        doc = accessible_document(document_id)
        if g.user['role'] == 'admin':
            db().execute('UPDATE documents SET viewed_at=?,viewed_by=? WHERE id=?', (timestamp(), g.user['id'], document_id))
            db().commit()
        return render_template('document_view.html', document=doc, admin_view=g.user['role'] == 'admin', tab='documents')

    @app.get('/documents/<int:document_id>/file')
    def document_file(document_id):
        doc = accessible_document(document_id)
        response = send_file(io.BytesIO(doc['data']), mimetype=doc['mime_type'], download_name=doc['filename'],
                             as_attachment=request.args.get('download') == '1', max_age=0)
        return response

    @app.post('/admin/documents/<int:document_id>/archive')
    @require('admin')
    def archive_document(document_id):
        accessible_document(document_id)
        db().execute('UPDATE documents SET archived_at=?,archived_by=? WHERE id=? AND archived_at IS NULL',
                     (timestamp(), g.user['id'], document_id))
        db().commit()
        flash('Document archived. It remains available in Archived documents.', 'success')
        return redirect(url_for('admin_documents'))

    @app.route('/admin/documents/<int:document_id>/email', methods=['GET', 'POST'])
    @require('admin')
    def email_document(document_id):
        doc = accessible_document(document_id)
        if request.method == 'POST':
            recipient = request.form.get('recipient', '').strip()
            note = request.form.get('message', '').strip()
            if not valid_email(recipient) or ',' in recipient or ';' in recipient:
                flash('Enter one valid recipient email address.', 'error')
            elif len(note) > 2000:
                flash('Keep the message to 2,000 characters.', 'error')
            elif not mail_ready():
                flash('Email is not connected yet. Configure email in Settings before sending.', 'error')
            else:
                msg = EmailMessage()
                msg['Subject'] = 'SB EMPIRE document: ' + doc['filename']
                msg['From'] = app.config['SMTP_FROM']
                msg['To'] = recipient
                msg.set_content(note or 'Please find the attached document from SB EMPIRE.')
                main, sub = doc['mime_type'].split('/')
                msg.add_attachment(doc['data'], maintype=main, subtype=sub, filename=doc['filename'])
                try:
                    cls = smtplib.SMTP_SSL if app.config['SMTP_SSL'] else smtplib.SMTP
                    with cls(app.config['SMTP_HOST'], app.config['SMTP_PORT'], timeout=15) as smtp:
                        if not app.config['SMTP_SSL']:
                            smtp.starttls(context=ssl.create_default_context())
                        if app.config['SMTP_USERNAME']:
                            smtp.login(app.config['SMTP_USERNAME'], app.config['SMTP_PASSWORD'])
                        smtp.send_message(msg)
                except (OSError, smtplib.SMTPException):
                    flash('The document could not be emailed. Check the email connection and try again.', 'error')
                else:
                    db().execute('INSERT INTO document_emails(document_id,admin_id,recipient,sent_at) VALUES(?,?,?,?)',
                                 (document_id, g.user['id'], recipient, timestamp()))
                    db().commit()
                    flash('Document emailed to ' + recipient + '.', 'success')
                    return redirect(url_for('view_document', document_id=document_id))
        sent = db().execute('SELECT recipient,sent_at FROM document_emails WHERE document_id=? ORDER BY id DESC', (document_id,)).fetchall()
        return render_template('document_email.html', document=doc, sent=sent, tab='documents')

    @app.get('/employee/leave/history')
    @require('employee')
    def employee_leave_history():
        return render_template('leave_history.html', requests=leave_rows(user_id=g.user['id']),
                               admin_view=False, tab='leave')

    @app.route('/employee/leave', methods=['GET', 'POST'])
    @require('employee')
    def employee_leave():
        if request.method == 'POST':
            try:
                raw_start, raw_end = request.form.get('start_date', ''), request.form.get('end_date', '')
                try:
                    start, end = parse_calendar_date(raw_start), parse_calendar_date(raw_end)
                    raw_start, raw_end = start.isoformat(), end.isoformat()
                except ValueError:
                    raise ValueError('Enter valid dates in DD.MM.YYYY format.')
                if start < today():
                    raise ValueError('Leave must start today or in the future.')
                if end < start:
                    raise ValueError('End date must be on or after the start date.')
                notes = request.form.get('notes', '').strip()
                if len(notes) > 2000:
                    raise ValueError('Keep leave notes to 2,000 characters.')
                db().execute('BEGIN IMMEDIATE')
                overlap = db().execute("SELECT id FROM leave_requests WHERE user_id=? AND status IN ('pending','approved') AND start_date<=? AND end_date>=?", (g.user['id'], raw_end, raw_start)).fetchone()
                if overlap:
                    raise ValueError('These dates overlap a pending or approved leave request.')
                db().execute('INSERT INTO leave_requests(user_id,start_date,end_date,notes,requested_at) VALUES(?,?,?,?,?)',
                             (g.user['id'], raw_start, raw_end, notes, timestamp()))
                db().commit()
                flash('Annual leave request sent to admin for approval.', 'success')
                return redirect(url_for('employee_leave'))
            except ValueError as error:
                db().rollback()
                flash(str(error), 'error')
        return render_template('leave.html', requests=leave_rows(user_id=g.user['id']), admin_view=False, tab='leave')

    @app.get('/admin/leave')
    @require('admin')
    def admin_leave():
        archived = request.args.get('archived') == '1'
        return render_template('leave.html', requests=leave_rows(archived=archived), archived=archived, admin_view=True, tab='leave')

    @app.post('/admin/leave/<int:leave_id>/archive')
    @require('admin')
    def archive_leave(leave_id):
        restore = request.form.get('action') == 'restore'
        result = db().execute('UPDATE leave_requests SET archived_at=? WHERE id=?', (None if restore else timestamp(),leave_id))
        if not result.rowcount:
            abort(404)
        db().commit()
        flash('Leave request restored.' if restore else 'Leave request archived.', 'success')
        return redirect(url_for('admin_leave',archived='1' if restore else '0'))

    @app.route('/admin/leave/<int:leave_id>/delete', methods=['GET','POST'])
    @require('admin')
    def delete_leave(leave_id):
        if request.method == 'POST':
            if request.form.get('confirm_delete') != 'yes':
                abort(400, 'Confirm deletion before continuing.')
            db().execute('BEGIN IMMEDIATE')
        item = db().execute('SELECT l.*,u.first_name,u.last_name FROM leave_requests l JOIN users u ON u.id=l.user_id WHERE l.id=?', (leave_id,)).fetchone()
        if not item:
            db().rollback()
            abort(404)
        if request.method == 'POST':
            if request.form.get('expected_status') != item['status']:
                db().rollback()
                flash('The leave decision changed. Review it again before deleting.', 'error')
                return redirect(url_for('delete_leave',leave_id=leave_id))
            db().execute('DELETE FROM leave_requests WHERE id=?',(leave_id,))
            db().commit()
            flash('Leave request permanently deleted.', 'success')
            return redirect(url_for('admin_leave',archived='1' if item['archived_at'] else '0'))
        return render_template('delete_leave.html',item=item,tab='leave')

    @app.post('/admin/leave/<int:leave_id>/decision')
    @require('admin')
    def decide_leave(leave_id):
        decision = request.form.get('decision')
        notes = request.form.get('admin_notes', '').strip()
        if decision not in ('approved', 'rejected') or len(notes) > 2000:
            abort(400, 'Choose Approve or Disapprove and keep comments to 2,000 characters.')
        if not db().execute('SELECT id FROM leave_requests WHERE id=?', (leave_id,)).fetchone():
            abort(404)
        result = db().execute("UPDATE leave_requests SET status=?,admin_notes=?,decided_at=?,decided_by=? WHERE id=? AND status='pending'",
                              (decision, notes, timestamp(), g.user['id'], leave_id))
        db().commit()
        if result.rowcount:
            flash('Annual leave approved.' if decision == 'approved' else 'Annual leave disapproved.', 'success')
        else:
            flash('This request has already been reviewed. Refresh to see the decision.', 'error')
        return redirect(url_for('admin_leave'))

    @app.get('/admin/settings')
    @require('admin')
    def admin_settings():
        return render_template('settings.html', tab='settings')

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error_page(error):
        return render_template('error.html', message=error.description), error.code

    from blocktexx import register_blocktexx
    register_blocktexx(app, db, require)
    from blocktexx_public_questions import register_public_questions
    register_public_questions(app, db, require)
    from blocktexx_quotes import register_quotes
    register_quotes(app, db, require)
    from site_tour import register_site_tour
    register_site_tour(app, require)
    from binflow import register_binflow
    @app.get('/binflow/driver/scan-session')
    def bf_scan_session():
        from binflow_permissions import has_binflow_access
        if not has_binflow_access(g.user) or getattr(g, 'bf_demo_token', None):
            abort(403)
        return {'owner': str(g.user['id']), 'csrf': csrf_token()}, 200, {'Cache-Control': 'no-store'}

    register_binflow(app, db, require)
    from binflow_day_reset import register as register_day_reset
    register_day_reset(app, db, require)
    import fleet_assets
    with app.app_context(), db() as fleet_conn:
        fleet_assets.migrate(fleet_conn)
    fleet_assets.register(app,db,require,timestamp)
    from binflow_lunch import register_lunch
    register_lunch(app, db)
    register_induction(app, db, require)
    register_onboarding(app, db, require)
    from onboarding_sms import register_onboarding_sms
    register_onboarding_sms(app, db, require)
    from employee_credentials import register_credentials
    register_credentials(app, db, require, today)
    from traxpress import register_traxpress
    register_traxpress(app, db, require)
    from database_backups import register as register_backups
    register_backups(app)
    return app


def valid_email(value):
    return bool(re.fullmatch(r'[^\s@<>\r\n]+@[^\s@<>\r\n]+\.[^\s@<>\r\n]+', value)) and len(value) <= 200


def decimal_units(raw, label, maximum):
    try:
        value = Decimal(raw)
        if not value.is_finite() or value < 0 or value > maximum or value * 100 != (value * 100).to_integral_value():
            raise ValueError()
        return int(value * 100)
    except (InvalidOperation, ValueError):
        raise ValueError(f'{label} must be between 0 and {maximum:,}, with up to two decimal places.')


def parse_calendar_date(value):
    value = value.strip()
    if re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', value):
        day, month, year = map(int, value.split('.'))
        return date(year, month, day)
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return date.fromisoformat(value)
    raise ValueError('Use DD.MM.YYYY.')


def display_date(value):
    if not value:
        return '—'
    if isinstance(value, date):
        return value.strftime('%d.%m.%Y')
    try:
        return parse_calendar_date(str(value)[:10]).strftime('%d.%m.%Y')
    except ValueError:
        return str(value)


def display_datetime(value):
    if not value:
        return '—'
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo:
            parsed = parsed.astimezone(ZoneInfo('Australia/Brisbane'))
        return parsed.strftime('%d.%m.%Y · %H:%M')
    except ValueError:
        return display_date(value)


def group_timesheets(sheets):
    groups = {}
    for sheet in sheets:
        start, end, label = saved_period(sheet)
        key = (sheet['week_end'], start.isoformat(), label)
        group = groups.setdefault(key, dict(ending=end, start=start, label=label,
                                  sheets=[], total_units=0, total_cents=0, submitted=0))
        group['sheets'].append(sheet)
        group['total_units'] += sheet['total_units'] or 0
        group['total_cents'] += sheet['total_cents'] or 0
        group['submitted'] += sheet['status']=='submitted'
    return [groups[key] for key in sorted(groups, reverse=True)]
