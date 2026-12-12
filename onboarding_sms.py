"""Private staged onboarding invitations for employees contacted by SMS.

No employee account or substitute email address is created until the recipient
uses the one-time link and provides their own email and password.
"""
import hashlib
import json
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from flask import abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from employee_onboarding import EMPLOYMENT_TYPES, PORTAL_STATES, _date, _email, _json, _text, utcnow


INVITATION_SECONDS = 24 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS onboarding_sms_invitations (
 id INTEGER PRIMARY KEY,
 payload_json TEXT NOT NULL,
 username TEXT NOT NULL COLLATE NOCASE,
 token_hash TEXT NOT NULL UNIQUE,
 expires_at INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','claimed','revoked')),
 revision INTEGER NOT NULL DEFAULT 1,
 created_by INTEGER NOT NULL REFERENCES users(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 claimed_at TEXT,
 claimed_user_id INTEGER REFERENCES users(id),
 onboarding_id INTEGER REFERENCES employee_onboardings(id),
 revoked_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS onboarding_sms_pending_username
 ON onboarding_sms_invitations(username) WHERE status='pending';
CREATE TABLE IF NOT EXISTS onboarding_sms_audit (
 id INTEGER PRIMARY KEY,
 invitation_id INTEGER NOT NULL REFERENCES onboarding_sms_invitations(id),
 actor_id INTEGER NOT NULL REFERENCES users(id),
 action TEXT NOT NULL,
 detail TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS onboarding_sms_payload_immutable
BEFORE UPDATE ON onboarding_sms_invitations
WHEN NEW.payload_json IS NOT OLD.payload_json
 OR NEW.username IS NOT OLD.username
 OR NEW.created_by IS NOT OLD.created_by
 OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT,'Staged employee and employment details are immutable.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_sms_terminal_immutable
BEFORE UPDATE ON onboarding_sms_invitations WHEN OLD.status<>'pending'
BEGIN SELECT RAISE(ABORT,'Claimed or revoked invitations cannot be changed.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_sms_no_delete
BEFORE DELETE ON onboarding_sms_invitations
BEGIN SELECT RAISE(ABORT,'Revoke pending invitations instead of deleting their history.'); END;
"""


def _payload(form):
    values = {key: _text(form, key) for key in ('first_name', 'last_name', 'role_title', 'location', 'supervisor')}
    values['username'] = _text(form, 'username', 80).lower()
    values['working_state'] = form.get('working_state', '')
    values['business_role'] = form.get('business_role', '')
    values['employment_type'] = form.get('employment_type', '')
    values['start_date'] = _date(_text(form, 'start_date'), 'commencement date', required=True)
    values['site_address'] = _text(form, 'site_address', 500)
    values['start_time'] = _text(form, 'start_time', 5)
    if not values['first_name'] or not values['last_name']:
        raise ValueError('Enter the employee’s full name.')
    if not re.fullmatch(r'[a-z0-9._@+-]{3,80}', values['username']):
        raise ValueError('Enter a username of 3–80 letters, numbers or . _ @ + - characters.')
    if values['working_state'] not in PORTAL_STATES or values['business_role'] not in ('driver', 'labour', 'contractor'):
        raise ValueError('Choose a working state and an employee role.')
    if not values['role_title'] or not values['location'] or values['employment_type'] not in EMPLOYMENT_TYPES:
        raise ValueError('Enter the position, location and employment type.')
    try:
        rate = Decimal(form.get('rate', ''))
        hours = Decimal(form.get('ordinary_hours', ''))
    except InvalidOperation:
        raise ValueError('Enter a valid hourly rate and ordinary weekly hours.')
    if not rate.is_finite() or not 0 < rate <= 1000 or rate.as_tuple().exponent < -2:
        raise ValueError('Enter a valid hourly rate with up to two decimal places.')
    if not hours.is_finite() or not 0 < hours <= 80 or hours.as_tuple().exponent < -2:
        raise ValueError('Enter valid ordinary weekly hours.')
    if values['start_time'] and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', values['start_time']):
        raise ValueError('Enter a valid first-day start time.')
    values['rate_cents'] = int(rate * 100)
    values['ordinary_hours'] = str(hours)
    return values


def _view(row):
    result = dict(row)
    result.pop('token_hash', None)
    result['payload'] = json.loads(result.pop('payload_json'))
    result['full_name'] = ' '.join((result['payload']['first_name'] + ' ' + result['payload']['last_name']).split())
    result['display_status'] = ('expired' if result['status'] == 'pending' and result['expires_at'] <= int(time.time())
                                else result['status'])
    result['expires_iso'] = datetime.fromtimestamp(result['expires_at'], timezone.utc).isoformat()
    return result


def register_onboarding_sms(app, db, require):
    with app.app_context():
        db().executescript(SCHEMA)

    def audit(conn, invitation_id, actor_id, action, detail=''):
        conn.execute('''INSERT INTO onboarding_sms_audit
            (invitation_id,actor_id,action,detail,created_at) VALUES(?,?,?,?,?)''',
            (invitation_id, actor_id, action, detail, utcnow()))

    def get_invitation(invitation_id):
        row = db().execute('SELECT * FROM onboarding_sms_invitations WHERE id=?', (invitation_id,)).fetchone()
        if not row:
            abort(404, 'No staged onboarding invitation was found.')
        return row

    def expected_pending(row):
        if request.form.get('revision', type=int) != row['revision']:
            abort(409, 'This invitation changed. Reopen it before making changes.')
        if row['status'] != 'pending':
            abort(409, 'Only pending invitations can be changed.')

    def new_link():
        token = secrets.token_urlsafe(32)
        return token, hashlib.sha256(token.encode()).hexdigest(), int(time.time()) + INVITATION_SECONDS

    def link_url(token):
        origin = app.config.get('APP_URL', '').rstrip('/')
        if not origin.startswith('https://'):
            origin = request.url_root.rstrip('/')
        return origin + url_for('onboarding_sms_start', token=token)

    def detail_response(invitation_id, token=None):
        item = _view(get_invitation(invitation_id))
        events = [dict(row) for row in db().execute('''SELECT a.*,u.first_name,u.last_name
            FROM onboarding_sms_audit a JOIN users u ON u.id=a.actor_id
            WHERE a.invitation_id=? ORDER BY a.id DESC''', (invitation_id,))]
        return render_template('onboarding_sms_detail.html', invitation=item, payload=item['payload'],
                               full_name=item['full_name'], events=events,
                               invite_link=link_url(token) if token else None,
                               invite_expires_at=item['expires_iso'], tab='staff')

    @app.get('/admin/onboarding/sms')
    @require('admin')
    def admin_onboarding_sms():
        rows = [_view(row) for row in db().execute('SELECT * FROM onboarding_sms_invitations ORDER BY id DESC')]
        return render_template('onboarding_sms_list.html', rows=rows, tab='staff')

    @app.route('/admin/onboarding/sms/new', methods=['GET', 'POST'])
    @require('admin')
    def admin_onboarding_sms_new():
        form = dict(request.form if request.method == 'POST' else request.args)
        errors = []
        if request.method == 'POST':
            try:
                payload = _payload(request.form)
                conn = db()
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('SELECT 1 FROM users WHERE username=?', (payload['username'],)).fetchone():
                        raise ValueError('That username already belongs to a staff account. Use their existing staff record.')
                    if conn.execute("SELECT 1 FROM onboarding_sms_invitations WHERE username=? AND status='pending'",
                                    (payload['username'],)).fetchone():
                        raise ValueError('A pending invitation already uses that username. Open it to prepare a replacement link.')
                    token, digest, expires_at = new_link()
                    stamp = utcnow()
                    invitation_id = conn.execute('''INSERT INTO onboarding_sms_invitations
                        (payload_json,username,token_hash,expires_at,created_by,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?)''',
                        (_json(payload), payload['username'], digest, expires_at, g.user['id'], stamp, stamp)).lastrowid
                    expires_iso = datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
                    audit(conn, invitation_id, g.user['id'], '24-hour SMS setup link prepared',
                          f'Expires {expires_iso}. Employee supplies their email and password when using the link. No message sent.')
                return detail_response(invitation_id, token)
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                errors = [str(error) if isinstance(error, ValueError) else
                          'That username already has an account or pending invitation. Review the existing record.']
        return render_template('onboarding_sms_new.html', form=form, states=PORTAL_STATES,
                               employment_types=EMPLOYMENT_TYPES, errors=errors, tab='staff'), 400 if errors else 200

    @app.get('/admin/onboarding/sms/<int:invitation_id>')
    @require('admin')
    def admin_onboarding_sms_detail(invitation_id):
        return detail_response(invitation_id)

    @app.post('/admin/onboarding/sms/<int:invitation_id>/regenerate')
    @require('admin')
    def admin_onboarding_sms_regenerate(invitation_id):
        conn = db()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            row = get_invitation(invitation_id)
            expected_pending(row)
            token, digest, expires_at = new_link()
            conn.execute('''UPDATE onboarding_sms_invitations SET token_hash=?,expires_at=?,
                revision=revision+1,updated_at=? WHERE id=?''', (digest, expires_at, utcnow(), invitation_id))
            audit(conn, invitation_id, g.user['id'], 'Replacement SMS setup link prepared',
                  'Previous link invalidated. New link expires ' + datetime.fromtimestamp(expires_at, timezone.utc).isoformat() + '.')
        return detail_response(invitation_id, token)

    @app.post('/admin/onboarding/sms/<int:invitation_id>/revoke')
    @require('admin')
    def admin_onboarding_sms_revoke(invitation_id):
        conn = db()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            row = get_invitation(invitation_id)
            expected_pending(row)
            stamp = utcnow()
            conn.execute("""UPDATE onboarding_sms_invitations SET status='revoked',revoked_at=?,
                revision=revision+1,updated_at=? WHERE id=?""", (stamp, stamp, invitation_id))
            audit(conn, invitation_id, g.user['id'], 'SMS setup link revoked')
        flash('This invitation has been revoked.', 'success')
        return redirect(url_for('admin_onboarding_sms_detail', invitation_id=invitation_id), code=303)

    def pending_token(token):
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        return db().execute("""SELECT * FROM onboarding_sms_invitations
            WHERE token_hash=? AND status='pending' AND expires_at>?""", (digest, int(time.time()))).fetchone()

    @app.route('/onboarding/start/<token>', methods=['GET', 'POST'])
    def onboarding_sms_start(token):
        # A logged-in employee keeps their own onboarding restriction. This route
        # is deliberately not exempted from the existing global onboarding gate.
        if g.user and (g.user['role'] != 'admin' or request.method == 'POST'):
            abort(409, 'Sign out before setting up this employee account.')
        row = pending_token(token)
        if not row:
            return render_template('error.html', message='This setup link has expired, has already been used, or is no longer available. Ask your manager for a new link.'), 400
        item = _view(row)
        errors = []
        email = ''
        if request.method == 'POST':
            try:
                email = _text(request.form, 'email').lower()
                if not _email(email) or any(character in email for character in '<>\r\n'):
                    raise ValueError('Enter your own valid email address.')
                password = request.form.get('password', '')
                if not 12 <= len(password) <= 200:
                    raise ValueError('Choose a password with 12–200 characters.')
                if password != request.form.get('confirm_password', ''):
                    raise ValueError('The passwords do not match. Enter them again.')
                password_hash = generate_password_hash(password)
                conn = db()
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    current = pending_token(token)
                    if not current:
                        abort(400, 'This setup link has expired or has already been used. Ask your manager for a new link.')
                    payload = json.loads(current['payload_json'])
                    if conn.execute('SELECT 1 FROM users WHERE email=? OR username=?', (email, payload['username'])).fetchone():
                        raise ValueError('That email or username already belongs to a staff account. Sign in with your existing account or contact your manager; this link has not been used.')
                    stamp = utcnow()
                    user_id = conn.execute('''INSERT INTO users
                        (role,first_name,last_name,email,username,password_hash,rate_cents,status,business_role,working_state)
                        VALUES('employee',?,?,?,?,?,?,'active',?,?)''',
                        (payload['first_name'], payload['last_name'], email, payload['username'], password_hash,
                         payload['rate_cents'], payload['business_role'], payload['working_state'])).lastrowid
                    onboarding_id = conn.execute('''INSERT INTO employee_onboardings
                        (user_id,role_title,employment_type,location,start_date,rate_cents,ordinary_hours,
                         supervisor,site_address,start_time,created_by,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (user_id, payload['role_title'], payload['employment_type'], payload['location'],
                         payload['start_date'], payload['rate_cents'], payload['ordinary_hours'],
                         payload['supervisor'], payload['site_address'], payload['start_time'],
                         current['created_by'], stamp, stamp)).lastrowid
                    conn.execute("""UPDATE onboarding_sms_invitations SET status='claimed',claimed_at=?,
                        claimed_user_id=?,onboarding_id=?,revision=revision+1,updated_at=? WHERE id=?""",
                        (stamp, user_id, onboarding_id, stamp, current['id']))
                    audit(conn, current['id'], user_id, 'SMS setup link claimed',
                          'Employee account created. Onboarding remains subject to management approval.')
                    conn.execute('''INSERT INTO onboarding_audit
                        (onboarding_id,actor_id,action,detail,created_at) VALUES(?,?,?,?,?)''',
                        (onboarding_id, current['created_by'], 'Onboarding assigned',
                         'Employee used the private SMS setup link. Operational access requires management approval.', stamp))
                session.clear()
                flash('Your employee account is ready. Sign in with your username and password to complete onboarding.', 'success')
                return redirect(url_for('login', audience='employee'), code=303)
            except (ValueError, sqlite3.IntegrityError) as error:
                db().rollback()
                errors = [str(error) if isinstance(error, ValueError) else
                          'An account already uses that email or username. Contact your manager; this invitation has not been used.']
        return render_template('onboarding_sms_start.html', invitation=item, payload=item['payload'],
                               full_name=item['full_name'], email=email, errors=errors, expired=False,
                               invite_expires_at=item['expires_iso']), 400 if errors else 200
