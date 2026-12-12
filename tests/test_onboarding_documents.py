import hashlib
import io
import sqlite3
from datetime import datetime, timezone
from unittest import TestCase

from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen import canvas

import test_app as fixtures
from onboarding_documents import document_rows, document_status


class OnboardingDocumentTests(TestCase):
    tearDown = fixtures.AppTests.tearDown
    post = fixtures.AppTests.post
    login = fixtures.AppTests.login
    add = fixtures.AppTests.add
    query = fixtures.AppTests.query

    def setUp(self):
        fixtures.AppTests.setUp(self)
        self.person, _ = self.add()
        self.other, _ = self.add('jordan')
        stamp = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.path) as conn:
            row = conn.execute('SELECT id FROM employee_onboardings WHERE user_id=?', (self.person['id'],)).fetchone()
            if row:
                self.onboarding_id = row[0]
            else:
                admin_id = conn.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()[0]
                self.onboarding_id = conn.execute('''INSERT INTO employee_onboardings
                    (user_id,status,role_title,employment_type,location,start_date,rate_cents,
                     ordinary_hours,revision,created_by,created_at,updated_at)
                    VALUES(?,'in_progress','HR Driver and Warehouse Coordinator','permanent_full_time',
                           'Melbourne','2026-12-14',3500,'38',1,?,?,?)''',
                    (self.person['id'], admin_id, stamp, stamp)).lastrowid
        self.admin_url = f'/admin/onboarding/{self.onboarding_id}/documents'

    @staticmethod
    def pdf(text='Example employment terms for tests only'):
        output = io.BytesIO()
        drawing = canvas.Canvas(output)
        drawing.drawString(40, 740, text)
        drawing.save()
        return output.getvalue()

    @staticmethod
    def png():
        output = io.BytesIO()
        Image.new('RGB', (4, 4), 'blue').save(output, format='PNG')
        return output.getvalue()

    def raw_post(self, path, values=None):
        with self.client.session_transaction() as session:
            session.setdefault('csrf', 'test-csrf-token')
            csrf = session['csrf']
        return self.client.post(path, data={'csrf': csrf, **(values or {})}, follow_redirects=False)

    def upload(self, data=None, *, title='Employment agreement', version='1', kind='agreement', filename='agreement.pdf', **extra):
        return self.raw_post(self.admin_url, {
            'action': 'upload', 'title': title, 'kind': kind, 'version_label': version,
            'issue_confirm': 'yes', 'document': (io.BytesIO(data if data is not None else self.pdf()), filename),
            **extra,
        })

    def current(self):
        return self.query('SELECT * FROM onboarding_documents WHERE onboarding_id=? ORDER BY id DESC', (self.onboarding_id,))[0]

    def sign_values(self, document, **changes):
        return {'digest': document['digest'], 'version_label': document['version_label'],
                'signature': 'Alex Example', 'consent': 'yes', **changes}

    def sign(self, document, **changes):
        return self.raw_post(f'/onboarding/documents/{document["id"]}/sign', self.sign_values(document, **changes))

    def switch(self, username):
        self.post('/logout')
        self.login(username, 'test-admin-password' if username == 'admin' else 'test-staff-password',
                   'admin' if username == 'admin' else 'employee')

    def metadata(self):
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            return document_rows(conn, self.onboarding_id), document_status(conn, self.onboarding_id)

    def test_issue_sign_receipt_and_private_access(self):
        original = self.pdf()
        self.assertEqual(self.upload(original).status_code, 303)
        doc = self.current()
        self.assertEqual(doc['digest'], hashlib.sha256(original).hexdigest())
        file_url = f'/onboarding/documents/{doc["id"]}/file'
        receipt_url = f'/onboarding/documents/{doc["id"]}/signed.pdf'
        self.assertEqual(self.client.get(file_url).data, original)
        self.assertEqual(self.client.get(receipt_url).status_code, 404)
        rows, status = self.metadata()
        self.assertNotIn('data', rows[0])
        self.assertFalse(rows[0]['signed'])
        self.assertTrue(status['agreement_ready'])
        self.assertFalse(status['all_signed'])

        self.post('/logout')
        self.assertEqual(self.client.get(file_url).status_code, 302)
        self.assertEqual(self.client.get(receipt_url).status_code, 302)
        self.login('jordan', 'test-staff-password')
        self.assertEqual(self.client.get(file_url).status_code, 404)
        self.assertEqual(self.sign(doc).status_code, 404)

        self.switch('alex')
        self.assertEqual(self.client.get(file_url).data, original)
        self.assertEqual(self.client.post(f'/onboarding/documents/{doc["id"]}/sign', data=self.sign_values(doc)).status_code, 400)
        self.assertEqual(self.sign(doc, version_label='outdated').status_code, 409)
        self.assertEqual(self.sign(doc, digest='0'*64).status_code, 409)
        self.assertEqual(self.sign(doc, digest='\u2603'*64).status_code, 409)
        self.sign(doc, signature='Someone Else')
        self.sign(doc, consent='')
        self.assertFalse(self.query('SELECT * FROM onboarding_document_signatures'))
        self.assertEqual(self.sign(doc).status_code, 303)
        signed = self.query('SELECT * FROM onboarding_document_signatures')[0]
        self.assertEqual(signed['identity_name'], 'Alex Example')
        self.assertEqual(signed['username'], 'alex')
        self.assertEqual(signed['digest'], doc['digest'])
        self.sign(doc)
        self.assertEqual(len(self.query('SELECT * FROM onboarding_document_signatures')), 1)
        self.assertEqual(self.query('SELECT signed_at FROM onboarding_document_signatures')[0][0], signed['signed_at'])
        receipt = self.client.get(receipt_url)
        self.assertEqual(receipt.status_code, 200)
        self.assertIn('attachment', receipt.headers['Content-Disposition'])
        pages = PdfReader(io.BytesIO(receipt.data)).pages
        self.assertEqual(len(pages), 2)
        self.assertIn('Example employment terms', pages[0].extract_text())
        self.assertIn('Alex Example', pages[1].extract_text())
        self.assertIn(doc['digest'], pages[1].extract_text().replace('\n', ''))
        self.assertIn('UTC', pages[1].extract_text())
        rows, status = self.metadata()
        self.assertTrue(rows[0]['signed'])
        self.assertTrue(status['all_signed'])
        self.assertEqual(len(self.query("SELECT * FROM onboarding_audit WHERE action='document_signed'")), 1)

        self.switch('admin')
        self.assertEqual(self.client.get(receipt_url).status_code, 200)
        self.assertEqual(self.sign(doc).status_code, 403)
        self.switch('jordan')
        self.assertEqual(self.client.get(receipt_url).status_code, 404)

    def test_agreement_replacement_preserves_old_signed_version(self):
        first_bytes = self.pdf('First issued agreement')
        self.upload(first_bytes)
        first = self.current()
        self.switch('alex')
        self.sign(first)
        self.switch('admin')
        self.assertEqual(self.upload(self.pdf('Revised agreement'), version='2').status_code, 303)
        second = self.current()
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(self.query('SELECT active,data FROM onboarding_documents WHERE id=?', (first['id'],))[0]['active'], 0)
        self.assertEqual(self.query('SELECT data FROM onboarding_documents WHERE id=?', (first['id'],))[0][0], first_bytes)
        self.assertEqual(len(self.query("SELECT * FROM onboarding_documents WHERE active=1 AND kind='agreement'")), 1)
        rows, status = self.metadata()
        self.assertTrue(status['agreement_ready'])
        self.assertEqual([row['id'] for row in status['pending_required']], [second['id']])
        self.switch('alex')
        self.assertEqual(self.sign(first).status_code, 409)
        old_copy = self.client.get(f'/onboarding/documents/{first["id"]}/signed.pdf')
        self.assertIn('First issued agreement', PdfReader(io.BytesIO(old_copy.data)).pages[0].extract_text())
        self.assertEqual(self.client.get(f'/onboarding/documents/{second["id"]}/signed.pdf').status_code, 404)

    def test_company_document_is_an_immutable_private_snapshot(self):
        source_bytes = self.pdf('Company policy as issued')
        with sqlite3.connect(self.path) as conn:
            folder_id = conn.execute("INSERT INTO company_document_folders(name) VALUES('Induction tests')").lastrowid
            admin_id = conn.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()[0]
            source_id = conn.execute('''INSERT INTO company_documents
                (folder_id,filename,mime_type,data,uploaded_at,uploaded_by,batch_key,batch_position)
                VALUES(?,?,?,?,?,?,?,0)''',
                (folder_id, 'policy.pdf', 'application/pdf', source_bytes, '2026-12-12T00:00:00+00:00', admin_id, 'test-policy')).lastrowid
        result = self.raw_post(self.admin_url, {'action':'assign', 'company_document_id':str(source_id),
            'title':'Site policy', 'version_label':'2026-12', 'issue_confirm':'yes'})
        self.assertEqual(result.status_code, 303)
        assigned = self.current()
        self.assertEqual(assigned['kind'], 'policy')
        self.assertEqual(assigned['source_company_id'], source_id)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE company_documents SET data=? WHERE id=?', (self.pdf('A later library version'), source_id))
        self.switch('alex')
        self.assertEqual(self.client.get(f'/onboarding/documents/{assigned["id"]}/file').data, source_bytes)
        original_library = self.client.get(f'/admin/documents/folders/{folder_id}/files/{source_id}')
        self.assertIn(original_library.status_code, (302, 403))
        self.assertNotEqual(original_library.data, source_bytes)
        self.assertEqual(self.sign(assigned).status_code, 303)
        with self.assertRaises(sqlite3.IntegrityError):
            with sqlite3.connect(self.path) as conn:
                conn.execute('UPDATE onboarding_documents SET data=? WHERE id=?', (b'replacement', assigned['id']))
        with self.assertRaises(sqlite3.IntegrityError):
            with sqlite3.connect(self.path) as conn:
                conn.execute("UPDATE onboarding_document_signatures SET signature='Changed'")
        with self.assertRaises(sqlite3.IntegrityError):
            with sqlite3.connect(self.path) as conn:
                conn.execute('DELETE FROM onboarding_document_signatures')

    def test_validation_retirement_closed_state_and_idempotent_issue(self):
        self.upload(b'<html>not a PDF</html>', filename='unsafe.html')
        self.upload(b'%PDF-corrupt', filename='corrupt.pdf')
        self.upload(self.png(), filename='photo.png', kind='agreement')
        self.upload(issue_confirm='')
        self.assertFalse(self.query('SELECT * FROM onboarding_documents'))

        original = self.pdf()
        self.upload(original)
        issued = self.current()
        revision = self.query('SELECT revision FROM employee_onboardings WHERE id=?', (self.onboarding_id,))[0][0]
        self.upload(original)
        self.assertEqual(len(self.query('SELECT * FROM onboarding_documents')), 1)
        self.assertEqual(self.query('SELECT revision FROM employee_onboardings WHERE id=?', (self.onboarding_id,))[0][0], revision)
        self.assertEqual(self.upload(self.pdf('stale'), revision=str(revision-1)).status_code, 409)
        for status in ['submitted', 'approved']:
            with sqlite3.connect(self.path) as conn:
                conn.execute('UPDATE employee_onboardings SET status=? WHERE id=?', (status, self.onboarding_id))
            self.assertEqual(self.upload(self.pdf('Blocked new agreement'), version='2').status_code, 409)
            self.assertEqual(self.raw_post(self.admin_url, {'action':'retire','document_id':str(issued['id'])}).status_code, 409)
        self.switch('alex')
        self.assertEqual(self.sign(issued).status_code, 409)
        self.assertFalse(self.query('SELECT * FROM onboarding_document_signatures'))
        self.switch('admin')
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE employee_onboardings SET status='changes_requested' WHERE id=?", (self.onboarding_id,))
        self.assertEqual(self.raw_post(self.admin_url, {'action':'retire','document_id':str(issued['id'])}).status_code, 303)
        rows, status = self.metadata()
        self.assertFalse(status['agreement_ready'])
        self.assertEqual(rows[0]['active'], 0)
        count = len(self.query('SELECT * FROM onboarding_audit'))
        self.raw_post(self.admin_url, {'action':'retire','document_id':str(issued['id'])})
        self.assertEqual(len(self.query('SELECT * FROM onboarding_audit')), count)

    def test_image_policy_receipt_and_old_identity_are_preserved(self):
        photo = self.png()
        self.upload(photo, title='Policy notice', kind='policy', filename='notice.png')
        doc = self.current()
        self.switch('alex')
        response = self.client.get(f'/onboarding/documents/{doc["id"]}/file')
        self.assertEqual(response.data, photo)
        self.assertIn('attachment', response.headers['Content-Disposition'])
        self.sign(doc)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE users SET first_name='Updated',last_name='Name' WHERE id=?", (self.person['id'],))
        receipt = self.client.get(f'/onboarding/documents/{doc["id"]}/signed.pdf')
        pages = PdfReader(io.BytesIO(receipt.data)).pages
        self.assertEqual(len(pages), 1)
        self.assertIn('Alex Example', pages[0].extract_text())
        self.assertNotIn('Updated Name', pages[0].extract_text())
        self.assertIn('available separately', ' '.join(pages[0].extract_text().split()))
