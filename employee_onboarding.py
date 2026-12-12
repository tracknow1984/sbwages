"""Private employee onboarding, saved drafts and explicit management release.

Only employees explicitly enrolled here are gated. Existing staff workflows and
the independently versioned handbook signatures remain unchanged.
"""
import base64
import hashlib
import hmac
import io
import json
import re
import secrets
import sqlite3
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, flash, g, redirect, render_template, request, send_file, session, url_for
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer

from document_uploads import read_document
from employee_induction import EDITION

SCHEMA = """
CREATE TABLE IF NOT EXISTS employee_onboardings (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
 status TEXT NOT NULL DEFAULT 'in_progress' CHECK(status IN ('in_progress','submitted','changes_requested','approved')),
 role_title TEXT NOT NULL, employment_type TEXT NOT NULL, location TEXT NOT NULL,
 start_date TEXT NOT NULL, rate_cents INTEGER NOT NULL CHECK(rate_cents>=0),
 ordinary_hours TEXT NOT NULL, supervisor TEXT NOT NULL DEFAULT '',
 site_address TEXT NOT NULL DEFAULT '', start_time TEXT NOT NULL DEFAULT '',
 profile_json TEXT NOT NULL DEFAULT '{}', payroll_encrypted BLOB,
 video_ack_at TEXT, video_reference TEXT,
 revision INTEGER NOT NULL DEFAULT 1, created_by INTEGER NOT NULL REFERENCES users(id),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, submitted_at TEXT,
 approved_at TEXT, approved_by INTEGER REFERENCES users(id),
 management_reason TEXT NOT NULL DEFAULT '', management_checks TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS onboarding_uploads (
 id INTEGER PRIMARY KEY, onboarding_id INTEGER NOT NULL REFERENCES employee_onboardings(id),
 document_id INTEGER NOT NULL REFERENCES documents(id), category TEXT NOT NULL,
 digest TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 uploaded_at TEXT NOT NULL, uploaded_by INTEGER NOT NULL REFERENCES users(id),
 request_key TEXT NOT NULL, UNIQUE(onboarding_id,request_key)
);
CREATE TABLE IF NOT EXISTS onboarding_submissions (
 id INTEGER PRIMARY KEY, onboarding_id INTEGER NOT NULL REFERENCES employee_onboardings(id),
 revision INTEGER NOT NULL, signature TEXT NOT NULL, consent TEXT NOT NULL,
 snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(onboarding_id,revision)
);
CREATE TABLE IF NOT EXISTS onboarding_audit (
 id INTEGER PRIMARY KEY, onboarding_id INTEGER NOT NULL REFERENCES employee_onboardings(id),
 actor_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL,
 detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS onboarding_audit_by_record ON onboarding_audit(onboarding_id,id);
CREATE TRIGGER IF NOT EXISTS onboarding_submission_immutable
BEFORE UPDATE ON onboarding_submissions
BEGIN SELECT RAISE(ABORT,'Submitted onboarding records are immutable.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_submission_no_delete
BEFORE DELETE ON onboarding_submissions
BEGIN SELECT RAISE(ABORT,'Submitted onboarding records are immutable.'); END;
"""

STATES = ('ACT', 'NSW', 'NT', 'QLD', 'SA', 'TAS', 'VIC', 'WA')
PORTAL_STATES = ('ACT', 'NSW', 'QLD', 'SA', 'VIC', 'WA')
EMPLOYMENT_TYPES = {'permanent_full_time': 'Permanent full-time',
                    'permanent_part_time': 'Permanent part-time', 'casual': 'Casual'}
MANAGEMENT = (
    ('licences', 'Original licences, restrictions and required authorisations verified'),
    ('work_rights', 'Work rights verified by authorised staff'),
    ('site_induction', 'Site, emergency and traffic induction completed'),
    ('practical_training', 'Practical training, systems instruction and equipment issue completed'),
    ('policies', 'Current Fair Work Information Statement, policies and notices supplied'),
    ('payroll', 'Employment conditions, payroll and superannuation arrangements confirmed'),
)
VIDEO_REFERENCE = 'https://www.youtube-nocookie.com/embed/9-bb8wkp5aU'
FINAL_CONSENT = ('I confirm that the information I have supplied is accurate and that I have personally '
                 'completed the required acknowledgements. I consent to this electronic submission '
                 'being recorded with my name and the date. I understand management must verify my '
                 'documents and complete the practical induction before authorising independent work.')
