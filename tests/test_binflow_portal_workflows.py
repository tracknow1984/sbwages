import io
import json
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from openpyxl import load_workbook
from PIL import Image
from binflow_client_access import stage_invoice_reader
from test_binflow_interstate import CAL, CLIENT, data
import test_binflow_client_permissions as portal
import test_binflow_transfer_dispatch as dispatch
import test_binflow_invoices as invoices
import test_binflow_xero as billing
import test_binflow_schedule as schedule
from binflow_route_calendar import RESET_ID


def workbook(response):
    assert response.status_code == 200, response.status_code
    assert response.cache_control.no_store
    return load_workbook(io.BytesIO(response.data)).active


class Workflows(unittest.TestCase):
    setUp = portal.PortalPermissionTests.setUp
    tearDown = portal.PortalPermissionTests.tearDown
    post = portal.PortalPermissionTests.post
    rows = portal.PortalPermissionTests.rows
    login = portal.PortalPermissionTests.login
    account = portal.PortalPermissionTests.account
    visit = portal.PortalPermissionTests.visit
    send = portal.PortalPermissionTests.send
    job = portal.PortalPermissionTests.job
    person = dispatch.TransferDispatchTests.person

    connection = schedule.WeeklyScheduleTests.connection
    user = schedule.WeeklyScheduleTests.user
    plan = schedule.WeeklyScheduleTests.plan
    save = schedule.WeeklyScheduleTests.save
    visit_plan = schedule.WeeklyScheduleTests.visit_plan

    def test_dropoff_shows_received_packages_without_closing_the_booking(self):
        owner = self.account('blocktexx1')
        other = self.account('other-dropoff')
        portal_browser = self.visit('blocktexx1')
        with self.connection() as conn:
            def booking(aid, description):
                return conn.execute("""INSERT INTO bf_dropoffs(account_id,token,state,day,arrival,stock,contact,status,created_at)
                    VALUES(?,?,'QLD','2026-10-19','09:00',?,'Warehouse team','Approved','2026-10-19')""",
                    (aid, uuid4().hex, description)).lastrowid
            bid = booking(owner, 'Box and wrapped bale')
            booking(other, 'Other customer only')
        for quantity, package in enumerate(('box', 'bale'), start=1):
            response = self.post('/binflow/warehouse/receipts/new', dict(warehouse_id=1, site_id=3,
                package_type=package, request_key=uuid4().hex, booking_id=bid), follow=False)
            self.assertIn(response.status_code, (302, 303))
            summary = f"{quantity} {'package' if quantity == 1 else 'packages'} received"
            portal_page = portal_browser.get('/binflow/client/drop-offs')
            self.assertEqual(portal_page.status_code, 200)
            self.assertIn('Approved', portal_page.text)
            self.assertIn(summary, portal_page.text)
            self.assertNotIn('Other customer only', portal_page.text)
            self.assertIn(summary, self.client.get('/binflow/collection-requests?state=QLD').text)
            self.assertIn(summary, self.client.get('/binflow/collection-calendar?state=QLD&date=2026-10-19').text)

    def test_national_driver_export_and_inactive_calendar_option(self):
        self.account('blocktexx1')
        client=self.visit('blocktexx1')
        with self.connection() as conn:
            conn.execute("INSERT INTO bf_calendar_rebuilds VALUES(?,?,'[]','{}','2026-10-23')",(RESET_ID,'2026-10-26'))
        self.assertEqual(self.save(self.visit_plan(),action='approve',driver=self.user()).status_code,200)
        for who,path in [(client,'/binflow/client/local-pickups'),(self.client,'/binflow/collection-calendar')]:
            url=path+'?date=2026-10-26&state=QLD&view=week'
            self.assertIn('Driver · Alice Example',who.get(url).text)
            sheet=workbook(who.get(url+'&export=excel'))
            self.assertIn('Alice Example',[c.value for c in sheet['C']])
            self.assertNotIn('Front gate',str(list(sheet.values)))
        row=self.rows('SELECT * FROM bf_client_site_profiles WHERE id=1')[0]
        self.post('/binflow/client-profiles/1/status',dict(version=row['version'],active=0))
        choices=self.plan()
        self.assertFalse(any(s.get('profile_id')==1 for s in choices['sites']))
        self.assertEqual(choices['plan']['days'][0]['items'][0]['profile_id'],1)

    def test_number_name_and_filtered_export(self):
        self.account('blocktexx1')
        client=self.visit('blocktexx1')
        driver=self.person('Kelly','VIC')
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE users SET last_name='Blake' WHERE id=?",(driver,))
        self.send(client,CLIENT+'/new',data())
        self.send(client,CLIENT+'/new',data(pickup_date='2026-11-25'))
        self.post(CAL+'/1/lock',dict(version=1,dispatch_to=f'driver:{driver}'))
        for who,path in [(client,CLIENT),(self.client,CAL)]:
            for mode in ('week','month'):
                url=path+'?date=2026-11-13&state=VIC&view='+mode
                page=who.get(url).text
                self.assertIn('class="it-job-number">IT-000001',page)
                self.assertIn('Driver · Kelly Blake',page)
                sheet=workbook(who.get(url+'&export=excel'))
                self.assertEqual(sheet.max_row,5 if mode=='week' else 6)
                self.assertIn('Kelly Blake',[c.value for c in sheet[5]])
                self.assertEqual(workbook(who.get(url+'&vehicle=RIGID&export=excel')).max_row,4)
            if who is client:
                self.assertNotIn('Kelly@example.com',page)
                self.assertNotIn('driver:'+str(driver),page)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_load_dispatches SET decision='denied'")
        self.assertNotIn('Kelly Blake',client.get(CLIENT+'?date=2026-11-13').text)

    def test_team_replacement_history_and_no_duplicate(self):
        self.account('blocktexx1')
        self.account('second-company')
        client=self.visit('blocktexx1')
        other=self.visit('second-company')
        self.send(client,CLIENT+'/new',data())
        path=CLIENT+'/1'
        self.post(CAL+'/1/lock',dict(version=1))
        po=path+'/purchase-order'
        self.send(client,po,dict(po_revision=0,po_number='Old'))
        self.assertIn('Reissue PO',client.get(path).text)
        self.assertEqual(self.send(other,po,dict(po_revision=1,po_action='delete',confirm_delete='yes')).status_code,404)
        self.assertEqual(self.send(client,po,dict(po_revision=1,po_number='New',po_action='reissue')).status_code,200)
        self.assertEqual(self.send(client,po,dict(po_revision=2,po_action='delete',confirm_delete='yes')).status_code,200)
        self.assertEqual(self.send(client,po,dict(po_revision=0,po_number='Stale')).status_code,409)
        self.assertEqual(self.send(client,po,dict(po_revision=3,po_number='Another')).status_code,200)
        self.assertEqual(client.get(path+'/reissue').status_code,409)
        version=self.rows('SELECT version FROM bf_interstate_bookings')[0]['version']
        removed=self.send(client,path+'/cancel',dict(version=version,reason='Replacement requested',remove_po='yes',po_revision=4))
        self.assertIn('Reissue job',removed.text)
        self.assertEqual(other.get(path+'/reissue').status_code,403)
        self.assertIn('1 Depot Street',client.get(path+'/reissue').text)
        for _ in range(2):
            self.assertEqual(self.send(client,path+'/reissue',data()).status_code,200)
        self.assertEqual(len(self.rows('SELECT * FROM bf_interstate_bookings')),2)
        self.assertEqual(self.rows('SELECT replacement_id FROM bf_reissued_bookings'),[{'replacement_id':2}])
        self.assertFalse(self.rows('SELECT * FROM bf_interstate_purchase_orders'))
        self.assertEqual(len(self.rows('SELECT * FROM bf_po_archive')),3)
        self.assertIsNone(self.rows('SELECT locked_at FROM bf_interstate_bookings WHERE id=2')[0]['locked_at'])

    def test_team_manages_pending_confirmed_and_reopened_requests(self):
        self.account('blocktexx1')
        client=self.visit('blocktexx1')
        self.account('another-team',custom_permissions='yes',permission=['bookings.view','bookings.edit'])
        other=self.visit('another-team')
        path=CLIENT+'/1'
        po=path+'/purchase-order'
        self.send(client,CLIENT+'/new',data())
        self.assertIn('Edit job',client.get(path).text)
        self.assertIn('Delete job',client.get(path).text)
        self.assertEqual(self.send(client,po,dict(po_revision=0,po_number='Pre-confirmation')).status_code,200)
        self.assertIn('Also delete the attached PO',client.get(path+'?manage=delete-job').text)
        self.assertEqual(other.get(path+'/edit').status_code,404)
        self.assertEqual(self.send(other,path+'/cancel',dict(version=1,reason='Wrong client')).status_code,404)
        driver=self.person('Taylor','VIC')
        self.post(CAL+'/1/lock',dict(version=1,dispatch_to=f'driver:{driver}'))
        self.assertIn('Edit job',client.get(path).text)
        form=data(version=2,goods='Revised count',pickup_time='08:15',client_notes='Dock 5')
        edited=self.send(client,path+'/edit',form)
        self.assertEqual(edited.status_code,200)
        self.assertIn('Update PO',edited.text)
        row=self.rows('SELECT * FROM bf_interstate_bookings')[0]
        self.assertEqual((row['goods'],row['pickup_time'],row['client_notes']),('Revised count','08:15','Dock 5'))
        self.assertIsNone(row['locked_at'])
        self.assertEqual(self.rows('SELECT event FROM bf_load_dispatches ORDER BY id DESC')[0]['event'],'On hold')
        self.assertEqual(self.send(client,path+'/edit',form).status_code,400)
        self.assertIn('Pre-confirmation',edited.text)
        self.assertEqual(self.send(client,po,dict(po_revision=1,po_action='delete',confirm_delete='yes')).status_code,200)
        self.assertFalse(self.rows('SELECT * FROM bf_interstate_purchase_orders'))
        self.assertIsNone(self.rows('SELECT cancelled_at FROM bf_interstate_bookings')[0]['cancelled_at'])
        self.assertEqual(self.send(client,po,dict(po_revision=2,po_number='Replaced')).status_code,200)
        self.post(CAL+'/1/lock',dict(version=3,dispatch_to=f'driver:{driver}'))
        response=self.send(client,path+'/reschedule',dict(version=4,pickup_date='2026-11-21'))
        self.assertIn('Delete PO',response.text)
        self.assertIn('Edit job',response.text)
        self.assertEqual(self.send(client,path+'/edit',data(version=5,pickup_date='2026-11-25')).status_code,200)
        self.assertFalse(self.rows('SELECT * FROM bf_interstate_date_changes WHERE superseded_at IS NULL'))
        self.assertEqual(self.send(client,path+'/cancel',dict(version=6,reason='Order withdrawn',remove_po='yes',po_revision=3)).status_code,200)
        self.assertFalse(self.rows('SELECT * FROM bf_interstate_purchase_orders'))
        self.assertEqual(len(self.rows('SELECT * FROM bf_interstate_bookings')),1)
        self.assertIn('Reissue job',client.get(path).text)

    def test_team_same_day_edit_and_dispatch_lock(self):
        self.account('blocktexx1')
        client=self.visit('blocktexx1')
        path=CLIENT+'/1'
        self.send(client,CLIENT+'/new',data(pickup_date='2026-10-19'))
        self.assertIn('Edit job',client.get(path).text)
        self.assertEqual(self.send(client,path+'/edit',data(version=1,pickup_date='2026-10-19',goods='12 crates')).status_code,200)
        self.assertEqual(self.rows('SELECT goods FROM bf_interstate_bookings')[0]['goods'],'12 crates')
        self.post(CAL+'/1/lock',dict(version=2))
        self.post(CAL+'/1/bulk',dict(action='dispatch'))
        page=client.get(path).text
        self.assertIn('Work has started',page)
        self.assertNotIn('Delete job',page)
        self.assertEqual(client.get(path+'/edit').status_code,409)
        self.assertEqual(self.send(client,path+'/cancel',dict(version=3,reason='Late',ack_charge='yes')).status_code,409)

    def test_profile_status_and_booking_guards(self):
        self.account('blocktexx1')
        client=self.visit('blocktexx1')
        directory='/binflow/client-profiles'
        page=self.client.get(directory).text
        self.assertLess(page.index('>Client status</th>'),page.index('>Customer Site / Group</th>'))
        row=self.rows('SELECT * FROM bf_client_site_profiles WHERE location_id=3')[0]
        self.assertEqual(row['booking_active'],1)
        pid=row['id']
        path=f'{directory}/{pid}/status'
        values=dict(version=row['version'],active=0)
        self.assertIn('NON ACTIVE',self.post(path,values).text)
        self.assertEqual(self.post(path,values).status_code,409)
        self.assertNotIn('Alpha QLD',self.client.get('/binflow/pickups/new').text)
        self.assertNotIn('Alpha QLD',client.get('/binflow/client/adhoc-collection').text)
        result=self.post('/binflow/pickups/new',dict(site_id=3,warehouse_id=1,scheduled_date='2026-10-19',request_key='x'*25,deliver=1))
        self.assertIn('Reactivate the client',result.text)
        self.assertFalse(self.rows('SELECT * FROM bf_jobs'))
        self.assertEqual(self.send(client,f'/binflow/client/profiles/{pid}/status',dict(version=row['version']+1,active=1)).status_code,200)
        self.assertIn('Alpha QLD',self.client.get('/binflow/pickups/new').text)

    def test_collection_workbooks_use_calendar_scope(self):
        aid=self.account('scope-test',custom_permissions='yes',permission=['calendar.view'])
        client=self.visit('scope-test')
        self.job(deliver=[1])
        plan={'days':[{'date':'2026-10-19','items':[{'kind':'job','job_id':1},{'kind':'visit','site_id':4}]}]}
        with sqlite3.connect(self.path) as c:
            c.execute('INSERT INTO bf_client_site_scope VALUES(?,3)',(aid,))
            c.execute("UPDATE bf_locations SET name='=1+1' WHERE id=3")
            c.execute("UPDATE users SET first_name='Lee',last_name='Hill' WHERE id=1")
            c.execute("INSERT INTO bf_schedule_weeks(id,state,week_start,revision,status,plan_json,updated_at,updated_by) VALUES(1,'QLD','2026-10-19',1,'published',?,'now',1)",(json.dumps(plan),))
            c.execute('UPDATE bf_jobs SET schedule_week_id=1,driver_id=1 WHERE id=1')
        url='/binflow/client/calendar?week=2026-10-19'
        self.assertIn('Lee Hill',client.get(url).text)
        sheet=workbook(client.get(url+'&export=excel'))
        self.assertEqual(sheet.max_row,2)
        self.assertEqual(sheet['D2'].data_type,'s')
        self.assertEqual(sheet['C2'].value,'Lee Hill')
        self.assertEqual(client.get('/binflow/client/local-pickups?export=excel').status_code,403)
        self.assertEqual(workbook(client.get(url+'&state=NSW&export=excel')).max_row,1)
        self.assertEqual(workbook(self.client.get('/binflow/collection-calendar?date=2026-10-19&export=excel')).max_column,9)


