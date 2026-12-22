import io
import json
import sqlite3
import unittest
import zipfile
from unittest.mock import patch

import binflow_xero as xero
import test_binflow as legacy
import test_binflow_invoices as invoices
from test_binflow_invoices import BASE
from test_binflow_interstate import CAL, CLIENT, data
import test_binflow_xero as billing
from pod_helpers import sign_pod


class AutoInvoiceTests(unittest.TestCase):
    setUp=legacy.BinFlowTests.setUp
    tearDown=legacy.BinFlowTests.tearDown
    rows=legacy.BinFlowTests.rows
    login=legacy.BinFlowTests.login
    post=legacy.BinFlowTests.post
    job=legacy.BinFlowTests.job
    exchange=legacy.BinFlowTests.exchange
    initial_delivery=legacy.BinFlowTests.initial_delivery
    connect=invoices.ClientInvoiceTests.connect
    connection=invoices.ClientInvoiceTests.connection
    account=invoices.ClientInvoiceTests.account
    link=invoices.ClientInvoiceTests.link
    visit=invoices.ClientInvoiceTests.visit
    send=invoices.ClientInvoiceTests.send

    def configure(self):
        self.connect()
        aid=self.account('billing-client')
        self.link(aid)
        url='/binflow/setup/invoice-billing'
        for fields in (dict(action='defaults',account_code='200',tax_code='OUTPUT'),
                       dict(action='routing',client_id=1),dict(action='email',email='billing@example.com')):
            self.post(url,dict(account_id=aid,tenant=billing.TENANT,**fields))
        return aid

    def test_collection_default_persists_and_respects_customer_override(self):
        aid=self.configure()
        other=self.account('separate-payer')
        url='/binflow/setup/invoice-billing'
        self.post(url,dict(action='collection_default',account_id=aid,tenant=billing.TENANT))
        self.assertEqual(self.rows('SELECT account_id FROM bf_pod_billing_defaults')[0]['account_id'],aid)
        self.assertIn('Saved default:',self.client.get(url).text)
        self.post(url,dict(action='routing',client_id=1,account_id=other,tenant=billing.TENANT))
        self.assertEqual(self.rows('SELECT account_id FROM bf_pod_bill_to WHERE client_id=1')[0]['account_id'],other)
        self.assertIn('Saved individual overrides',self.client.get(url+'?collection_client=1').text)
        self.post(url,dict(action='routing',client_id=1,account_id='',tenant=billing.TENANT))
        self.assertFalse(self.rows('SELECT * FROM bf_pod_bill_to WHERE client_id=1'))
        self.assertEqual(self.rows('SELECT account_id FROM bf_pod_billing_defaults')[0]['account_id'],aid)
        self.post(url,dict(action='collection_default',account_id='',tenant=billing.TENANT))
        self.assertFalse(self.rows('SELECT * FROM bf_pod_billing_defaults'))

    def test_signed_pod_rate_snapshot_approval_and_complete_batch(self):
        aid=self.configure()
        self.initial_delivery()
        self.job(collect=(1,2))
        self.exchange(2,(1,2))
        rate='/binflow/setup/pickup-pricing'
        self.assertIn('Per Kg Pricing Pick Up',self.client.get('/binflow/setup').text)
        self.post(rate,dict(rate='1.6255',version=0))
        self.post(rate,dict(rate='2',version=1))
        self.post('/binflow/pickups/2/receive',dict(confirmed=[1,2]))
        for item in self.rows("SELECT id FROM bf_job_bins WHERE job_id=2"):
            self.post(f"/binflow/pickups/2/weigh/{item['id']}",dict(gross='15.125',tare='5',confirm_tare='yes'))
        self.client.get(BASE)
        self.assertFalse(self.rows("SELECT * FROM bf_auto_drafts WHERE kind='POD Collections'"))
        sign_pod(self,2)
        # Other sites can share a payer. A different, unmapped customer must stay out of the packet.
        for delivery,collection,bin_id,site in ((3,4,3,3),(5,6,4,4)):
            self.job(deliver=(bin_id,),site=site)
            self.exchange(delivery,(bin_id,))
            self.job(collect=(bin_id,),site=site)
            self.exchange(collection,(bin_id,))
            self.post(f'/binflow/pickups/{collection}/receive',dict(confirmed=[bin_id]))
            item=self.rows('SELECT id FROM bf_job_bins WHERE job_id=?',(collection,))[0]['id']
            self.post(f'/binflow/pickups/{collection}/weigh/{item}',dict(gross=15,tare=5,confirm_tare='yes'))
            sign_pod(self,collection)
        # Close this billing period; the fixture clock is Monday 19 October.
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE bf_jobs SET pod_signed_at='2026-10-02T12:00:00+10:00' WHERE id IN (2,4,6)")
        self.client.get(BASE);self.client.get(BASE)
        draft=self.rows("SELECT * FROM bf_auto_drafts WHERE kind='POD Collections' AND account_id=?",(aid,))[0]
        self.assertEqual([i['job_id'] for i in json.loads(draft['lines'])],[2,4])
        line=json.loads(draft['lines'])[0]
        self.assertEqual((line['net'],line['tax']),(3292,329))
        self.assertIn('1.6255',line['description'])
        path=BASE+'/review/'+draft['id']
        form=dict(version=draft['version'],tenant=billing.TENANT,contact=billing.CONTACT,po_number='PO-POD-01')
        remote=dict(InvoiceID=billing.INVOICE,InvoiceNumber='INV-POD',Reference='PO-POD-01',Type='ACCREC',
                    Status='AUTHORISED',Contact=dict(ContactID=billing.CONTACT),Total=58.21,CurrencyCode='AUD')
        with patch('binflow_xero.api',return_value=dict(Invoices=[remote])) as api:
            self.post(path+'/approve',dict(form,version='stale'))
            api.assert_not_called()
            self.assertIn('Approved in Xero',self.post(path+'/approve',form).text)
            self.post(path+'/approve',form)
            api.assert_called_once()
            self.assertEqual(api.call_args.args[4]['Invoices'][0]['Status'],'AUTHORISED')
        self.client.get(BASE)
        self.assertEqual(len(self.rows("SELECT * FROM bf_auto_drafts WHERE kind='POD Collections' AND account_id=?",(aid,))),1)
        from pypdf import PdfReader
        from reportlab.pdfgen.canvas import Canvas
        source = io.BytesIO()
        canvas = Canvas(source)
        canvas.drawString(72, 720, 'Official invoice INV-POD')
        canvas.save()
        with patch('binflow_xero.api',return_value=dict(Invoices=[remote])), patch('binflow_invoices.pdf_bytes',return_value=source.getvalue()):
            document = self.client.get(BASE+'/'+draft['id']+'/document.pdf')
            self.assertEqual(document.mimetype,'application/pdf')
            pages = [page.extract_text() for page in PdfReader(io.BytesIO(document.data)).pages]
            self.assertIn('Official invoice INV-POD',pages[0])
            backing = ' '.join(pages[1:])
            self.assertIn('BF-000002',backing)
            self.assertIn('BF-000004',backing)
            self.assertNotIn('BF-000006',backing)
            selected=dict(selected=[draft['id'],draft['id']],date='2026-10-19',period='week')
            archive=self.post(BASE+'/batch',dict(selected,format='zip'))
            with zipfile.ZipFile(io.BytesIO(archive.data)) as batch:
                self.assertEqual(len(batch.namelist()),1)
                self.assertEqual(len(PdfReader(io.BytesIO(batch.read(batch.namelist()[0]))).pages),len(pages))
            workbook=self.post(BASE+'/batch',dict(selected,format='xls'))
            self.assertTrue(workbook.data.startswith(bytes.fromhex('d0cf11e0a1b11ae1')))
            self.assertIn(b'BF-000002',workbook.data)
            self.assertNotIn(b'BF-000006',workbook.data)
            self.assertEqual(self.post(BASE+'/batch',dict(selected,date='2026-09-04',format='xls')).status_code,409)
        with patch('binflow_xero.api',return_value=dict(Invoices=[remote])),patch('binflow_invoices.pdf_bytes',return_value=b'%PDF-invoice'):
            response=self.client.get(path+'/batch.zip')
            self.assertEqual(response.mimetype,'application/zip',response.text if response.mimetype!='application/zip' else '')
            with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                self.assertEqual(set(archive.namelist()),{'Invoice.pdf','PODs/BF-000002.pdf','PODs/BF-000004.pdf'})
                self.assertTrue(archive.read('PODs/BF-000002.pdf').startswith(b'%PDF'))
            self.app.config.update(SMTP_HOST='mail.example.com',SMTP_FROM='ops@example.com')
            with patch('binflow_auto_invoices.send_smtp') as smtp:
                self.post(path+'/email',dict(email='other@example.com'))
                smtp.assert_not_called()
                self.post(path+'/email',dict(email='billing@example.com'))
                self.post(path+'/email',dict(email='billing@example.com'))
                smtp.assert_called_once()
                self.assertEqual(smtp.call_args.args[1]['To'],'billing@example.com')


    def test_rental_and_delivered_transfer_create_review_drafts(self):
        aid=self.configure()
        self.initial_delivery()
        client=self.visit('billing-client')
        self.send(client,CLIENT+'/new',data(handling='bulk',vehicle='SEMI TRAILER',pickup_company='Pickup',delivery_company='Delivery'))
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE bf_interstate_bookings SET locked_at='2026-10-16',rate_cents=10000,fuel_bps=2500")
        self.client.get(BASE)
        self.assertFalse(self.rows("SELECT * FROM bf_auto_drafts WHERE kind='Transport'"))
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE bf_interstate_bookings SET bulk_delivered_at='2026-10-17'")
        page=self.client.get(BASE).text
        self.assertNotIn('Prepare transport or other invoice',page)
        self.assertIn('POD Invoices',page)
        records=self.rows('SELECT * FROM bf_auto_drafts ORDER BY kind')
        self.assertEqual([r['kind'] for r in records],['Bin Rental','Transport'])
        self.assertEqual(sum(i['net'] for i in json.loads(records[1]['lines'])),12500)

    def test_office_load_billing_and_historical_transfer_terms(self):
        from test_binflow_interstate import CAL
        aid=self.configure()
        form=data()
        self.post(CAL+'/new?bill_to='+str(aid),form)
        self.assertEqual(self.rows('SELECT account_id FROM bf_interstate_bookings')[0]['account_id'],aid)
        self.post(CAL+'/new',data())
        self.post(CAL+'/2/lock',dict(version=1))
        self.post(CAL+'/2/bulk',dict(action='dispatch'));self.post(CAL+'/2/bulk',dict(action='deliver'))
        self.client.get(BASE)
        draft=self.rows("SELECT * FROM bf_auto_drafts WHERE group_key='transfer:2'")[0]
        self.assertTrue(draft['issue'])
        version=self.rows('SELECT version FROM bf_interstate_bookings WHERE id=2')[0]['version']
        self.post('/binflow/setup/invoice-billing',dict(action='transfer_terms',tenant=billing.TENANT,
            account_id=aid,booking=2,version=version,base='240',fuel='12.5'))
        self.client.get(BASE)
        draft=self.rows("SELECT * FROM bf_auto_drafts WHERE group_key='transfer:2'")[0]
        self.assertEqual((draft['issue'],draft['account_id']),('',aid))
        self.assertEqual([i['net'] for i in json.loads(draft['lines'])],[24000,3000])

    def test_calendar_creates_one_transport_draft_and_exports_as_xero_draft(self):
        self.configure()
        client = self.visit('billing-client')
        self.send(client, CLIENT+'/new', data())
        self.post(CAL+'/1/lock', dict(version=1))
        self.post(CAL+'/1/purchase-order', dict(po_number='PO-217', po_revision=0))
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_interstate_bookings SET rate_cents=150000,fuel_bps=2000 WHERE id=1')

        calendar = CAL+'?date=2026-11-13'
        action = CAL+'/1/invoice-draft'
        self.assertNotIn(' data-invoiced',self.client.get(calendar).text)
        for path in (calendar, CAL+'/1'):
            self.assertIn(action, self.client.get(path).text)
        self.assertNotIn(action, client.get(CLIENT+'?date=2026-11-13').text)
        self.assertNotIn(action, client.get(CLIENT+'/1').text)
        self.assertNotIn('Review invoice', self.send(client, action, {}).text)

        def xero_response(app, conn, path, method='GET', payload=None, **kwargs):
            self.assertEqual(kwargs['tenant_id'], billing.TENANT)
            if path == 'Organisation' and method == 'GET':
                return {'Organisations':[{'BaseCurrency':'AUD','OrganisationID':billing.TENANT}]}
            self.assertEqual((path, method), ('Invoices','POST'))
            invoice = payload['Invoices'][0]
            self.assertEqual(invoice['Status'], 'DRAFT')
            self.assertEqual(invoice['Reference'], 'PO-217')
            self.assertTrue(invoice['Url'].endswith('/'+kwargs['key']))
            return {'Invoices':[dict(invoice, InvoiceID=billing.INVOICE, InvoiceNumber='INV-TRANSPORT', Total=1980)]}

        with patch('binflow_xero.api',side_effect=xero_response) as api:
            page = self.post(action)
            self.assertIn('Saved as a draft in Xero', page.text)
            self.assertIn('PO-217',page.text)
            self.assertIn('Fuel surcharge',page.text)
            self.assertIn('$1,980.00',page.text)
            self.assertIn('INV-TRANSPORT', self.post(action).text)
            self.assertEqual([call.args[2] for call in api.call_args_list], ['Organisation','Invoices'])
        self.assertIn('Open Xero draft', self.client.get(calendar).text)
        self.post(CAL+'/1/bulk',dict(action='deliver'))
        for view in ('month','week'):
            page = self.client.get(calendar+'&view='+view).text
            self.assertRegex(page,r'<a class="it-event pickup"[^>]*data-delivered="true"[^>]* data-invoiced')
        self.assertTrue(self.client.get(calendar+'&responses=1').json['bookings']['1']['invoiced'])
        # The saved invoice and its automatic draft share one row in the register.
        self.assertEqual(self.client.get(BASE).text.count('class="bf-invoiced-row"'),1)
        self.assertNotIn(' data-invoiced', client.get(CLIENT+'?date=2026-11-13').text)
        self.assertEqual(len(self.rows("SELECT id FROM bf_auto_drafts WHERE kind='Transport'")),1)
        self.assertEqual(len(self.rows("SELECT id FROM bf_rental_invoices WHERE booking_id=1")),1)

        # An older confirmed draft can be fixed by ID, even after an earlier update timed out.
        item = self.rows('SELECT * FROM bf_rental_invoices WHERE booking_id=1')[0]
        payload = json.loads(item['payload_json'])
        invoice = payload['Invoices'][0]
        invoice['Reference'] = item['reference']
        invoice.pop('Url')
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_rental_invoices SET payload_json=? WHERE id=?',(json.dumps(payload),item['id']))
        fix = '/binflow/rental-invoices/'+item['id']+'/purchase-order-reference'
        self.assertIn(fix,self.client.get(BASE+'/review/'+item['id']).text)
        old = dict(invoice,InvoiceID=billing.INVOICE)
        fixed = dict(old,Reference='PO-217')
        with patch('binflow_xero.api',side_effect=[{'Invoices':[old]},{'Invoices':[fixed]},{'Invoices':[fixed]}]) as api:
            self.assertNotIn(fix,self.post(fix,dict(po_number='PO-217')).text)
            self.post(fix,dict(po_number='PO-217'))
            self.assertEqual({call.args[2] for call in api.call_args_list},{'Invoices/'+billing.INVOICE})
            self.assertEqual(api.call_args_list[1].args[4],{'Invoices':[dict(InvoiceID=billing.INVOICE,Reference='PO-217')]})
        with patch('binflow_xero.api',return_value={'Invoices':[dict(fixed,Status='AUTHORISED')]}) as api:
            self.assertIn('same customer',self.post(fix,dict(po_number='PO-217')).text)
            api.assert_called_once()

    def test_calendar_draft_without_xero_and_cancelled_load(self):
        self.post(CAL+'/new',data())
        action = CAL+'/1/invoice-draft'
        self.assertEqual(self.post(action).status_code,409)
        self.post(CAL+'/1/lock',dict(version=1))
        self.assertIn('Connect Xero to invoice',self.client.get(CAL+'/1').text)
        self.assertIn('Invoice was not sent.',self.post(action).text)
        self.assertFalse(self.rows("SELECT * FROM bf_auto_drafts WHERE kind='Transport'"))
        self.assertFalse(self.rows('SELECT * FROM bf_rental_invoices'))
        self.configure()
        self.assertIn('Add PO number to invoice',self.client.get(CAL+'/1').text)
        with patch('binflow_xero.organisation',return_value=dict(OrganisationID=billing.TENANT)),patch('binflow_xero.api') as api:
            self.assertIn('Add the purchase order number',self.post(action,dict(po_number='IGNORED')).text)
            api.assert_not_called()
        self.assertFalse(self.rows('SELECT * FROM bf_rental_invoices'))
        version=self.rows('SELECT version FROM bf_interstate_bookings WHERE id=1')[0]['version']
        self.post(CAL+'/1/cancel',dict(version=version,reason='Load withdrawn'))
        self.assertEqual(self.post(action).status_code,409)
        self.client.get(BASE)
        self.assertFalse(self.rows("SELECT * FROM bf_auto_drafts WHERE kind='Transport'"))


    def test_existing_unsent_transfer_survives_failed_checks_and_sends_once(self):
        self.configure()
        client = self.visit('billing-client')
        self.send(client, CLIENT+'/new', data())
        self.post(CAL+'/1/lock', dict(version=1))
        self.post(CAL+'/1/purchase-order',dict(po_number='PORD100075',po_revision=0))
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_interstate_bookings SET bulk_delivered_at='2026-11-13',rate_cents=10000,fuel_bps=0 WHERE id=1")
        self.assertIn('Unsent · BinFlow only',self.client.get(BASE).text)
        draft = self.rows("SELECT * FROM bf_auto_drafts WHERE group_key='transfer:1'")[0]
        action = CAL+'/1/invoice-draft'
        review = BASE+'/review/'+draft['id']
        fields = dict(version=draft['version'], tenant=billing.TENANT, contact=billing.CONTACT)
        with patch('binflow_xero.request_json',side_effect=xero.XeroError('Reconnect to Xero.')) as remote:
            for endpoint in (action,review+'/xero-draft'):
                self.assertIn('Invoice was not sent.',self.post(endpoint,fields).text)
            self.assertTrue(all(call.args[1]=='GET' for call in remote.call_args_list))
        self.assertEqual(self.rows("SELECT id,state FROM bf_auto_drafts WHERE kind='Transport'")[0]['state'],'open')
        self.assertFalse(self.rows('SELECT * FROM bf_rental_invoices'))
        self.assertFalse(self.rows('SELECT * FROM bf_auto_claims'))
        with patch('binflow_xero.organisation',return_value=dict(OrganisationID=billing.CONTACT)):
            self.assertIn('different organisation',self.post(action).text)
        with patch('binflow_xero.organisation',return_value=dict(OrganisationID=billing.TENANT)),patch(
                'binflow_xero.api',side_effect=xero.XeroAuthorisationError('Access revoked.')):
            self.assertIn('Invoice was not sent.',self.post(action).text)
        self.assertFalse(self.rows('SELECT * FROM bf_rental_invoices'))
        self.assertFalse(self.rows('SELECT * FROM bf_auto_claims'))
        remote_invoice = dict(InvoiceID=billing.INVOICE, InvoiceNumber='INV-777', Reference='PORD100075',
                              Type='ACCREC', Status='DRAFT', Contact=dict(ContactID=billing.CONTACT), Total=110)
        with patch('binflow_xero.organisation',return_value=dict(OrganisationID=billing.TENANT)),patch(
                'binflow_xero.api',return_value={'Invoices':[remote_invoice]}) as api:
            self.assertIn('INV-777',self.post(review+'/xero-draft',fields).text)
            self.assertIn('INV-777',self.post(action).text)
            api.assert_called_once()
            self.assertEqual(api.call_args.kwargs['key'],draft['id'])

    def test_transfer_rechecks_an_interrupted_export_without_sending_again(self):
        self.configure()
        self.send(self.visit('billing-client'),CLIENT+'/new',data())
        self.post(CAL+'/1/lock',dict(version=1))
        self.post(CAL+'/1/purchase-order',dict(po_number='PORD100075',po_revision=0))
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE bf_interstate_bookings SET rate_cents=10000,fuel_bps=0 WHERE id=1')
        action = CAL+'/1/invoice-draft'
        with patch('binflow_xero.organisation',return_value=dict(OrganisationID=billing.TENANT)),patch(
                'binflow_xero.api',side_effect=xero.XeroError('The request timed out.')) as api:
            self.assertIn('Check Xero result',self.post(action).text)
            self.assertIn('Check Xero result',self.post(action).text)
            api.assert_called_once()
        invoice = self.rows('SELECT * FROM bf_rental_invoices WHERE booking_id=1')[0]
        self.assertEqual(invoice['status'],'uncertain')
        updates = CAL+'?date=2026-11-13&responses=1'
        self.assertFalse(self.client.get(updates).json['bookings']['1']['invoiced'])
        self.assertNotIn('class="bf-invoiced-row"',self.client.get(BASE).text)
        remote = dict(json.loads(invoice['payload_json'])['Invoices'][0],InvoiceID=billing.INVOICE,Total=110)
        another = dict(remote,InvoiceID=billing.CONTACT,Url=remote['Url']+'-other')
        with patch('binflow_xero.api',return_value={'Invoices':[another,remote]}) as api:
            self.assertIn('Saved as a draft in Xero',self.post(BASE+'/review/'+invoice['id']+'/check').text)
            self.assertTrue(api.call_args.args[2].startswith('Invoices?'))
            self.post(action)
            api.assert_called_once()
        self.assertTrue(self.client.get(updates).json['bookings']['1']['invoiced'])
        with self.connection() as conn:
            conn.execute("UPDATE bf_rental_invoices SET xero_status='VOIDED' WHERE booking_id=1")
        self.assertFalse(self.client.get(updates).json['bookings']['1']['invoiced'])
        self.assertNotIn('class="bf-invoiced-row"',self.client.get(BASE).text)