EDITABLE = ('in_progress', 'changes_requested')
ONBOARDING_ENDPOINTS = {
    'employee_onboarding', 'employee_onboarding_upload', 'onboarding_upload_file',
    'onboarding_induction_start', 'onboarding_submission_receipt',
    'onboarding_handbook_file',
    'onboarding_document_file', 'onboarding_document_sign', 'onboarding_document_receipt',
}
PUBLIC_AND_INDUCTION = {
    None, 'static', 'health', 'login', 'logout', 'activate', 'employee_induction',
    'employee_handbook', 'induction_record', 'bf_lunch_worker',
}


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def onboarding_pending(conn, user_id):
    return conn.execute("SELECT 1 FROM employee_onboardings WHERE user_id=? AND status<>'approved'",
                        (user_id,)).fetchone() is not None


def enforce_onboarding(db):
    if not g.user or g.user['role'] != 'employee' or request.endpoint in ONBOARDING_ENDPOINTS | PUBLIC_AND_INDUCTION:
        return None
    if not onboarding_pending(db(), g.user['id']):
        return None
    target = url_for('employee_onboarding')
    if request.is_json or request.accept_mimetypes.best == 'application/json':
        return {'ok': False, 'onboarding_url': target,
                'message': 'Complete onboarding and management approval before starting work.'}, 428
    return redirect(target, code=303 if request.method not in ('GET', 'HEAD') else 302)


def _cipher(app):
    secret = app.config['SECRET_KEY']
    if isinstance(secret, str):
        secret = secret.encode()
    key = hmac.new(secret, b'sb-empire-onboarding-payroll-v1', hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def payroll_value(app, record):
    if not record['payroll_encrypted']:
        return {}
    try:
        return json.loads(_cipher(app).decrypt(bytes(record['payroll_encrypted'])))
    except (InvalidToken, ValueError, TypeError):
        # Never silently replace unreadable bank details with empty values.
        abort(503, 'Payroll details could not be opened. Contact the administrator before making changes.')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _name(person):
    return ' '.join((person['first_name'] + ' ' + person['last_name']).split())


def _text(form, name, maximum=200):
    value = form.get(name, '').strip()
    if len(value) > maximum:
        raise ValueError(f'{name.replace("_", " ").capitalize()} must be {maximum} characters or fewer.')
    return value


def _email(value):
    return bool(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value)) and len(value) <= 200


def _phone(value):
    return bool(re.fullmatch(r'[+0-9(). \-]+', value)) and 7 <= sum(c.isdigit() for c in value) <= 15


def _date(value, label, required=False):
    if not value and not required:
        return ''
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ValueError(f'Enter a valid {label}.')


def profile_value(record, person):
    base = {key: person.get(key, '') for key in ('mobile', 'email', 'emergency_name', 'emergency_email',
            'emergency_phone', 'licence_number', 'licence_state', 'licence_expiry', 'licence_class')}
    base.update(json.loads(record['profile_json']))
    return base


def _full_name_matches(value, person):
    return ' '.join(value.split()).casefold() == _name(person).casefold()


