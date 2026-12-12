"""Private, immutable documents issued to one employee onboarding record."""

import hashlib
import io
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from flask import abort, flash, g, redirect, request, send_file, url_for
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer
from werkzeug.datastructures import FileStorage

from document_uploads import read_document


MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
EDITABLE_STATUSES = frozenset({'in_progress', 'changes_requested'})
ROOT = Path(__file__).resolve().parent
DOCUMENT_CONSENT = {
    'agreement': (
        'I have read this employment agreement and accept its terms. '
        'I consent to signing this specific document electronically under my own name.'
    ),
    'policy': (
        'I have read this document and understand the responsibilities it describes. '
        'I consent to acknowledging this specific document electronically under my own name.'
    ),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS onboarding_documents (
    id INTEGER PRIMARY KEY,
    onboarding_id INTEGER NOT NULL REFERENCES employee_onboardings(id),
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('agreement','policy')),
    source_company_id INTEGER,
    version_label TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    data BLOB NOT NULL,
    digest TEXT NOT NULL CHECK(length(digest)=64),
    required INTEGER NOT NULL DEFAULT 1 CHECK(required IN (0,1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    assigned_by INTEGER NOT NULL REFERENCES users(id),
    assigned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS onboarding_documents_by_owner
    ON onboarding_documents(onboarding_id,active,id);
CREATE UNIQUE INDEX IF NOT EXISTS onboarding_one_active_agreement
    ON onboarding_documents(onboarding_id) WHERE kind='agreement' AND active=1;
CREATE TABLE IF NOT EXISTS onboarding_document_signatures (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES onboarding_documents(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    digest TEXT NOT NULL CHECK(length(digest)=64),
    signature TEXT NOT NULL,
    identity_name TEXT NOT NULL,
    username TEXT NOT NULL,
    consent TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    UNIQUE(document_id,user_id)
);
CREATE TRIGGER IF NOT EXISTS onboarding_document_immutable
BEFORE UPDATE ON onboarding_documents
WHEN NEW.onboarding_id IS NOT OLD.onboarding_id
  OR NEW.title IS NOT OLD.title
  OR NEW.kind IS NOT OLD.kind
  OR NEW.source_company_id IS NOT OLD.source_company_id
  OR NEW.version_label IS NOT OLD.version_label
  OR NEW.filename IS NOT OLD.filename
  OR NEW.mime_type IS NOT OLD.mime_type
  OR NEW.data IS NOT OLD.data
  OR NEW.digest IS NOT OLD.digest
  OR NEW.required IS NOT OLD.required
  OR NEW.assigned_by IS NOT OLD.assigned_by
  OR NEW.assigned_at IS NOT OLD.assigned_at
BEGIN SELECT RAISE(ABORT,'Issued onboarding documents are immutable.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_document_no_delete
BEFORE DELETE ON onboarding_documents
BEGIN SELECT RAISE(ABORT,'Retire issued onboarding documents instead of deleting them.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_signature_immutable
BEFORE UPDATE ON onboarding_document_signatures
BEGIN SELECT RAISE(ABORT,'Onboarding signatures are immutable.'); END;
CREATE TRIGGER IF NOT EXISTS onboarding_signature_no_delete
BEFORE DELETE ON onboarding_document_signatures
BEGIN SELECT RAISE(ABORT,'Onboarding signatures are immutable.'); END;
"""


def document_rows(conn, onboarding_id):
    """Return metadata and the assigned employee's signature, never document bytes."""
    rows = conn.execute("""
        SELECT d.id,d.onboarding_id,d.title,d.kind,d.source_company_id,d.version_label,
               d.filename,d.mime_type,d.digest,d.required,d.active,d.assigned_by,d.assigned_at,
               length(d.data) AS size_bytes,s.id AS receipt_id,s.signed_at,s.signature,
               s.identity_name,s.username
        FROM onboarding_documents d
        JOIN employee_onboardings o ON o.id=d.onboarding_id
        LEFT JOIN onboarding_document_signatures s
          ON s.document_id=d.id AND s.user_id=o.user_id
        WHERE d.onboarding_id=? ORDER BY d.active DESC,(d.kind='agreement') DESC,d.id DESC
    """, (onboarding_id,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['signed'] = item['receipt_id'] is not None
        item['consent_text'] = DOCUMENT_CONSENT[item['kind']]
        item['file_url'] = f'/onboarding/documents/{item["id"]}/file'
        item['sign_url'] = f'/onboarding/documents/{item["id"]}/sign'
        item['receipt_url'] = f'/onboarding/documents/{item["id"]}/signed.pdf' if item['signed'] else None
        result.append(item)
    return result


def document_status(conn, onboarding_id):
    active = [row for row in document_rows(conn, onboarding_id) if row['active']]
    pending = [row for row in active if row['required'] and not row['signed']]
    return {
        'agreement_ready': any(row['kind'] == 'agreement' for row in active),
        'pending_required': pending,
        'all_signed': not pending,
    }


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _audit(conn, onboarding_id, actor_id, action, detail, stamp):
    conn.execute("""INSERT INTO onboarding_audit
        (onboarding_id,actor_id,action,detail,created_at) VALUES(?,?,?,?,?)""",
        (onboarding_id, actor_id, action, json.dumps(detail, sort_keys=True), stamp))
    conn.execute('UPDATE employee_onboardings SET revision=revision+1,updated_at=? WHERE id=?',
                 (stamp, onboarding_id))


def _verified_document(upload):
    filename, mime, data = read_document(upload, MAX_DOCUMENT_BYTES, verify_contents=True)
    if mime == 'application/pdf':
        try:
            pdf = PdfReader(io.BytesIO(data))
            if pdf.is_encrypted or not len(pdf.pages):
                raise ValueError('Choose an unencrypted PDF containing at least one page.')
        except (OSError, EOFError, PyPdfError) as exc:
            raise ValueError('This PDF could not be read. Choose a complete, unencrypted PDF.') from exc
    return filename, mime, data


def _receipt(document, signature):
    """Append a signature record to the exact PDF; other files get an audit PDF."""
    out = io.BytesIO()
    sheet = SimpleDocTemplate(out, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm,
                              topMargin=16*mm, bottomMargin=16*mm)
    styles = getSampleStyleSheet()
    def para(text, style='BodyText'):
        return Paragraph(escape(str(text)), styles[style])
    story = []
    logo = ROOT/'static/sb-empire-header.webp'
    if logo.is_file():
        story.append(Image(str(logo), width=58*mm, height=23*mm, hAlign='LEFT'))
    story.extend([
        para('Employee document signing record', 'Title'),
        para('S&B Empire Pty Ltd'),
        Spacer(1, 5*mm),
        para(document['title'], 'Heading2'),
        para('Document type: ' + ('Employment agreement' if document['kind']=='agreement' else 'Policy / induction document')),
        para('Version: ' + document['version_label']),
        para('Original filename: ' + document['filename']),
        para('Document ID: ' + str(document['id'])),
        Spacer(1, 4*mm),
        para('Electronic signature', 'Heading2'),
        para('Signed by: ' + signature['signature']),
        para('Employee identity at signing: ' + signature['identity_name']),
        para('Employee account: ' + signature['username']),
        para('Employee ID: ' + str(signature['user_id'])),
        para('Signature record: ' + str(signature['id'])),
        para('Signed at (UTC): ' + signature['signed_at']),
        Spacer(1, 4*mm),
        para('Declaration accepted', 'Heading3'),
        para(signature['consent']),
        Spacer(1, 4*mm),
        para('Original document SHA-256', 'Heading3'),
        para(signature['digest']),
    ])
    if document['mime_type'] != 'application/pdf':
        story.extend([Spacer(1, 4*mm), para(
            'This receipt records the signature for the original file identified above. '
            'The original document is available separately in the employee onboarding record.')])
    sheet.build(story)
    writer = PdfWriter()
    if document['mime_type'] == 'application/pdf':
        original = PdfReader(io.BytesIO(document['data']))
        if not original.is_encrypted:
            writer.append(original)
    writer.append(PdfReader(io.BytesIO(out.getvalue())))
    writer.add_metadata({'/Title': 'S&B Empire signed employee document', '/Author': 'S&B Empire Pty Ltd'})
    combined = io.BytesIO()
    writer.write(combined)
    combined.seek(0)
    return combined


def register_onboarding_documents(app, db, require):
    with app.app_context():
        db().executescript(SCHEMA)
        db().commit()

    def authorised_document(document_id):
        if not g.user:
            return None
        document = db().execute("""SELECT d.*,o.user_id AS owner_id,o.status AS onboarding_status
            FROM onboarding_documents d JOIN employee_onboardings o ON o.id=d.onboarding_id
            WHERE d.id=?""", (document_id,)).fetchone()
        if not document or (g.user['role'] != 'admin' and
                            (g.user['role'] != 'employee' or g.user['id'] != document['owner_id'])):
            abort(404)
        return document

    def employee_redirect():
        return redirect('/employee/onboarding?step=documents', code=303)

    @app.post('/admin/onboarding/<int:onboarding_id>/documents')
    @require('admin')
    def admin_onboarding_documents(onboarding_id):
        action = request.form.get('action', '')
        if action not in {'upload', 'assign', 'retire'}:
            abort(400, 'Choose a document action.')
        target = f'/admin/onboarding/{onboarding_id}'
        try:
            conn = db()
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                onboarding = conn.execute('SELECT * FROM employee_onboardings WHERE id=?', (onboarding_id,)).fetchone()
                if not onboarding:
                    abort(404)
                if onboarding['status'] not in EDITABLE_STATUSES:
                    abort(409, 'Return this onboarding to changes requested before changing issued documents.')
                expected_revision = request.form.get('revision')
                if expected_revision is not None and str(onboarding['revision']) != expected_revision:
                    abort(409, 'This onboarding changed. Refresh it before changing documents.')
                if action == 'retire':
                    try:
                        document_id = int(request.form.get('document_id', ''))
                    except (TypeError, ValueError):
                        abort(404)
                    row = conn.execute('SELECT id,title,kind,version_label,active FROM onboarding_documents WHERE id=? AND onboarding_id=?',
                                       (document_id, onboarding_id)).fetchone()
                    if not row:
                        abort(404)
                    if row['active']:
                        conn.execute('UPDATE onboarding_documents SET active=0 WHERE id=?', (document_id,))
                        _audit(conn, onboarding_id, g.user['id'], 'document_retired',
                               {'document_id': document_id, 'title': row['title'], 'version': row['version_label']}, _stamp())
                    flash('Document retired. Existing signed copies have been retained.', 'success')
                    return redirect(target, code=303)

                if request.form.get('issue_confirm') != 'yes':
                    raise ValueError('Confirm this document is ready to issue to the employee.')
                title = request.form.get('title', '').strip()
                version = request.form.get('version_label', '').strip()
                kind = request.form.get('kind', 'policy')
                if not title or len(title) > 150:
                    raise ValueError('Enter a document title of 1 to 150 characters.')
                if not version or len(version) > 80:
                    raise ValueError('Enter a document version of 1 to 80 characters.')
                if kind not in DOCUMENT_CONSENT:
                    raise ValueError('Choose employment agreement or policy.')
                required = int(kind == 'agreement' or request.form.get('required', 'yes') not in {'no', '0', 'false'})
                source_id = None
                if action == 'assign':
                    try:
                        source_id = int(request.form.get('company_document_id', ''))
                    except (TypeError, ValueError):
                        raise ValueError('Choose an existing company document.')
                    source = conn.execute('SELECT filename,mime_type,data FROM company_documents WHERE id=?', (source_id,)).fetchone()
                    if not source:
                        raise ValueError('That company document is no longer available.')
                    upload = FileStorage(stream=io.BytesIO(source['data']), filename=source['filename'], content_type=source['mime_type'])
                else:
                    upload = request.files.get('document')
                filename, mime, data = _verified_document(upload)
                if kind == 'agreement' and mime != 'application/pdf':
                    raise ValueError('Employment agreements must be issued as a PDF.')
                digest = hashlib.sha256(data).hexdigest()
                duplicate = conn.execute('''SELECT id FROM onboarding_documents WHERE onboarding_id=? AND active=1
                    AND title=? AND kind=? AND version_label=? AND digest=? AND required=?''',
                    (onboarding_id, title, kind, version, digest, required)).fetchone()
                if duplicate:
                    flash('This exact document is already assigned.', 'success')
                    return redirect(target, code=303)
                retired = []
                if kind == 'agreement':
                    retired = [row['id'] for row in conn.execute("SELECT id FROM onboarding_documents WHERE onboarding_id=? AND kind='agreement' AND active=1", (onboarding_id,))]
                    conn.execute("UPDATE onboarding_documents SET active=0 WHERE onboarding_id=? AND kind='agreement' AND active=1", (onboarding_id,))
                stamp = _stamp()
                inserted = conn.execute('''INSERT INTO onboarding_documents
                    (onboarding_id,title,kind,source_company_id,version_label,filename,mime_type,data,digest,required,active,assigned_by,assigned_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)''',
                    (onboarding_id, title, kind, source_id, version, filename, mime, data, digest, required, g.user['id'], stamp))
                _audit(conn, onboarding_id, g.user['id'], 'document_issued',
                       {'document_id': inserted.lastrowid, 'title': title, 'kind': kind,
                        'version': version, 'digest': digest, 'source_company_id': source_id,
                        'retired_agreement_ids': retired}, stamp)
            flash('Document issued for employee review and sign-off.', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(target, code=303)

    @app.get('/onboarding/documents/<int:document_id>/file')
    def onboarding_document_file(document_id):
        document = authorised_document(document_id)
        if document is None:
            return redirect(url_for('login', audience='employee'))
        return send_file(io.BytesIO(document['data']), mimetype=document['mime_type'],
                         download_name=document['filename'],
                         as_attachment=document['mime_type'] != 'application/pdf' or request.args.get('download') == '1',
                         max_age=0)

    @app.post('/onboarding/documents/<int:document_id>/sign')
    @require('employee')
    def onboarding_document_sign(document_id):
        conn = db()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            document = authorised_document(document_id)
            if not document['active']:
                abort(409, 'This document has been retired. Reopen onboarding to review the current documents.')
            submitted_digest = request.form.get('digest', '').strip().lower()
            submitted_version = request.form.get('version_label', request.form.get('version', '')).strip()
            actual_digest = hashlib.sha256(document['data']).hexdigest()
            if (len(submitted_digest) != 64
                    or any(char not in '0123456789abcdef' for char in submitted_digest)
                    or not secrets.compare_digest(submitted_digest, document['digest'])
                    or not secrets.compare_digest(actual_digest, document['digest'])
                    or submitted_version != document['version_label']):
                abort(409, 'The document or version changed. Reopen it before signing.')
            existing = conn.execute('SELECT id FROM onboarding_document_signatures WHERE document_id=? AND user_id=?',
                                    (document_id, g.user['id'])).fetchone()
            if existing:
                return employee_redirect()
            if document['onboarding_status'] not in EDITABLE_STATUSES:
                abort(409, 'This onboarding is already submitted. Ask an administrator to return it for changes.')
            name = ' '.join((g.user['first_name']+' '+g.user['last_name']).split())
            typed = ' '.join(request.form.get('signature', '').split())
            if request.form.get('consent') != 'yes':
                flash('Read the declaration and confirm your electronic-signature consent.', 'error')
                return employee_redirect()
            if not typed or len(typed) > 401 or typed.casefold() != name.casefold():
                flash('Enter your full name exactly as shown on your employee account.', 'error')
                return employee_redirect()
            stamp = _stamp()
            inserted = conn.execute('''INSERT INTO onboarding_document_signatures
                (document_id,user_id,digest,signature,identity_name,username,consent,signed_at)
                VALUES(?,?,?,?,?,?,?,?)''',
                (document_id, g.user['id'], document['digest'], typed, name,
                 g.user['username'], DOCUMENT_CONSENT[document['kind']], stamp))
            _audit(conn, document['onboarding_id'], g.user['id'], 'document_signed',
                   {'document_id': document_id, 'signature_id': inserted.lastrowid,
                    'version': document['version_label'], 'digest': document['digest']}, stamp)
        flash('Document signed. Your signed copy is available in onboarding.', 'success')
        return employee_redirect()

    @app.get('/onboarding/documents/<int:document_id>/signed.pdf')
    def onboarding_document_receipt(document_id):
        document = authorised_document(document_id)
        if document is None:
            return redirect(url_for('login', audience='employee'))
        signature = db().execute('SELECT * FROM onboarding_document_signatures WHERE document_id=? AND user_id=?',
                                 (document_id, document['owner_id'])).fetchone()
        if not signature:
            abort(404)
        if (not secrets.compare_digest(signature['digest'], document['digest']) or
                not secrets.compare_digest(hashlib.sha256(document['data']).hexdigest(), signature['digest'])):
            abort(409, 'The stored document integrity check failed.')
        return send_file(_receipt(document, signature), mimetype='application/pdf', as_attachment=True,
                         download_name=f'SB-Empire-Signed-Document-{document_id}.pdf', max_age=0)