class Reader(unittest.TestCase):
    setUp = invoices.ClientInvoiceTests.setUp
    tearDown = invoices.ClientInvoiceTests.tearDown
    login = invoices.ClientInvoiceTests.login
    post = invoices.ClientInvoiceTests.post
    connection = invoices.ClientInvoiceTests.connection
    connect = invoices.ClientInvoiceTests.connect
    account = invoices.ClientInvoiceTests.account
    values = invoices.ClientInvoiceTests.values
    link = invoices.ClientInvoiceTests.link
    rows = invoices.ClientInvoiceTests.rows
    visit = invoices.ClientInvoiceTests.visit

    @billing.connected_organisation
    def test_invoice_only(self):
        self.connect()
        owner=self.account('blocktexx1')
        self.link(owner)
        with self.connection() as conn:
            self.assertIn('contact linked',stage_invoice_reader(conn,'now'))
            self.assertIsNone(stage_invoice_reader(conn,'later'))
            aid=conn.execute('SELECT account_id FROM bf_invoice_readers').fetchone()[0]
        path=f'{CAL}/access/{aid}/invoice-reader'
        self.assertIn('Activate Jo',self.client.get(CAL+'/access').text)
        self.assertEqual(self.post(path,dict(version=1,action='activate',password='abc')).status_code,400)
        self.assertEqual(self.post(path,dict(version=1,action='activate',password='sample-password')).status_code,200)
        jo=self.visit('jo')
        vals=self.values(owner)
        self.post(invoices.BASE+'/new',vals,follow=False)
        iid=str(uuid4())
        with self.connection() as conn:
            conn.execute("UPDATE bf_rental_invoices SET status='created',invoice_id=? WHERE id=?",(iid,vals['draft_key']))
        remote=dict(InvoiceID=iid,InvoiceNumber='INV-OWNER',Contact={'ContactID':billing.CONTACT},Type='ACCREC',
                    Status='AUTHORISED',DateString='2026-11-09',DueDateString='2026-12-15',Total=120.75,AmountDue=120.75)
        with patch('binflow_xero.api',return_value={'Invoices':[remote]}):
            invoice_page=jo.get(invoices.PORTAL).text
            self.assertIn('INV-OWNER',invoice_page)
            self.assertIn('Awaiting payment',invoice_page)
            self.assertNotIn('<th>POD</th>',invoice_page)
        for route in [CLIENT,'/binflow/client/calendar','/binflow/client/profiles','/binflow/client/warehouses',
                      invoices.PORTAL+'/'+vals['draft_key']+'/pods/job/1']:
            self.assertEqual(jo.get(route).status_code,403,route)
        self.post(path,dict(version=2,action='disable'))
        self.assertEqual(jo.get(invoices.PORTAL).status_code,302)

    send = portal.PortalPermissionTests.send

    def prepare_query(self):
        self.connect()
        owner=self.account('blocktexx1')
        self.link(owner)
        with self.connection() as conn:
            stage_invoice_reader(conn,'now')
            reader=conn.execute('SELECT account_id FROM bf_invoice_readers').fetchone()[0]
        self.post(f'{CAL}/access/{reader}/invoice-reader',dict(version=1,action='activate',password='sample-password'))
        vals=self.values(owner)
        self.post(invoices.BASE+'/new',vals,follow=False)
        with self.connection() as conn:
            conn.execute("UPDATE bf_rental_invoices SET status='created',invoice_id=? WHERE id=?",(billing.INVOICE,vals['draft_key']))
        remote=dict(InvoiceID=billing.INVOICE,InvoiceNumber='INV-QLD-123',Contact={'ContactID':billing.CONTACT},
                    Type='ACCREC',Status='AUTHORISED',DateString='2026-11-09',DueDateString='2026-12-15',
                    Total=120.75,AmountDue=120.75)
        return owner, invoices.PORTAL+'/'+vals['draft_key']+'/query', remote

    @billing.connected_organisation
    def test_jo_invoice_query_goes_to_warehouse_and_returns_only_its_replies(self):
        owner,path,remote=self.prepare_query()
        warehouse='/binflow/warehouse/messages'
        general='/binflow/client/warehouses/QLD'
        with patch('binflow_xero.api',return_value={'Invoices':[remote]}):
            jo=self.visit('jo')
            team=self.visit('blocktexx1')
            self.assertIn('Query invoice INV-QLD-123',jo.get(invoices.PORTAL).text)
            self.assertNotIn('Query invoice',team.get(invoices.PORTAL).text)
            self.assertEqual(team.get(path).status_code,403)
            self.assertEqual(jo.get(invoices.PORTAL+'/not-owned/query').status_code,404)
            self.send(team,general,dict(body='Unrelated request',submission_key=uuid4().hex))
            self.assertNotIn('Unrelated request',jo.get(path).text)
            values=dict(body='Please clarify the freight rate',state='NSW',submission_key=uuid4().hex)
            self.assertEqual(self.send(jo,path,dict(values,reply_to=1)).status_code,404)
            self.assertEqual(self.send(jo,path,dict(values,body='   ')).status_code,400)
            photo=io.BytesIO()
            Image.new('RGB',(4,4)).save(photo,format='PNG')
            for _ in range(2):
                result=self.send(jo,path,dict(values,attachment=(io.BytesIO(photo.getvalue()),'freight.png')))
                self.assertEqual(result.status_code,200)
                self.assertIn('Please clarify the freight rate',result.text)
            query,=self.rows('SELECT * FROM bf_invoice_queries')
            mid=query['message_id']
            route=f'{warehouse}/QLD/{owner}?message={mid}'
            self.assertEqual(jo.get(path+f'/files/{mid}').data,photo.getvalue())
            self.assertEqual(self.client.get(f'{warehouse}/QLD/{owner}/files/{mid}').data,photo.getvalue())
            self.assertEqual(team.get(general+f'/files/{mid}').status_code,404)
            self.assertEqual(team.get(path+f'/files/{mid}').status_code,403)
            self.assertIn('Invoice query · INV-QLD-123',self.client.get(warehouse+'?state=QLD').text)
            self.assertNotIn('INV-QLD-123',self.client.get(warehouse+'?state=NSW').text)
            page=self.client.get(route).text
            self.assertIn('Please clarify',page)
            self.assertIn('Invoice queries',page)
            filtered=self.client.get(warehouse+'?state=QLD&invoices=1').text
            self.assertIn('INV-QLD-123',filtered)
            self.assertNotIn('Unrelated request',filtered)
            self.assertEqual(team.get(general+f'?message={mid}').status_code,404)
            self.assertNotIn('Please clarify',team.get(general).text)
            self.assertNotIn('Please clarify',team.get('/binflow/client/communications').text)
            self.assertEqual(jo.get(general).status_code,403)
            self.post(route,dict(body='The freight rate is confirmed.',submission_key=uuid4().hex))
            self.assertIn('Reply received',jo.get(invoices.PORTAL).text)
            self.assertIn('The freight rate is confirmed.',jo.get(path).text)
            with self.connection() as conn:
                conn.execute("UPDATE bf_warehouse_enquiries SET status='ACTIONED' WHERE message_id=?",(mid,))
            follow=dict(body='Thank you',submission_key=uuid4().hex,reply_to=mid)
            self.assertEqual(self.send(jo,path,follow).status_code,200)
            self.assertNotIn('Reply received',jo.get(invoices.PORTAL).text)
            self.assertIn('INV-QLD-123',self.client.get(warehouse+'?invoices=1&status=SENT').text)
            self.assertIn('Thank you',self.client.get(route).text)
            with self.connection() as conn:
                conn.execute("UPDATE bf_warehouse_enquiries SET status='CLOSED' WHERE message_id=?",(mid,))
            self.assertEqual(self.send(jo,path,dict(follow,submission_key=uuid4().hex)).status_code,409)
            remote['Status']='VOIDED'
            self.assertEqual(jo.get(path).status_code,404)
            self.assertEqual(self.send(jo,path,dict(values,submission_key=uuid4().hex)).status_code,404)