def register_onboarding(app, db, require):
    app.config['ONBOARDING_ENDPOINTS'] = tuple(ONBOARDING_ENDPOINTS)
    with app.app_context():
        db().executescript(SCHEMA)

    from onboarding_documents import document_rows, document_status, register_onboarding_documents
    register_onboarding_documents(app, db, require)

    def audit(conn, record_id, action, detail=''):
        conn.execute('INSERT INTO onboarding_audit(onboarding_id,actor_id,action,detail,created_at) VALUES(?,?,?,?,?)',
                     (record_id, g.user['id'], action, detail, utcnow()))

    def get_record(record_id=None, own=False):
        if own:
            row = db().execute('SELECT * FROM employee_onboardings WHERE user_id=?', (g.user['id'],)).fetchone()
        else:
            row = db().execute('SELECT * FROM employee_onboardings WHERE id=?', (record_id,)).fetchone()
        if not row:
            abort(404, 'No onboarding record is assigned to this account.')
        record = dict(row)
        person = dict(db().execute('SELECT * FROM users WHERE id=?', (record['user_id'],)).fetchone())
        return record, person

    def expected_revision(record):
        if request.form.get('revision', type=int) != record['revision']:
            abort(409, 'This onboarding record changed. Reopen the page before saving or signing.')

    def editable(record):
        if record['status'] not in EDITABLE:
            abort(409, 'This submission is locked for review. Ask admin to return it for changes.')

    def uploads_for(record):
        return [dict(row) for row in db().execute('''SELECT o.*,d.filename,d.mime_type,d.title
            FROM onboarding_uploads o JOIN documents d ON d.id=o.document_id
            WHERE o.onboarding_id=? AND o.active=1 ORDER BY o.id''', (record['id'],))]

    def handbook_for(record):
        edition = db().execute('SELECT version,terms FROM handbook_editions WHERE version=?', (EDITION,)).fetchone()
        signature = db().execute('SELECT id,signature,signed_at FROM handbook_signatures WHERE user_id=? AND version=?',
                                 (record['user_id'], EDITION)).fetchone()
        terms = json.loads(edition['terms']) if edition else {'items': [], 'consent': ''}
        return {'available': bool(edition), 'version': EDITION, 'signed': dict(signature) if signature else None,
                'terms': terms['items'], 'consent': terms['consent'],
                'pdf_url': url_for('onboarding_handbook_file', onboarding_id=record['id']),
                'receipt_url': url_for('induction_record', record_id=signature['id']) if signature else None,
                'video_url': VIDEO_REFERENCE}

    def readiness(record, person, profile, payroll):
        missing = []
        required = ('mobile', 'email', 'address', 'suburb', 'state', 'postcode',
                    'emergency_name', 'emergency_relationship', 'emergency_phone')
        details = all(profile.get(k, '').strip() for k in required)
        details = details and _email(profile.get('email', '')) and _phone(profile.get('mobile', ''))
        details = details and _phone(profile.get('emergency_phone', '')) and profile.get('state') in STATES
        details = details and bool(re.fullmatch(r'\d{4}', profile.get('postcode', '')))
        bank_ready = all(payroll.get(k, '').strip() for k in ('account_name', 'bsb', 'account_number'))
        bank_ready = bank_ready and bool(re.fullmatch(r'\d{6}', payroll.get('bsb', '')))
        bank_ready = bank_ready and bool(re.fullmatch(r'\d{5,10}', payroll.get('account_number', '')))
        super_ready = payroll.get('super_choice') == 'employer_followup' or (
            payroll.get('super_choice') == 'choice' and bool(payroll.get('super_fund', '').strip()))
        details = bool(details and bank_ready and super_ready)
        if not details:
            missing.append('Complete personal, emergency, bank and superannuation details.')
        driver = person['business_role'] == 'driver' or 'driver' in person.get('extra_business_roles', '').split(',')
        licences = True
        if driver:
            licences = all(profile.get(k, '').strip() for k in ('licence_number', 'licence_state', 'licence_expiry', 'licence_class'))
            try:
                first_day = max(date.fromisoformat(record['start_date']), datetime.now(ZoneInfo('Australia/Brisbane')).date())
                licences = bool(licences and profile['licence_state'] in STATES and date.fromisoformat(profile['licence_expiry']) >= first_day)
            except (ValueError, KeyError):
                licences = False
        if not licences:
            missing.append('Complete a driver licence valid for the commencement date and current day.')
        uploads = uploads_for(record)
        uploaded = {item['category'] for item in uploads}
        files_ready = not driver or {'licence_front', 'licence_back'}.issubset(uploaded)
        if not files_ready:
            missing.append('Upload the front and back of the driver licence.')
        handbook = handbook_for(record)
        handbook_ready = bool(handbook['available'] and handbook['signed'])
        if not handbook_ready:
            missing.append('Sign the current employee handbook in My induction.' if handbook['available'] else
                           'Admin must make the current employee handbook available.')
        video_ready = bool(record['video_ack_at'] and record['video_reference'] == VIDEO_REFERENCE)
        if not video_ready:
            missing.append('Acknowledge the warehouse induction video after viewing it.')
        documents = document_status(db(), record['id'])
        agreement_ready = bool(documents['agreement_ready'])
        assigned_documents = document_rows(db(), record['id'])
        agreement_signed = any(item['active'] and item['kind'] == 'agreement' and item['signed'] for item in assigned_documents)
        if not agreement_ready:
            missing.append('Awaiting the final employment agreement from admin.')
        if documents['pending_required']:
            missing.append('Read and sign each required assigned document.')
        checks = dict(details=details, licences=bool(licences), uploads=bool(files_ready), handbook=handbook_ready,
                      video=video_ready, agreement=agreement_signed, documents=bool(documents['all_signed']),
                      ready=not missing, blockers=missing)
        return checks

    def context(record, person):
        profile = profile_value(record, person)
        payroll = payroll_value(app, record)
        return dict(record=record, person=person, profile=profile, payroll=payroll,
                    docs=document_rows(db(), record['id']), uploads=uploads_for(record),
                    handbook=handbook_for(record), checks=readiness(record, person, profile, payroll),
                    management=MANAGEMENT, management_values=json.loads(record['management_checks']),
                    employment_types=EMPLOYMENT_TYPES, states=STATES, final_consent=FINAL_CONSENT,
                    full_name=_name(person), upload_key=secrets.token_urlsafe(24),
                    submission=db().execute('SELECT * FROM onboarding_submissions WHERE onboarding_id=? ORDER BY id DESC LIMIT 1',
                                             (record['id'],)).fetchone())

    def detail_response(record_id, invite_link=None, invite_expires_at=None):
        record, person = get_record(record_id)
        values = context(record, person)
        values.update(company_docs=[dict(row) for row in db().execute('''SELECT d.id,d.filename,d.mime_type,
            f.name AS folder_name FROM company_documents d JOIN company_document_folders f ON f.id=d.folder_id
            ORDER BY f.name,d.filename,d.id DESC''')],
            events=[dict(row) for row in db().execute('''SELECT a.*,u.first_name,u.last_name FROM onboarding_audit a
                JOIN users u ON u.id=a.actor_id WHERE onboarding_id=? ORDER BY a.id DESC LIMIT 60''', (record_id,))],
            invite_link=invite_link, invite_expires_at=invite_expires_at, tab='staff')
        return render_template('onboarding_detail.html', **values)

    @app.get('/admin/onboarding')
    @require('admin')
    def admin_onboarding():
        rows = [dict(row) for row in db().execute('''SELECT o.*,u.first_name,u.last_name,u.email,u.username,
             u.working_state,u.status AS account_status FROM employee_onboardings o JOIN users u ON u.id=o.user_id
             ORDER BY (o.status='submitted') DESC,o.updated_at DESC,o.id DESC''')]
        counts = {key: sum(row['status'] == key for row in rows) for key in (*EDITABLE, 'submitted', 'approved')}
        return render_template('onboarding_list.html', rows=rows, counts=counts, tab='staff')

    @app.route('/admin/onboarding/new', methods=['GET', 'POST'])
    @require('admin')
    def admin_onboarding_new():
        people = [dict(row) for row in db().execute('''SELECT u.id,u.first_name,u.last_name,u.email,u.username
           FROM users u WHERE u.role='employee' AND u.status='active'
           AND NOT EXISTS(SELECT 1 FROM employee_onboardings o WHERE o.user_id=u.id)
           ORDER BY u.first_name,u.last_name''')]
        form = dict(request.form if request.method == 'POST' else request.args)
        if request.method == 'POST':
            try:
                role_title = _text(request.form, 'role_title')
                location = _text(request.form, 'location')
                employment_type = request.form.get('employment_type', '')
                start = _date(_text(request.form, 'start_date'), 'commencement date', required=True)
                rate = Decimal(request.form.get('rate', ''))
                hours = Decimal(request.form.get('ordinary_hours', ''))
                if not role_title or not location or employment_type not in EMPLOYMENT_TYPES:
                    raise ValueError('Enter the position, location and employment type.')
                if not rate.is_finite() or not 0 < rate <= 1000 or rate.as_tuple().exponent < -2:
                    raise ValueError('Enter a valid hourly rate with up to two decimal places.')
                if not hours.is_finite() or not 0 < hours <= 80 or hours.as_tuple().exponent < -2:
                    raise ValueError('Enter valid ordinary weekly hours.')
                supervisor = _text(request.form, 'supervisor')
                site_address = _text(request.form, 'site_address', 500)
                start_time = _text(request.form, 'start_time', 5)
                if start_time and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', start_time):
                    raise ValueError('Enter a valid first-day start time.')
                conn = db()
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    existing = request.form.get('existing_user_id', '').strip()
                    if existing:
                        person = conn.execute("SELECT * FROM users WHERE id=? AND role='employee' AND status='active'", (existing,)).fetchone()
                        if not person:
                            raise ValueError('Choose an active employee.')
                        user_id = person['id']
                        if conn.execute('SELECT 1 FROM bf_workdays WHERE user_id=? AND finished_at IS NULL', (user_id,)).fetchone():
                            raise ValueError('Finish this employee’s active driver day before assigning onboarding.')
                    else:
                        first = _text(request.form, 'first_name')
                        last = _text(request.form, 'last_name')
                        email = _text(request.form, 'email').lower()
                        username = _text(request.form, 'username', 80).lower()
                        working_state = request.form.get('working_state', '')
                        business_role = request.form.get('business_role', '')
                        if not first or not last or not _email(email):
                            raise ValueError('Enter the employee’s full name and a valid email address.')
                        if not re.fullmatch(r'[a-z0-9._@+-]{3,80}', username):
                            raise ValueError('Enter a username of 3–80 letters, numbers or . _ @ + - characters.')
                        if working_state not in PORTAL_STATES or business_role not in ('driver', 'labour', 'contractor'):
                            raise ValueError('Choose a working state and an employee role.')
                        user_id = conn.execute('''INSERT INTO users(role,first_name,last_name,email,username,
                            rate_cents,status,business_role,working_state) VALUES('employee',?,?,?,?,?,'active',?,?)''',
                            (first,last,email,username,int(rate*100),business_role,working_state)).lastrowid
                    stamp = utcnow()
                    record_id = conn.execute('''INSERT INTO employee_onboardings(user_id,role_title,employment_type,
                       location,start_date,rate_cents,ordinary_hours,supervisor,site_address,start_time,
                       created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (user_id,role_title,employment_type,location,start,int(rate*100),str(hours),supervisor,
                        site_address,start_time,g.user['id'],stamp,stamp)).lastrowid
                    audit(conn,record_id,'Onboarding assigned','Operational access requires management approval.')
                flash('Live onboarding created. Add the final agreement and prepare the employee’s access link.', 'success')
                return redirect(url_for('admin_onboarding_detail',onboarding_id=record_id),code=303)
            except (ValueError, InvalidOperation, sqlite3.IntegrityError) as error:
                db().rollback()
                message = str(error) if isinstance(error, ValueError) else 'This employee, username or email already exists. Select their staff record instead.'
                flash(message, 'error')
        return render_template('onboarding_new.html',form=form,people=people,states=PORTAL_STATES,
                               employment_types=EMPLOYMENT_TYPES,tab='staff')

    @app.get('/admin/onboarding/<int:onboarding_id>')
    @require('admin')
    def admin_onboarding_detail(onboarding_id):
        return detail_response(onboarding_id)

    @app.post('/admin/onboarding/<int:onboarding_id>/invite')
    @require('admin')
    def admin_onboarding_invite(onboarding_id):
        conn = db()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            record, person = get_record(onboarding_id)
            expected_revision(record)
            if person['status'] != 'active' or record['status'] == 'approved':
                abort(409,'This onboarding record is not available for a setup link.')
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            expires_at = int(time.time()) + 24 * 3600
            expires_iso = datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
            conn.execute('DELETE FROM invitations WHERE user_id=?',(person['id'],))
            conn.execute('INSERT INTO invitations VALUES(?,?,?)',(digest,person['id'],expires_at))
            audit(conn,record['id'],'Setup link prepared',
                  f'Single-use password setup link; valid for 24 hours, expires {expires_iso}. No email sent.')
        origin = app.config.get('APP_URL','').rstrip('/')
        if not origin.startswith('https://'):
            origin = request.url_root.rstrip('/')
        link = origin + url_for('activate',token=token)
        return detail_response(onboarding_id,invite_link=link,invite_expires_at=expires_iso)

    @app.route('/employee/onboarding',methods=['GET','POST'])
    @require('employee')
    def employee_onboarding():
        record, person = get_record(own=True)
        step = request.args.get('step', request.form.get('step', 'welcome'))
        if step not in ('welcome','details','licences','documents','review'):
            step = 'welcome'
        errors = []
        attempted_profile = None
        attempted_payroll = None
        if request.method == 'POST':
            action = request.form.get('action')
            try:
                conn = db()
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    record, person = get_record(own=True)
                    expected_revision(record)
                    editable(record)
                    profile = profile_value(record,person)
                    payroll = payroll_value(app,record)
                    stamp = utcnow()
                    if action == 'save_details':
                        keys = ('preferred_name','mobile','email','address','suburb','state','postcode',
                                'emergency_name','emergency_relationship','emergency_phone','emergency_email')
                        additions = {key:_text(request.form,key,500 if key=='address' else 200) for key in keys}
                        attempted_profile = profile | additions
                        bank = {key:_text(request.form,key) for key in ('account_name','bsb','account_number',
                                'super_fund','super_member','super_choice')}
                        bank['bsb'] = re.sub(r'[\s-]','',bank['bsb'])
                        attempted_payroll = bank
                        for key in ('email','emergency_email'):
                            if additions[key] and not _email(additions[key]):
                                raise ValueError('Enter valid email addresses.')
                        if additions['email'] and conn.execute('SELECT 1 FROM users WHERE email=? AND id<>?',(additions['email'],person['id'])).fetchone():
                            raise ValueError('That email is already used by another staff account.')
                        for key in ('mobile','emergency_phone'):
                            if additions[key] and not _phone(additions[key]):
                                raise ValueError('Enter a valid mobile and emergency phone number.')
                        if additions['state'] and additions['state'] not in STATES:
                            raise ValueError('Choose a valid residential state or territory.')
                        if additions['postcode'] and not re.fullmatch(r'\d{4}',additions['postcode']):
                            raise ValueError('Enter a four-digit postcode.')
                        if bank['bsb'] and not re.fullmatch(r'\d{6}',bank['bsb']):
                            raise ValueError('Enter a six-digit BSB.')
                        if bank['account_number'] and not re.fullmatch(r'\d{5,10}',bank['account_number']):
                            raise ValueError('Enter a bank account number of 5–10 digits.')
                        if bank['super_choice'] not in ('','choice','employer_followup'):
                            raise ValueError('Choose a superannuation option.')
                        encrypted = _cipher(app).encrypt(_json(bank).encode())
                        conn.execute('''UPDATE employee_onboardings SET profile_json=?,payroll_encrypted=?,
                            revision=revision+1,updated_at=? WHERE id=?''',(_json(attempted_profile),encrypted,stamp,record['id']))
                        audit(conn,record['id'],'Personal and payroll details saved')
                        step='licences'
                    elif action == 'save_licences':
                        keys = ('licence_number','licence_state','licence_expiry','licence_class',
                                'licence_restrictions','forklift_number','forklift_expiry','other_training')
                        additions={key:_text(request.form,key,2000 if key=='other_training' else 200) for key in keys}
                        attempted_profile=profile|additions
                        if additions['licence_state'] and additions['licence_state'] not in STATES:
                            raise ValueError('Choose a valid licence state or territory.')
                        additions['licence_expiry']=_date(additions['licence_expiry'],'driver licence expiry date')
                        additions['forklift_expiry']=_date(additions['forklift_expiry'],'forklift licence expiry date')
                        conn.execute('UPDATE employee_onboardings SET profile_json=?,revision=revision+1,updated_at=? WHERE id=?',
                                     (_json(profile|additions),stamp,record['id']))
                        audit(conn,record['id'],'Licence details saved')
                        step='licences'
                    elif action == 'save_video':
                        if request.form.get('video_ack') != 'yes':
                            raise ValueError('Confirm you have watched the warehouse induction video before acknowledging it.')
                        questions=_text(request.form,'questions',3000)
                        profile['questions']=questions
                        conn.execute('''UPDATE employee_onboardings SET video_ack_at=?,video_reference=?,profile_json=?,
                           revision=revision+1,updated_at=? WHERE id=?''',(record['video_ack_at'] or stamp,VIDEO_REFERENCE,_json(profile),stamp,record['id']))
                        audit(conn,record['id'],'Warehouse video acknowledged',VIDEO_REFERENCE)
                        step='documents'
                    elif action == 'submit':
                        checks=readiness(record,person,profile,payroll)
                        if not checks['ready']:
                            raise ValueError(' '.join(checks['blockers']))
                        signature=' '.join(_text(request.form,'final_signature').split())
                        if request.form.get('final_consent')!='yes' or not signature or not _full_name_matches(signature,person):
                            raise ValueError('Read the declaration, consent and type your full account name to submit.')
                        documents=document_rows(conn,record['id'])
                        handbook=handbook_for(record)
                        snapshot={'employee_name':_name(person),'username':person['username'],'profile':profile,
                            'employment':{key:record[key] for key in ('role_title','employment_type','location','start_date','rate_cents','ordinary_hours')},
                            'handbook':{'version':handbook['version'],'signature_id':handbook['signed']['id']},
                            'documents':[{key:item.get(key) for key in ('id','title','kind','version_label','digest','signature','signed_at')}
                                         for item in documents if item['active']],
                            'uploads':[{key:item[key] for key in ('id','document_id','category','digest')} for item in uploads_for(record)],
                            'video':{'reference':record['video_reference'],'acknowledged_at':record['video_ack_at']},
                            'payroll_reference':'Stored separately with restricted access',
                            'payroll_digest':hashlib.sha256(bytes(record['payroll_encrypted'])).hexdigest()}
                        conn.execute('INSERT INTO onboarding_submissions(onboarding_id,revision,signature,consent,snapshot_json,created_at) VALUES(?,?,?,?,?,?)',
                                     (record['id'],record['revision'],signature,FINAL_CONSENT,_json(snapshot),stamp))
                        conn.execute("UPDATE employee_onboardings SET status='submitted',submitted_at=?,revision=revision+1,updated_at=? WHERE id=?",(stamp,stamp,record['id']))
                        audit(conn,record['id'],'Employee submitted onboarding','Awaiting management verification and approval.')
                        step='review'
                    else:
                        abort(400,'Choose an onboarding action.')
                flash('Onboarding submitted for management review.' if action=='submit' else 'Your details have been saved.', 'success')
                return redirect(url_for('employee_onboarding',step=step),code=303)
            except ValueError as error:
                db().rollback()
                errors=[str(error)]
                step={'save_details':'details','save_licences':'licences','save_video':'documents','submit':'review'}.get(action,step)
                record,person=get_record(own=True)
        values=context(record,person)
        if attempted_profile is not None:
            values['profile']=attempted_profile
        if attempted_payroll is not None:
            values['payroll']=attempted_payroll
        return render_template('onboarding_employee.html',**values,step=step,errors=errors,tab='onboarding')

    @app.post('/employee/onboarding/upload')
    @require('employee')
    def employee_onboarding_upload():
        category=request.form.get('category')
        if category not in ('licence_front','licence_back','qualification'):
            abort(400,'Choose a valid document category.')
        key=request.form.get('upload_key','')
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,80}',key):
            abort(400,'Reopen onboarding and select the file again.')
        upload=request.files.get('document')
        if not upload or not upload.filename:
            flash('Choose a document to upload.','error')
            return redirect(url_for('employee_onboarding',step='licences'),code=303)
        try:
            filename,mime,data=read_document(upload,app.config['DOCUMENT_MAX_BYTES'],verify_contents=True)
            if mime not in ('application/pdf','image/jpeg','image/png','image/webp'):
                raise ValueError('Use a PDF, JPG, PNG or WebP for onboarding documents.')
            conn=db()
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                record,person=get_record(own=True)
                existing=conn.execute('SELECT id FROM onboarding_uploads WHERE onboarding_id=? AND request_key=?',(record['id'],key)).fetchone()
                if existing:
                    return redirect(url_for('employee_onboarding',step='licences'),code=303)
                expected_revision(record)
                editable(record)
                if conn.execute('SELECT count(*) FROM onboarding_uploads WHERE onboarding_id=? AND active=1',(record['id'],)).fetchone()[0]>=20:
                    raise ValueError('Twenty onboarding files are already attached. Contact admin before adding more.')
                stamp=utcnow()
                if category in ('licence_front','licence_back'):
                    conn.execute('UPDATE onboarding_uploads SET active=0 WHERE onboarding_id=? AND category=?',(record['id'],category))
                doc_id=conn.execute('''INSERT INTO documents(user_id,title,filename,mime_type,data,uploaded_at)
                    VALUES(?,?,?,?,?,?)''',(person['id'],'Onboarding · '+category.replace('_',' '),filename,mime,data,stamp)).lastrowid
                conn.execute('''INSERT INTO onboarding_uploads(onboarding_id,document_id,category,digest,uploaded_at,uploaded_by,request_key)
                    VALUES(?,?,?,?,?,?,?)''',(record['id'],doc_id,category,hashlib.sha256(data).hexdigest(),stamp,person['id'],key))
                conn.execute('UPDATE employee_onboardings SET revision=revision+1,updated_at=? WHERE id=?',(stamp,record['id']))
                audit(conn,record['id'],'Employee document uploaded',category)
            flash('Document uploaded and saved to your staff record.','success')
        except ValueError as error:
            db().rollback()
            flash(str(error),'error')
        return redirect(url_for('employee_onboarding',step='licences'),code=303)

    @app.get('/employee/onboarding/files/<int:upload_id>')
    def onboarding_upload_file(upload_id):
        if not g.user:
            return redirect(url_for('login',audience='employee'))
        row=db().execute('''SELECT d.*,o.user_id AS owner_id FROM onboarding_uploads x
            JOIN employee_onboardings o ON o.id=x.onboarding_id JOIN documents d ON d.id=x.document_id
            WHERE x.id=?''',(upload_id,)).fetchone()
        if not row or (g.user['role']!='admin' and g.user['id']!=row['owner_id']):
            abort(404)
        return send_file(io.BytesIO(row['data']),mimetype=row['mime_type'],as_attachment=True,download_name=row['filename'])

    @app.get('/employee/onboarding/induction')
    @require('employee')
    def onboarding_induction_start():
        get_record(own=True)
        session['induction_return']=url_for('employee_onboarding',step='documents')
        return redirect(url_for('employee_induction'))

    @app.get('/onboarding/<int:onboarding_id>/handbook.pdf')
    def onboarding_handbook_file(onboarding_id):
        if not g.user:
            return redirect(url_for('login',audience='employee'))
        record,person=get_record(onboarding_id)
        if g.user['role']!='admin' and g.user['id']!=person['id']:
            abort(404)
        edition=db().execute('SELECT pdf FROM handbook_editions WHERE version=?',(EDITION,)).fetchone()
        if not edition:
            abort(404,'The current handbook is not available.')
        return send_file(io.BytesIO(edition['pdf']),mimetype='application/pdf',as_attachment=True,
                         download_name=f'SB-Empire-Employee-Handbook-{EDITION}.pdf')

    @app.post('/admin/onboarding/<int:onboarding_id>/review')
    @require('admin')
    def admin_onboarding_review(onboarding_id):
        conn=db()
        try:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                record,person=get_record(onboarding_id)
                expected_revision(record)
                if record['status']!='submitted':
                    abort(409,'Only an employee-submitted onboarding record can be reviewed.')
                if person['status']!='active':
                    abort(409,'Restore this staff account before approving onboarding.')
                action=request.form.get('action')
                stamp=utcnow()
                if action=='request_changes':
                    reason=_text(request.form,'reason',3000)
                    if not reason:
                        raise ValueError('Explain the changes required so the employee knows what to update.')
                    conn.execute("UPDATE employee_onboardings SET status='changes_requested',management_reason=?,revision=revision+1,updated_at=? WHERE id=?",(reason,stamp,record['id']))
                    audit(conn,record['id'],'Changes requested',reason)
                    flash('Changes requested. The employee can update and resubmit.','success')
                elif action=='approve':
                    checks=set(request.form.getlist('check'))
                    if checks!={key for key,label in MANAGEMENT}:
                        raise ValueError('Complete every management verification before approving independent work.')
                    profile=profile_value(record,person)
                    payroll=payroll_value(app,record)
                    ready=readiness(record,person,profile,payroll)
                    if not ready['ready']:
                        raise ValueError(' '.join(ready['blockers']))
                    if conn.execute('SELECT 1 FROM users WHERE email=? AND id<>?',(profile['email'],person['id'])).fetchone():
                        raise ValueError('The supplied email belongs to another staff account. Return this submission for correction.')
                    columns=('mobile','email','emergency_name','emergency_email','emergency_phone',
                             'licence_number','licence_state','licence_expiry','licence_class')
                    conn.execute('UPDATE users SET '+','.join(f'{key}=?' for key in columns)+',rate_cents=? WHERE id=?',
                                 (*[profile.get(key,'') for key in columns],record['rate_cents'],person['id']))
                    conn.execute('''UPDATE employee_onboardings SET status='approved',approved_at=?,approved_by=?,
                       management_checks=?,management_reason='',revision=revision+1,updated_at=? WHERE id=?''',
                       (stamp,g.user['id'],_json({key:True for key in checks}),stamp,record['id']))
                    audit(conn,record['id'],'Onboarding approved','Management checks completed; employee operational access released.')
                    flash('Onboarding approved. The employee can now access their assigned work areas.','success')
                else:
                    abort(400,'Choose Approve or Request changes.')
        except ValueError as error:
            db().rollback()
            flash(str(error),'error')
        return redirect(url_for('admin_onboarding_detail',onboarding_id=onboarding_id),code=303)

    @app.get('/onboarding/submissions/<int:submission_id>/receipt.pdf')
    def onboarding_submission_receipt(submission_id):
        if not g.user:
            return redirect(url_for('login',audience='employee'))
        row=db().execute('''SELECT s.*,o.user_id FROM onboarding_submissions s JOIN employee_onboardings o
             ON o.id=s.onboarding_id WHERE s.id=?''',(submission_id,)).fetchone()
        if not row or (g.user['role']!='admin' and g.user['id']!=row['user_id']):
            abort(404)
        snapshot=json.loads(row['snapshot_json'])
        out=io.BytesIO()
        styles=getSampleStyleSheet()
        def p(text,style='BodyText'):
            return Paragraph(escape(str(text)),styles[style])
        story=[Image(str(Path(__file__).parent/'static/sb-empire-header.webp'),width=58*mm,height=23*mm,hAlign='LEFT'),
               p('Employee onboarding submission','Title'),p(snapshot['employee_name'],'Heading2'),
               p('Submitted electronically: '+row['created_at']),p('Employee account: '+snapshot['username']),
               p('Submission record: '+str(row['id'])+' · Revision '+str(row['revision'])),Spacer(1,5*mm)]
        for key,label in [('role_title','Position'),('location','Location'),('start_date','Commencement date')]:
            story.append(p(label+': '+snapshot['employment'][key]))
        story.extend([p('Handbook and document record','Heading2'),
            p('Employee handbook edition '+snapshot['handbook']['version']+' · Signature record '+str(snapshot['handbook']['signature_id']))])
        for doc in snapshot['documents']:
            story.extend([p(doc['title']+' · '+doc['version_label'],'Heading3'),
                p('SHA-256: '+doc['digest']),p('Signed by '+str(doc['signature'])+' at '+str(doc['signed_at']))])
        story.extend([p('Warehouse video acknowledgement: '+str(snapshot['video']['acknowledged_at'])),
            p('Employee declaration','Heading2'),p(row['consent']),p('Signed by '+row['signature']),
            p('This records the employee submission. Management verification and practical induction are recorded separately.')])
        SimpleDocTemplate(out,pagesize=A4,leftMargin=20*mm,rightMargin=20*mm,topMargin=15*mm,bottomMargin=15*mm).build(story)
        out.seek(0)
        return send_file(out,mimetype='application/pdf',as_attachment=True,download_name=f'SB-Empire-Onboarding-{submission_id}.pdf')
