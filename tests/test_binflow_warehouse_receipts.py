"""Customer-delivered stock through the staff phone and warehouse bale workflows."""
from io import BytesIO
import secrets
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor

from flask import url_for
from pypdf import PdfReader
from werkzeug.security import generate_password_hash

import test_binflow as legacy
import test_binflow_bales as bale_fixtures

RECEIPTS = '/binflow/warehouse/receipts'


class WarehouseReceiptTests(unittest.TestCase):
    login = legacy.BinFlowTests.login
    post = legacy.BinFlowTests.post
    rows = legacy.BinFlowTests.rows
    tearDown = legacy.BinFlowTests.tearDown
    bin_source = bale_fixtures.BaleTests.source

    def setUp(self):
        legacy.BinFlowTests.setUp(self)
        self.post('/binflow/setup/materials', {'name': 'Cotton textiles', 'active': 'yes'})
        with sqlite3.connect(self.path) as conn:
            password = generate_password_hash('test-admin-password')
            for username, role, state in [
                    ('dock-qld', 'driver', 'QLD'), ('dock-nsw', 'warehouse', 'NSW'),
                    ('carrier', 'contractor', 'QLD')]:
                primary = '' if role == 'warehouse' else role
                conn.execute("""INSERT INTO users(role,business_role,extra_business_roles,working_state,first_name,
                    last_name,email,username,password_hash) VALUES('employee',?,?,?,?, 'Staff',?,?,?)""",
                    (primary, role, state, username, username+'@example.com', username, password))

    def employee(self, username='dock-qld'):
        self.post('/logout')
        return self.login('employee', username)

    def endpoint(self, name, **values):
        with self.app.test_request_context():
            return url_for(name, **values)

    def receipt_form(self, **changes):
        return dict({'warehouse_id': 1, 'site_id': 3, 'package_type': 'box',
                     'request_key': secrets.token_hex(16), 'reference': 'Customer delivery 841'}, **changes)

    def receive(self, **changes):
        data = self.receipt_form(**changes)
        response = self.post(RECEIPTS+'/new', data)
        rows = self.rows('SELECT * FROM bf_warehouse_receipts WHERE request_key=?', (data['request_key'],))
        self.assertEqual(len(rows), 1, response.text[-1500:])
        return rows[0]

    def weigh(self, rid, gross='105.500', tare='5.125', **changes):
        values = dict({'material_id': 1, 'gross_kg': gross, 'tare_kg': tare}, **changes)
        return self.post(self.endpoint('bf_receipt_weigh', rid=rid), values)

    def scan(self, key, code, **changes):
        data = dict({'request_key': key, 'warehouse_id': 1, 'material_id': 1, 'code': code}, **changes)
        return self.post('/binflow/bales/source-scan', data, follow=False)

    def finish(self, key, scan):
        rows = scan.json['sources']
        return self.post('/binflow/bales/new', {'request_key': key, 'warehouse_id': 1,
            'material_id': 1, 'source_code': [r['code'] for r in rows],
            'source_item': [r['item_id'] for r in rows]})

    def remaining(self, rid):
        from binflow_bales import receipt_remaining_g
        with sqlite3.connect(self.path) as conn:
            return receipt_remaining_g(conn, rid)

    def test_driver_walk_in_label_before_weigh_and_duplicate_submission(self):
        dashboard = self.employee()
        self.assertIn('href="'+RECEIPTS+'"', dashboard.text)
        before_bins = self.rows('SELECT * FROM bf_bins ORDER BY id')
        form = self.receipt_form()
        self.assertEqual(self.client.post(RECEIPTS+'/new', data=form).status_code, 400)
        receipt = self.receive(**form)
        self.post(RECEIPTS+'/new', form)
        rows = self.rows('SELECT * FROM bf_warehouse_receipts')
        self.assertEqual(len(rows), 1)
        self.assertEqual((receipt['warehouse_id'], receipt['site_id'], receipt['package_type']), (1, 3, 'box'))
        self.assertIsNone(receipt['net_g'])
        self.assertTrue(receipt['code'].startswith('WR'))
        rid = receipt['id']
        label = self.client.get(self.endpoint('bf_receipt_label', rid=rid))
        self.assertIn(receipt['code'], label.text)
        printable = self.client.get(self.endpoint('bf_receipt_label', rid=rid, output='thermal'))
        self.assertEqual(printable.mimetype, 'application/pdf')
        pdf_label = PdfReader(BytesIO(printable.data)).pages[0]
        self.assertIn(receipt['code'], pdf_label.extract_text())
        self.assertIn('Scan to weigh', pdf_label.extract_text())
        self.assertAlmostEqual(float(pdf_label.mediabox.width) * 25.4 / 72, 100, places=2)
        self.assertAlmostEqual(float(pdf_label.mediabox.height) * 25.4 / 72, 150, places=2)
        self.assertEqual(self.client.get(self.endpoint('bf_receipt_qr_image', rid=rid)).mimetype, 'image/png')
        qr = self.endpoint('bf_receipt_qr', token=receipt['token'])
        self.assertIn(receipt['code'], self.client.get(qr, follow_redirects=True).text)
        with self.client.session_transaction() as session:
            csrf = session['csrf']
        for scanned in (receipt['code'].lower(), 'https://example.com'+qr):
            lookup = self.client.post(RECEIPTS, data={'code':scanned,'csrf':csrf},
                                      headers={'Accept':'application/json'})
            self.assertEqual(lookup.json['redirect'], self.endpoint('bf_receipt_detail', rid=rid))
        unknown = self.client.post(RECEIPTS, data={'code':'BF000001','csrf':csrf},
                                   headers={'Accept':'application/json'})
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.rows('SELECT * FROM bf_bales'), [])
        for gross, tare in [('2', '2'), ('2', '4'), ('100.1234', '0'), ('12', '-1')]:
            with self.subTest(gross=gross, tare=tare):
                self.weigh(rid, gross=gross, tare=tare)
                self.assertIsNone(self.rows('SELECT net_g FROM bf_warehouse_receipts')[0]['net_g'])
        self.weigh(rid)
        # Resubmit with identical then different scale readings without changing the recorded weight.
        self.weigh(rid)
        self.weigh(rid, gross='250', tare='1')
        updated = self.rows('SELECT * FROM bf_warehouse_receipts')[0]
        self.assertEqual((updated['gross_g'], updated['tare_g'], updated['net_g'], updated['token']),
                         (105500, 5125, 100375, receipt['token']))
        self.assertEqual(self.remaining(rid), 100375)
        self.assertEqual(self.rows('SELECT * FROM bf_bins ORDER BY id'), before_bins)
        for table in ('bf_workdays', 'bf_jobs', 'bf_job_bins', 'bf_rental_invoices', 'bf_auto_drafts'):
            self.assertEqual(self.rows('SELECT id FROM '+table), [], table)

    def test_scoped_receipts_allow_multiple_packages_for_approved_booking(self):
        with sqlite3.connect(self.path) as conn:
            aid = conn.execute("""INSERT INTO bf_client_accounts(username,name,password_hash,created_at,updated_at,updated_by)
                VALUES('test-drop-booker','Test booker','unused','now','now','Test')""").lastrowid
            conn.execute('INSERT INTO bf_client_account_scope VALUES(?,1)', (aid,))
            def booking(state, status):
                return conn.execute("""INSERT INTO bf_dropoffs(account_id,token,state,day,arrival,stock,contact,status,created_at)
                    VALUES(?,?,?,'2026-10-19','08:00','Two packages','Contact',?,'now')""",
                    (aid, secrets.token_hex(16), state, status)).lastrowid
            correct, other, pending = booking('QLD', 'Approved'), booking('NSW', 'Approved'), booking('QLD', 'Pending')
        self.employee()
        for values in [{'booking_id': other}, {'booking_id': pending}, {'warehouse_id': 2, 'site_id': 5}]:
            self.post(RECEIPTS+'/new', self.receipt_form(**values), follow=False)
            self.assertEqual(self.rows('SELECT * FROM bf_warehouse_receipts'), [])
        r1 = self.receive(booking_id=correct)
        r2 = self.receive(booking_id=correct, package_type='bale')
        self.assertNotEqual(r1['code'], r2['code'])
        self.assertEqual([r['booking_id'] for r in (r1, r2)], [correct, correct])
        self.assertEqual(self.rows('SELECT status FROM bf_dropoffs WHERE id=?', (correct,))[0]['status'], 'Approved')
        self.employee('dock-nsw')
        self.assertNotIn(r1['code'], self.client.get(RECEIPTS).text)
        for route in [self.endpoint('bf_receipt_detail', rid=r1['id']),
                      self.endpoint('bf_receipt_label', rid=r1['id']),
                      self.endpoint('bf_receipt_qr_image', rid=r1['id']),
                      self.endpoint('bf_receipt_qr', token=r1['token'])]:
            self.assertIn(self.client.get(route, follow_redirects=True).status_code, (403, 404), route)
        self.weigh(r1['id'])
        self.assertIsNone(self.rows('SELECT net_g FROM bf_warehouse_receipts WHERE id=?', (r1['id'],))[0]['net_g'])
        self.employee('carrier')
        self.assertEqual(self.client.get(RECEIPTS).status_code, 403)

    def test_driver_splits_heavy_receipt_and_combines_with_native_weighed_bin(self):
        code, _ = self.bin_source(wid=1, net_g=40000)
        self.employee()
        receipt = self.receive(package_type='bale')
        self.weigh(receipt['id'], gross='461', tare='1')
        entry = self.post('/binflow/workspace', {'workspace': 'warehouse', 'task': 'bale',
            'receipt': receipt['id'], 'warehouse': 1})
        self.assertEqual(entry.status_code, 200)
        self.assertIn(receipt['code'], entry.text)
        key = secrets.token_urlsafe(24)
        qr = self.endpoint('bf_receipt_qr', token=receipt['token'])
        first = self.scan(key, qr)
        self.assertTrue(first.json['quantity_required'])
        self.assertTrue(self.scan(key, qr, portion_kg='260').json['ok'])
        self.assertTrue(self.scan(key, qr, portion_kg='260').json['duplicate'])
        self.assertEqual(self.remaining(receipt['id']), 200000)
        mixed = self.scan(key, code)
        self.assertTrue(mixed.json['ok'], mixed.text)
        self.assertEqual(len(mixed.json['sources']), 2)
        self.finish(key, mixed)
        self.finish(key, mixed)
        bales = self.rows('SELECT * FROM bf_bales')
        self.assertEqual([(b['net_g'], b['warehouse_id'], b['status']) for b in bales], [(300000, 1, 'stored')])
        bale = self.client.get('/binflow/bales/'+str(bales[0]['id']))
        for value in (receipt['code'], code, receipt['client_name']):
            self.assertIn(value, bale.text)
        self.assertEqual(self.client.get('/binflow/bales/1/label').status_code, 200)
        next_key = secrets.token_urlsafe(24)
        self.assertEqual(self.scan(next_key, qr, portion_kg='201').status_code, 409)
        last = self.scan(next_key, qr, portion_kg='200')
        self.assertTrue(last.json['ok'], last.text)
        self.finish(next_key, last)
        self.assertEqual(self.remaining(receipt['id']), 0)
        self.assertEqual(self.scan(secrets.token_urlsafe(24), qr, portion_kg='1').status_code, 409)
        self.assertEqual(self.rows('SELECT SUM(net_g) AS grams FROM bf_bales')[0]['grams'], 500000)

    def test_concurrent_allocations_and_explicit_overweight_override(self):
        r = self.receive()
        self.weigh(r['id'], gross='401', tare='1')
        clients = [self.app.test_client(), self.app.test_client()]
        with self.client.session_transaction() as session:
            auth = dict(session)
        for client in clients:
            with client.session_transaction() as session:
                session.update(auth, csrf='parallel')
        keys = [secrets.token_urlsafe(24), secrets.token_urlsafe(24)]
        def allocate(pair):
            client, key = pair
            return client.post('/binflow/bales/source-scan', data={'csrf': 'parallel', 'warehouse_id': 1,
                'material_id': 1, 'code': r['code'], 'request_key': key, 'portion_kg': '250'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(allocate, zip(clients, keys)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        self.assertEqual(self.remaining(r['id']), 150000)
        winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
        item = responses[winner].json['sources'][0]['item_id']
        undo = self.scan(keys[winner], r['code'], action='undo', source_item=item)
        self.assertTrue(undo.json['ok'], undo.text)
        self.assertEqual(self.remaining(r['id']), 400000)
        key = secrets.token_urlsafe(24)
        self.assertEqual(self.scan(key, r['code'], portion_kg='331').status_code, 409)
        proposal = self.scan(key, r['code'], portion_kg='315').json
        self.assertTrue(proposal['override_required'])
        self.assertEqual(self.remaining(r['id']), 400000)
        approved = self.scan(key, r['code'], portion_kg='315',
            override_total_g=proposal['projected_g'], override_item_id=proposal['item_id'])
        self.assertTrue(approved.json['ok'], approved.text)
        self.finish(key, approved)
        self.assertEqual(self.remaining(r['id']), 85000)
        self.assertEqual(self.rows('SELECT net_g FROM bf_bales'), [{'net_g': 315000}])
