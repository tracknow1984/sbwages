import json
import re
import sqlite3
from html.parser import HTMLParser
import unittest

import test_binflow as legacy
from binflow_client_access import revision
from binflow_collections import STATES
from binflow_freight_rates import VEHICLES
from pod_helpers import sign_pod
from test_binflow_interstate import CAL, CLIENT, data


def matrix_fields(page):
    class FormInputs(HTMLParser):
        def handle_starttag(self, tag, attributes):
            attrs = dict(attributes)
            name = attrs.get('name', '')
            if tag == 'input' and (':' in name or name in ('version','layout','rigid_hourly','supplier_fuel')):
                values[name] = attrs.get('value','')

    values = {}
    FormInputs().feed(page)
    return values


class PortalPermissionTests(unittest.TestCase):
    setUp=legacy.BinFlowTests.setUp
    tearDown=legacy.BinFlowTests.tearDown
    post=legacy.BinFlowTests.post
    rows=legacy.BinFlowTests.rows
    login=legacy.BinFlowTests.login
    job=legacy.BinFlowTests.job
    exchange=legacy.BinFlowTests.exchange
    initial_delivery=legacy.BinFlowTests.initial_delivery

    def account(self,name,**fields):
        result=self.post(CAL+'/access',dict(name=name,username=name,password='sample-password',active='yes',**fields))
        self.assertEqual(result.status_code,200,result.text[:80])
        return self.rows('SELECT id FROM bf_client_accounts WHERE username=?',(name,))[0]['id']

    def test_manager_can_manage_binflow_client_rights_and_preserves_sbtx_access(self):
        aid = self.account('shared-client', custom_permissions='yes', permission=['bookings.view','sbtx.view'])
        with sqlite3.connect(self.path) as conn:
            uid = conn.execute("""INSERT INTO users(role,first_name,email,username,business_role,working_state)
                VALUES('employee','Manager','manager@example.com','manager','manager','QLD')""").lastrowid
            version = conn.execute('SELECT auth_version FROM users WHERE id=?', (uid,)).fetchone()[0]
        with self.client.session_transaction() as session:
            session.update(uid=uid, version=version)
        page = self.client.get(CAL+'/access')
        self.assertIn('shared-client', page.text)
        self.assertNotIn('value="sbtx.view"', page.text)
        path = f'{CAL}/access/{aid}/permissions'
        rights = {'bookings.view', 'sbtx.view'}
        form = dict(permission=['pods.view'],version=revision(rights))
        self.assertEqual(self.post(path, dict(form, permission=['sbtx.edit'])).status_code, 403)
        self.assertEqual(self.post(path, form, follow=False).status_code, 303)
        saved = self.rows('SELECT rights FROM bf_client_permissions WHERE account_id=?',(aid,))[0]
        self.assertEqual(set(json.loads(saved['rights'])), {'pods.view','sbtx.view'})
        change = dict(account_id=aid, username='shared-client', name='Shared client', active='yes', password='sample-new-password')
        self.assertEqual(self.post(CAL+'/access',change).status_code,403)

    def visit(self,name):
        client=self.app.test_client()
        client.get('/binflow/client/login')
        with client.session_transaction() as session:
            csrf=session['csrf']
        result=client.post('/binflow/client/login',data=dict(csrf=csrf,username=name,password='sample-password'),follow_redirects=True)
        self.assertEqual(result.status_code,200)
        return client

    def send(self,client,path,fields):
        with client.session_transaction() as session:
            csrf=session['csrf']
        return client.post(path,data={**fields,'csrf':csrf},follow_redirects=True)

    def test_adhoc_collection_scopes_multiple_items_and_admin_review(self):
        route = '/binflow/client/adhoc-collection'
        queue = '/binflow/collection-requests'
        self.account('blocktexx1')
        national = self.visit('blocktexx1')
        self.assertIn('Alpha NSW',national.get(route).text)
        aid = self.account('site-collector',custom_permissions='yes',permission=['requests.view'])
        with sqlite3.connect(self.path) as conn:
            conn.execute('INSERT INTO bf_client_site_scope VALUES(?,3)',(aid,))
        scoped = self.visit('site-collector')
        page = scoped.get(route)
        self.assertIn('Alpha QLD',page.text)
        self.assertNotIn('Alpha NSW',page.text)
        token = re.search(r'name="token" value="([^"]+)"',page.text)[1]
        size = self.rows('SELECT id,name FROM bf_sizes ORDER BY litres LIMIT 1')[0]
        form = dict(site_id='3',token=token,kind=['Bag','Bin','Bag'],size=['',str(size['id']),''],quantity=['2','1','4'])
        self.assertEqual(self.send(scoped,route,dict(form,site_id='5')).status_code,400)
        self.assertEqual(self.send(scoped,route,dict(form,size=['','invalid',''])).status_code,400)
        self.assertFalse(self.rows('SELECT id FROM bf_adhoc_requests'))
        self.assertIn('AC-1',self.send(scoped,route,form).text)
        self.assertIn('AC-1',self.send(scoped,route,form).text)
        records = self.rows('SELECT kind,quantity FROM bf_adhoc_items ORDER BY position')
        self.assertEqual([(r['kind'],r['quantity']) for r in records],[('Bag',2),('Bin',1),('Bag',4)])
        self.assertNotIn('AC-1',national.get(route).text)
        self.assertNotIn('AC-1',self.client.get(queue+'?state=NSW').text)
        admin = self.client.get(queue+'?state=QLD').text
        self.assertIn('AC-1',admin)
        self.assertIn('1 × '+size['name']+' bin',admin)
        self.post(queue+'/adhoc/1',dict(decision='Approved'))
        self.assertIn('Approved',scoped.get(route).text)
        self.account('transfer-only',custom_permissions='yes',permission=['bookings.view'])
        self.assertEqual(self.visit('transfer-only').get(route).status_code,403)

    def rights(self,aid,original,selection,scope='scoped'):
        return self.post(f'{CAL}/access/{aid}/permissions',dict(version=revision(original),permission=selection,pod_scope=scope))

    def test_create_with_selected_permissions_and_change_without_relogin(self):
        before=['profiles.view','profiles.add']
        aid=self.account('site-editor',custom_permissions='yes',permission=['profiles.add'])
        client=self.visit('site-editor')
        directory='/binflow/client/profiles'
        self.assertIn('Add client profile',client.get(directory).text)
        self.assertEqual(client.get(CLIENT).status_code,403)
        form=dict(customer_site='New portal site',client_id='new',state='NSW',address='10 QA Road')
        response=self.send(client,directory+'/new',form)
        self.assertEqual(response.status_code,200)
        profile=self.rows("SELECT * FROM bf_client_site_profiles WHERE customer_site='New portal site'")[0]
        detail=f"{directory}/{profile['id']}"
        self.assertNotIn('Edit profile',client.get(detail).text)
        self.assertEqual(self.send(client,detail+'/edit',form).status_code,403)
        after=['profiles.view','profiles.edit']
        self.assertEqual(self.rights(aid,before,['profiles.edit']).status_code,200)
        self.assertEqual(self.rights(aid,before,before).status_code,409)
        self.assertEqual(client.get(directory+'/new').status_code,403)
        form.update(version='1',address='12 QA Road')
        self.assertEqual(self.send(client,detail+'/edit',form).status_code,200)
        self.assertEqual(self.send(client,detail+'/edit',form).status_code,409)
        self.assertEqual(self.rows('SELECT address FROM bf_locations WHERE id=?',(profile['location_id'],))[0]['address'],'12 QA Road')
        self.assertEqual(self.rights(aid,after,[]).status_code,200)
        self.assertEqual(client.get(detail).status_code,403)
        self.assertIn('no portal permissions',self.send(client,'/binflow/client/login',dict(username='site-editor',password='sample-password')).text)

    def test_decomm_partners_shared_register_and_login_permissions(self):
        from test_binflow_client_profiles import row

        partner_url = '/binflow/client/decomm-partners'
        office = '/binflow/supplier-profiles'
        self.account('BlockTexx1')
        client = self.visit('blocktexx1')
        self.account('regular')
        regular = self.visit('regular')
        aid = self.account('observer', custom_permissions='yes', permission=['decomm.view'])
        observer = self.visit('observer')
        self.post(office + '/industry-suppliers/new', row(customer_site='Private carrier', group_name='TRANSPORT'))
        self.post(office + '/decommission-partners/new', row(customer_site='Existing partner'))
        page = client.get(partner_url).text
        self.assertIn('Existing partner', page)
        self.assertIn('Add partner', page)
        self.assertNotIn('Private carrier', page)
        self.assertNotIn(office, page)
        for suffix in ('', '/new', '/2/edit'):
            self.assertEqual(regular.get(partner_url + suffix).status_code, 403)
        self.assertEqual(client.get(partner_url + '/1/edit').status_code, 404)
        self.assertEqual(self.send(client, partner_url + '/1/edit', row(version='1')).status_code, 404)
        form = row(customer_site='New decomm partner')
        self.assertEqual(self.send(client, partner_url + '/new', dict(form, category='industry-suppliers')).status_code, 200)
        self.assertIn('New decomm partner', self.client.get(office + '/decommission-partners').text)
        self.assertEqual(self.send(client, partner_url + '/new', form).status_code, 400)
        edit = partner_url + '/2/edit'
        form = row(customer_site='Existing partner', contact_name='State coordinator', version='1')
        self.assertEqual(self.send(client, edit, form).status_code, 200)
        self.assertEqual(self.send(client, edit, form).status_code, 409)
        self.assertIn('State coordinator', self.client.get(office + '/site/2').text)
        self.assertEqual(self.rows('SELECT changed_by FROM bf_supplier_profile_history WHERE profile_id=2'),
                         [{'changed_by': 'Client login blocktexx1'}])
        self.assertNotIn('Add partner', observer.get(partner_url).text)
        self.assertNotIn('/2/edit', observer.get(partner_url).text)
        for path in (edit, partner_url + '/new'):
            self.assertEqual(self.send(observer, path, form).status_code, 403)
        self.assertEqual(self.rights(aid, ['decomm.view'], ['decomm.add']).status_code, 200)
        self.assertEqual(observer.get(partner_url + '/new').status_code, 200)
        self.assertEqual(observer.get(edit).status_code, 403)

    def test_decomm_upgrade_preserves_existing_rights_and_later_revocation(self):
        from binflow_client_access import DECOMM_RIGHTS, rights_for, upgrade_decomm_access

        named = self.account('blocktexx1', custom_permissions='yes', permission=['bookings.view'])
        other = self.account('blocktexx2', custom_permissions='yes', permission=['profiles.view'])
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("DELETE FROM bf_portal_migrations WHERE id='blocktexx1-decomm-partners-v1'")
            upgrade_decomm_access(conn, 'today')
            self.assertEqual(rights_for(conn, named), {'bookings.view'} | DECOMM_RIGHTS)
            self.assertEqual(rights_for(conn, other), {'profiles.view'})
            conn.execute("UPDATE bf_client_permissions SET rights='[]' WHERE account_id=?", (named,))
            upgrade_decomm_access(conn, 'tomorrow')
            self.assertEqual(rights_for(conn, named), set())

    def test_named_account_can_read_national_data_only_when_granted(self):
        aid=self.account('BlockTexx1')
        self.account('another-client')
        main=self.visit('blocktexx1')
        other=self.visit('another-client')
        from io import BytesIO
        from pypdf import PdfReader
        sample='/binflow/client/pods/example.pdf'
        self.assertIn(sample,main.get('/binflow/client/pods').text)
        example=main.get(sample)
        self.assertEqual(example.mimetype,'application/pdf')
        text=' '.join(' '.join(p.extract_text().split()) for p in PdfReader(BytesIO(example.data)).pages)
        self.assertIn('TRAINING ONLY',text)
        self.assertIn('Recorded net weight: 49 kg',text)
        self.assertIn('Empty delivered',text)
        self.assertNotIn(sample,other.get('/binflow/client/pods').text)
        self.assertNotEqual(other.get(sample).status_code,200)
        self.assertEqual(self.rows('SELECT COUNT(*) AS count FROM bf_jobs')[0]['count'],0)
        national='/binflow/client/local-pickups?week=2026-10-19'
        page=main.get(national).text
        self.assertIn('Alpha QLD',page)
        self.assertIn('Client collection profiles',page)
        self.assertNotIn('Allocate bins',page)
        self.assertNotIn('Alpha QLD',main.get(national+'&state=NSW').text)
        self.assertEqual(other.get(national).status_code,403)
        self.assertEqual(main.get('/binflow/client/profiles/new').status_code,200)
        self.assertIn('Alpha NSW',main.get('/binflow/client/profiles').text)
        self.initial_delivery()
        token=self.rows('SELECT pod_token FROM bf_jobs WHERE id=1')[0]['pod_token']
        pdf='/binflow/client/pods/1.pdf'
        docket='/binflow/pod/'+token
        self.assertEqual(main.get(pdf).status_code,404)
        sign_pod(self,1)
        self.assertIn('BF-000001',main.get('/binflow/client/pods').text)
        self.assertEqual(main.get(pdf).mimetype,'application/pdf')
        self.assertEqual(main.get(docket).status_code,200)
        self.assertEqual(other.get(pdf).status_code,403)
        self.assertEqual(other.get(docket).status_code,404)
        all_rights=['profiles.edit','profiles.schedule','invoices.view','bookings.view','bookings.add','bookings.edit','pods.view','pods.all','profiles.view','profiles.add','national.view',
                    'decomm.view','decomm.add','decomm.edit']
        self.rights(aid,all_rights,['pods.view'])
        self.assertEqual(main.get(pdf).status_code,404)
        self.assertEqual(main.get(docket+'/signature.png').status_code,404)
        sites=f'{CAL}/access/{aid}/sites'
        version=re.search('name="version" value="([^"]+)"',self.client.get(sites).text)[1]
        self.post(sites,dict(version=version,site_id=[3]))
        self.assertEqual(main.get(pdf).mimetype,'application/pdf')
        self.assertEqual(main.get(national).status_code,403)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_jobs SET pod_deleted_at='now' WHERE id=1")
        self.assertEqual(main.get(pdf).status_code,404)
        self.assertEqual(main.get(docket).status_code,404)

    def test_national_calendar_shares_draft_and_published_days_but_cannot_change_them(self):
        from binflow_route_calendar import RESET_ID
        from binflow_schedule import get_plan
        self.account('viewer',custom_permissions='yes',permission=['national.view'])
        self.account('ordinary')
        viewer=self.visit('viewer')
        ordinary=self.visit('ordinary')
        national='/binflow/client/local-pickups'
        office='/binflow/collection-calendar'
        query='?state=NSW&date=2026-11-09'
        bounds='?state=NSW&first=2026-11-09&last=2026-11-15'
        with sqlite3.connect(self.path) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("INSERT OR IGNORE INTO bf_calendar_rebuilds VALUES(?,'2026-10-26','{}','{}','now')",(RESET_ID,))
            _,plan=get_plan(conn,'NSW','2026-11-09')
            plan['days'][0]['items']=[dict(id='test-visit',kind='visit',title='West Sydney pickup',site_id=5,
                time='08:30',address='123 Depot Road',detail='2 × 1100L',notes='Use gate B')]
            conn.execute("""INSERT INTO bf_schedule_weeks(state,week_start,revision,status,plan_json,updated_at,updated_by)
                  VALUES('NSW','2026-11-09',1,'draft',?,'now',1)""",(json.dumps(plan),))
        for status in ('draft','published'):
            with sqlite3.connect(self.path) as conn:
                conn.execute('UPDATE bf_schedule_weeks SET status=?',(status,))
            for mode in ('week','month'):
                staff=self.client.get(office+query+'&view='+mode)
                page=viewer.get(national+query+'&view='+mode)
                self.assertEqual(page.status_code,200)
                for title in ['State collection calendar','West Sydney pickup',status.capitalize(),'Pickup progress']:
                    self.assertIn(title,page.text)
                    self.assertIn(title,staff.text)
                self.assertIn('data-expand-date',page.text)
                self.assertIn('data-calendar-readonly',page.text)
                for token in ['data-calendar-save','draggable="true"','APPROVE WEEK','/schedule/calendar-save','/binflow/admin','data-day-action']:
                    self.assertNotIn(token,page.text)
            weeks=viewer.get(national+'/weeks'+bounds).json['weeks']
            staff_weeks=self.client.get('/binflow/schedule/calendar-data'+bounds).json['weeks']
            self.assertEqual(weeks[0]['plan'],staff_weeks[0]['plan'])
            self.assertNotIn('token',weeks[0])
            self.assertEqual(viewer.get(national+'/progress'+bounds).json,self.client.get('/binflow/schedule/calendar-progress'+bounds).json)
        with viewer.session_transaction() as session:
            csrf=session['csrf']
        for part in ('','/weeks','/progress'):
            self.assertEqual(ordinary.get(national+part+bounds).status_code,403)
            self.assertEqual(viewer.post(national+part+bounds,data=dict(csrf=csrf)).status_code,405)
        self.assertNotEqual(viewer.get('/binflow/schedule/calendar-data'+bounds).status_code,200)
        self.assertIn(viewer.post('/binflow/schedule/calendar-save',data=dict(csrf=csrf,moves='[]')).status_code,(302,403))
        self.assertEqual(self.rows("SELECT revision FROM bf_schedule_weeks WHERE state='NSW'"),[dict(revision=1)])

    def test_profile_directory_shows_all_site_information_together(self):
        self.account('directory',custom_permissions='yes',permission=['profiles.view'])
        reader=self.visit('directory')
        path='/binflow/client/profiles'
        reader.get(path)
        with sqlite3.connect(self.path) as conn:
            conn.execute("""UPDATE bf_client_site_profiles SET contact_name='Pat Taylor',contact_email='pat@example.invalid',
                contact_number='0400 000 000',contact_verified='yes',asic_required='yes',group_name='Linen group',
                suburb='Silverwater',postcode='2141',schedule='Every Tuesday' WHERE location_id=5""")
            conn.execute('INSERT OR REPLACE INTO bf_site_requirements VALUES(5,1,7)')
        body=reader.get(path+'?state=NSW&per_page=all').text
        row=body.split('<tbody>')[1].split('</tr>')[0]
        for value in ['Alpha NSW','Client Alpha','Linen group','3 Client Road','Silverwater NSW 2141',
                'Pat Taylor','pat@example.invalid','0400 000 000','Contact verified · Yes','Every Tuesday','7 ×','ASIC required']:
            self.assertIn(value,row)
        self.assertNotIn('Edit profile',body)
        self.assertNotIn('Alpha QLD',body)
        self.assertIn('No sites match',reader.get(path+'?q=missing-site-name').text)

    def test_transfer_login_defaults_to_month_with_only_own_booking_previews(self):
        self.account('preview-one')
        self.account('preview-two')
        first=self.visit('preview-one')
        second=self.visit('preview-two')
        for client,company in ((first,'Own pickup'),(second,'Other pickup')):
            self.send(client,CLIENT+'/new',data(pickup_company=company))
        self.post(CAL+'/1/lock',dict(version=1))
        self.post(CAL+'/2/lock',dict(version=1))
        self.send(first,CLIENT+'/new',data(pickup_company='Own pending'))
        self.send(second,CLIENT+'/new',data(pickup_company='Other pending'))
        login=self.send(first,'/binflow/client/login?transfers=1',dict(username='preview-one',password='sample-password'))
        self.assertIn('class="active" aria-current="page" href=',login.text)
        self.assertNotIn('bf-date-grid-week',login.text)
        for view in ('month','week'):
            page=first.get(CLIENT+'?date=2026-11-11&view='+view)
            self.assertEqual(page.status_code,200)
            self.assertIn('it-booking-1',page.text)
            self.assertIn('Own pending',page.text)
            self.assertIn('Own pickup',page.text)
            self.assertIn('data-transfer-preview="1"',page.text)
            self.assertIn('href="/binflow/client/interstate-transfers/1"',page.text)
            self.assertNotIn('href="/binflow/interstate-transfers/1"',page.text)
            self.assertNotIn('Other pickup',page.text)
            self.assertNotIn('Other pending',page.text)
            self.assertEqual('bf-date-grid-week' in page.text,view=='week')
        self.assertNotIn('bf-date-grid-week',self.client.get(CAL).text)
        self.assertEqual(first.get(CLIENT+'/2').status_code,404)

    def test_delivered_bulk_booking_stays_on_its_pickup_date(self):
        self.account('delivery-client')
        client = self.visit('delivery-client')
        self.send(client,CLIENT+'/new',data(pickup_date='2026-11-12',delivery_date='2026-11-12'))
        self.assertEqual(self.post(CAL+'/1/bulk',dict(action='deliver')).status_code,409)
        self.post(CAL+'/1/lock',dict(version=1))
        self.send(client,CLIENT+'/1/purchase-order',dict(po_revision=0,po_number='PO-55'))
        self.assertNotIn('Mark delivered',client.get(CLIENT+'/1').text)
        page = self.post(CAL+'/1/bulk',dict(action='deliver'))
        self.assertEqual(page.status_code,200)
        self.assertIn('Delivery recorded',page.text)
        self.assertNotIn('Mark delivered',page.text)
        first = self.rows('SELECT bulk_dispatched_at,bulk_delivered_at FROM bf_interstate_bookings')[0]
        self.assertTrue(first['bulk_delivered_at'])
        self.assertIsNone(first['bulk_dispatched_at'])
        self.post(CAL+'/1/bulk',dict(action='deliver'))
        self.assertEqual(self.post(CAL+'/1/bulk',dict(action='dispatch')).status_code,409)
        self.assertEqual(first,self.rows('SELECT bulk_dispatched_at,bulk_delivered_at FROM bf_interstate_bookings')[0])
        for browser,base in ((client,CLIENT),(self.client,CAL)):
            for view in ('week','month'):
                page=browser.get(base+'?date=2026-11-12&view='+view).text
                self.assertEqual(page.count('class="it-event pickup"'),1)
                self.assertIn('data-po-status="received" data-delivered="true"',page)
                self.assertIn('>Delivered</span>',page)
                self.assertIn('PO-55',page)

    def test_dispatch_responses_are_office_only_on_all_client_surfaces(self):
        from io import BytesIO
        from openpyxl import load_workbook

        self.account('blocktexx1')
        portal=self.visit('blocktexx1')
        calendar='?date=2026-11-13'
        labels=[]
        with sqlite3.connect(self.path) as conn:
            actor=conn.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()[0]
        for target, who in [('driver:12','driver'),('supplier:23','supplier')]:
            for decision in (None,'approved','denied'):
                self.send(portal,CLIENT+'/new',data())
                bid=self.rows('SELECT MAX(id) AS id FROM bf_interstate_bookings')[0]['id']
                self.post(f'{CAL}/{bid}/lock',dict(version=1))
                with sqlite3.connect(self.path) as conn:
                    conn.execute("""INSERT INTO bf_load_dispatches(booking_id,version,event,target,recipient,address,
                        title,body,actor_id,status,decision,sent_at,decided_at)
                        VALUES(?,2,'Assigned',?,'Internal recipient','','','',?,'sent',?,'2028-06-18T14:37:00+10:00',?)""",
                        (bid,target,actor,decision,'2028-06-19T09:21:00+10:00' if decision else None))
                labels.append((decision.capitalize()+' by '+who) if decision else
                              ('Pending driver' if who=='driver' else 'Pending external supplier'))

        office=self.client.get(CAL+calendar)
        self.assertEqual(office.status_code,200)
        for label in labels:
            self.assertIn(label,office.text)
        updates=self.client.get(CAL+calendar+'&responses=1').json['bookings']
        self.assertEqual({r['label'] for r in updates.values()},set(labels))
        self.assertEqual(portal.get(CLIENT+calendar+'&responses=1').status_code,403)
        private=labels+['Internal recipient','18.06.2028','19.06.2028','data-dispatch-label','data-dispatch-preview','data-live-dispatch']
        for path in [CLIENT+calendar+'&view='+v for v in ('month','week')]+[CLIENT+'/1',CLIENT+'/6']:
            page=portal.get(path)
            self.assertEqual(page.status_code,200)
            self.assertIn('Scheduled',page.text)
            for value in private:
                self.assertNotIn(value,page.text)
        export=portal.get(CLIENT+calendar+'&export=month')
        self.assertEqual(export.status_code,200)
        sheet=load_workbook(BytesIO(export.data)).active
        contents=' '.join(str(v) for row in sheet.values for v in row)
        self.assertIn('Scheduled',contents)
        for value in private:
            self.assertNotIn(value,contents)

    def test_purchase_order_number_file_approval_and_account_permissions(self):
        import io
        from reportlab.pdfgen.canvas import Canvas
        aid=self.account('po-client')
        self.account('other-client')
        client=self.visit('po-client')
        other=self.visit('other-client')
        for requester in (client,client,other):
            self.assertEqual(self.send(requester,CLIENT+'/new',data(pickup_date='2026-11-12',delivery_date='2026-11-14')).status_code,200)
        path=CLIENT+'/1/purchase-order'
        fields=dict(po_revision=0,po_number='PO-100')
        self.assertEqual(self.send(client,path,fields).status_code,409)
        self.assertNotIn('id="purchase-order"',client.get(CLIENT+'/1').text)
        for bid in (1,2,3):
            self.post(f'{CAL}/{bid}/lock',dict(version=1))
        week=CLIENT+'?date=2026-11-13&view=week'
        self.assertEqual(client.get(week).text.count('data-po-status="required"'),2)
        self.assertEqual(self.send(other,path,fields).status_code,404)
        self.assertEqual(self.send(client,path,dict(po_revision=0,po_number=' ')).status_code,400)
        self.assertEqual(self.send(client,path,dict(fields,po_file=(io.BytesIO(b'not a PDF'),'wrong.pdf'))).status_code,400)
        self.assertEqual(self.send(client,path,dict(po_revision=0,po_file=(io.BytesIO(b'%PDF-1.7'),'incomplete.pdf'))).status_code,400)
        self.assertEqual(self.send(client,path,dict(po_revision=0,po_file=(io.BytesIO(b'x'*(5*1024*1024+1)),'large.pdf'))).status_code,400)
        self.assertEqual(self.rows('SELECT booking_id FROM bf_interstate_purchase_orders'),[])
        self.assertIn('PO-100',self.send(client,path,fields).text)
        self.assertEqual(client.get(path+'/file').status_code,404)
        self.assertEqual(client.get(path+'/file?preview=1').status_code,404)
        self.assertNotIn('Quick view PO',client.get(CLIENT+'/1').text)
        self.assertEqual(client.get(week).text.count('data-po-status="received"'),1)
        out=io.BytesIO()
        pdf=Canvas(out)
        pdf.drawString(50,750,'Purchase order 100')
        pdf.save()
        document=out.getvalue()
        def upload(revision):
            return dict(po_revision=revision,po_file=(io.BytesIO(document),'purchase order.pdf'))
        self.assertEqual(self.send(client,path,upload(0)).status_code,409)
        self.assertEqual(self.send(client,path,upload(1)).status_code,200)
        self.assertEqual(self.send(client,CLIENT+'/2/purchase-order',upload(0)).status_code,200)
        self.assertEqual(self.rows('SELECT booking_id,number,revision FROM bf_interstate_purchase_orders ORDER BY booking_id'),
            [dict(booking_id=1,number='PO-100',revision=2),dict(booking_id=2,number='',revision=1)])
        self.assertEqual(self.send(client,path,dict(fields,po_revision=2,po_number='PO-101')).status_code,200)
        response=client.get(path+'/file')
        self.assertEqual(response.data,document)
        self.assertEqual(response.mimetype,'application/pdf')
        self.assertIn('attachment',response.headers['Content-Disposition'])
        for browser, base in ((self.client,CAL),(client,CLIENT)):
            preview_url=base+'/1/purchase-order/file?preview=1'
            for page_url in (base+'/1', base+'?date=2026-11-12'):
                page=browser.get(page_url)
                self.assertIn('href="'+preview_url+'"',page.text)
                self.assertIn('data-preview="application/pdf"',page.text)
                self.assertIn('aria-labelledby="preview-name"',page.text)
            preview=browser.get(preview_url)
            self.assertEqual((preview.status_code,preview.data,preview.mimetype),(200,document,'application/pdf'))
            self.assertIn('inline;',preview.headers['Content-Disposition'])
            self.assertEqual(preview.headers['X-Frame-Options'],'SAMEORIGIN')
            self.assertIn("frame-ancestors 'self'",preview.headers['Content-Security-Policy'])
            self.assertIn('no-store',preview.headers['Cache-Control'])
        denied=other.get(path+'/file?preview=1')
        self.assertEqual(denied.status_code,404)
        self.assertEqual(denied.headers['X-Frame-Options'],'DENY')
        self.assertEqual(response.headers['X-Frame-Options'],'DENY')
        self.assertEqual(self.client.get(CAL+'/1/purchase-order/file').data,document)
        self.assertNotIn('PO-101',other.get(week).text)
        self.assertEqual(other.get(path+'/file').status_code,404)
        for view in ['week','month']:
            page=client.get(CLIENT+'?date=2026-11-13&view='+view).text
            self.assertEqual(page.count('data-po-status="received"'),2)
            self.assertIn('Purchase order legend',page)
        self.rights(aid,['invoices.view','bookings.view','bookings.add'],['bookings.view'])
        self.assertNotIn('Save PO',client.get(CLIENT+'/1').text)
        self.assertEqual(self.send(client,path,dict(fields,po_revision=3)).status_code,403)
        self.assertEqual(client.get(path+'/file').data,document)

    def test_po_quick_view_uses_current_image_without_another_upload(self):
        from io import BytesIO
        from PIL import Image
        self.account('image-client')
        client=self.visit('image-client')
        self.send(client,CLIENT+'/new',data())
        self.post(CAL+'/1/lock',dict(version=1))
        url=CAL+'/1/purchase-order'
        for revision, (fmt, name, mime) in enumerate([
                ('JPEG','first.jpg','image/jpeg'),('PNG','replacement.png','image/png')]):
            buf=BytesIO()
            Image.new('RGB',(12,12),'navy').save(buf,format=fmt)
            file_data=buf.getvalue()
            self.post(url,dict(po_revision=revision,po_file=(BytesIO(file_data),name)))
            preview=client.get(CLIENT+'/1/purchase-order/file?preview=1')
            self.assertEqual((preview.data,preview.mimetype),(file_data,mime))
            self.assertTrue(preview.headers['Content-Disposition'].startswith('inline;'))
            self.assertIn('data-preview="'+mime+'"',client.get(CLIENT+'/1').text)
            self.assertIn(name,self.client.get(CAL+'/1').text)

    def test_address_suggestions_are_available_on_staff_and_client_booking_forms(self):
        self.account('address-user',custom_permissions='yes',permission=['bookings.add','bookings.edit'])
        client=self.visit('address-user')
        self.send(client,CLIENT+'/new',data())
        for browser,base in ((client,CLIENT),(self.client,CAL)):
            for path in ('/new','/1/edit'):
                response=browser.get(base+path)
                self.assertEqual(response.status_code,200)
                self.assertIn("connect-src 'self' https://photon.komoot.io",response.headers['Content-Security-Policy'])
                for name in ('pickup_address','delivery_address'):
                    self.assertIn('aria-controls="'+name+'-options"',response.text)
                self.assertIn('binflow-address-search.js',response.text)
            self.assertNotIn('photon.komoot.io',browser.get(base).headers['Content-Security-Policy'])

    def test_billing_is_bound_to_login_and_companies_are_separate(self):
        aid=self.account('billing-user',custom_permissions='yes',permission=['bookings.add','bookings.edit'])
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_client_accounts SET name='Billing Pty Ltd' WHERE id=?",(aid,))
        client=self.visit('billing-user')
        page=client.get(CLIENT+'/new').text
        self.assertIn('value="Billing Pty Ltd" readonly',page)
        self.assertNotIn('name="job_type"',page)
        self.assertNotIn('name="client_name"',page)
        form=data(client_name='Unrelated business',job_type='external')
        for key in ('pickup_company','delivery_company'):
            self.assertEqual(self.send(client,CLIENT+'/new',dict(form,**{key:' '})).status_code,400)
        response=self.send(client,CLIENT+'/new',form)
        self.assertEqual(response.status_code,200)
        for name in ('Billing Pty Ltd','Sending Co','Receiving Co'):
            self.assertIn(name,response.text)
        self.assertEqual(self.rows('SELECT account_id,client_name,job_type FROM bf_interstate_bookings'),
                         [dict(account_id=aid,client_name='Billing Pty Ltd',job_type='internal')])
        self.post(CAL+'/1/edit',dict(form,version=1,reason='Subcontracted carrier confirmed'))
        self.send(client,CLIENT+'/1/edit',dict(form,version=2,job_type='internal',pickup_company='New sender'))
        self.assertEqual(self.rows('SELECT client_name,job_type,pickup_company,delivery_company FROM bf_interstate_bookings'),
                         [dict(client_name='Billing Pty Ltd',job_type='external',pickup_company='New sender',delivery_company='Receiving Co')])

    def test_freight_client_selector_opens_matrix_without_changing_prices(self):
        aid=self.account('blocktexx1')
        other=self.account('other-freight-client')
        matrix=f'{CAL}/access/{aid}/rates'
        values=matrix_fields(self.client.get(matrix).text)
        values['VIC:QLD:SEMI TRAILER']='123.45'
        self.post(matrix,values)
        before=self.rows('SELECT * FROM bf_interstate_rates ORDER BY account_id,origin,destination,vehicle')
        route='/binflow/freight-pricing'
        page=self.client.get(route+'?q=BlockTexx')
        self.assertEqual(page.status_code,200)
        self.assertIn(f'<option value="{aid}" selected>',page.text)
        self.assertIn(f'<option value="{other}"',page.text)
        self.assertIn('Go to pricing matrix',page.text)
        self.assertIn('Per-kg pickup charges',page.text)
        self.assertIn('Weekly fuel surcharge',page.text)
        self.assertIn('id="bf-menu-search"',page.text)
        self.assertIn('BlockTexx freight charges',page.text)
        for account in (aid,other):
            chosen=self.client.get(route+f'?client={account}')
            self.assertEqual(chosen.status_code,303)
            self.assertEqual(chosen.location,f'{CAL}/access/{account}/rates')
        self.assertEqual(self.client.get(route+'?client=bad').status_code,400)
        self.assertEqual(self.client.get(route+'?client=999999').status_code,404)
        self.assertIn('Select client',self.client.get(matrix).text)
        self.assertEqual(self.rows('SELECT * FROM bf_interstate_rates ORDER BY account_id,origin,destination,vehicle'),before)
        denied=self.visit('blocktexx1').get(route)
        self.assertEqual(denied.status_code,302)
        self.assertIn('/binflow/sign-in',denied.location)

    def test_rate_card_snapshot_client_isolation_and_bulk_vehicle_rules(self):
        aid=self.account('freight-client',custom_permissions='yes',permission=['bookings.add','bookings.edit'])
        self.account('second-client')
        path=f'{CAL}/access/{aid}/rates?origin=VIC'
        def save_rate(value):
            page=self.client.get(path)
            fields=matrix_fields(page.text)
            fields['VIC:QLD:SEMI TRAILER']=value
            self.assertEqual(self.post(path,fields).status_code,200)
        save_rate('123.45')
        first=self.visit('freight-client')
        second=self.visit('second-client')
        self.assertNotIn('12345',second.get(CLIENT+'/new').text)
        form=data(origin='VIC',destination='QLD',handling='scanned',shown_rate='12345',rate_cents='1')
        self.assertEqual(self.send(first,CLIENT+'/new',dict(form,vehicle='VAN')).status_code,400)
        self.assertEqual(self.send(first,CLIENT+'/new',dict(form,goods='')).status_code,400)
        self.assertEqual(self.send(first,CLIENT+'/new',form).status_code,200)
        self.assertEqual(self.rows('SELECT handling,vehicle,rate_cents FROM bf_interstate_bookings'),
                         [dict(handling='bulk',vehicle='SEMI TRAILER',rate_cents=12345)])
        self.assertEqual(second.get(CLIENT+'/1').status_code,404)
        self.assertEqual(second.get(CLIENT+'/1/edit').status_code,403)
        save_rate('0.00')
        self.assertEqual(self.send(first,CLIENT+'/new',form).status_code,200)
        self.assertEqual(self.send(first,CLIENT+'/new',data(shown_rate='12345')).status_code,400)
        self.assertEqual(self.send(first,CLIENT+'/1/edit',dict(form,version=1)).status_code,200)
        self.assertIn('123.45',first.get(CLIENT+'/1').text)
        self.assertIn('0.00',self.send(first,CLIENT+'/new',data(shown_rate='0')).text)
        reverse=data(origin='QLD',destination='VIC',shown_rate='')
        self.assertIn('Price to be confirmed',self.send(first,CLIENT+'/new',reverse).text)
        self.post(CAL+'/1/lock',dict(version=2))
        self.assertEqual(self.send(first,CLIENT+'/1/edit',dict(form,version=3)).status_code,409)

    def test_weekly_fuel_is_shared_and_booked_prices_are_preserved(self):
        from unittest.mock import patch
        fuel_path=CAL+'/access/fuel'
        self.assertEqual(self.post(fuel_path,dict(version=0,percent='-1')).status_code,400)
        self.assertEqual(self.post(fuel_path,dict(version=0,percent='12.50')).status_code,200)
        self.assertEqual(self.post(fuel_path,dict(version=0,percent='10')).status_code,409)
        self.assertEqual(self.post(fuel_path,dict(version=1,percent='1.001')).status_code,400)

        def configure(name,hourly):
            aid=self.account(name)
            path=f'{CAL}/access/{aid}/rates?origin=VIC'
            page=self.client.get(path).text
            self.assertIn('12.5%',page)
            fields=matrix_fields(page)
            fields.update({'VIC:QLD:SEMI TRAILER':'100.04','rigid_hourly':hourly})
            self.assertEqual(self.post(path,fields).status_code,200)
            return self.visit(name)

        first=configure('first-fuel','100.00')
        second=configure('second-fuel','200.00')
        local='/binflow/client/local-rigid/quote'
        self.assertEqual(first.get(fuel_path).status_code,302)
        self.assertEqual(self.send(first,CLIENT+'/new',data(vehicle='RIGID')).status_code,400)
        self.assertIn('value="RIGID"',first.get(CLIENT+'/new').text)
        self.assertEqual(self.post(CAL+'/new',data(vehicle='RIGID')).status_code,400)
        self.assertIn('$450.00',first.get(local+'?hours=2').text)
        self.assertIn('$450.00',first.get(local+'?hours=4').text)
        self.assertIn('$506.25',first.get(local+'?hours=4.5').text)
        self.assertIn('$900.00',second.get(local+'?hours=2').text)
        self.assertEqual(second.get(local+'?hours=-1').status_code,400)
        # Half-cent surcharge rounds up using the booked base amount.
        form=data(shown_rate='10004+1250')
        response=self.send(first,CLIENT+'/new',form)
        self.assertIn('$112.55',response.text)
        self.assertEqual(self.post(fuel_path,dict(version=1,percent='20')).status_code,200)
        self.assertEqual(self.send(second,CLIENT+'/new',data(shown_rate='10004+1250')).status_code,400)
        self.assertIn('$480.00',first.get(local+'?hours=1').text)
        self.assertIn('$960.00',second.get(local+'?hours=1').text)
        self.assertIn('$112.55',self.send(first,CLIENT+'/new',form).text)
        self.assertIn('$120.05',self.send(second,CLIENT+'/new',data(shown_rate='10004+2000')).text)
        self.app.config.update(SMTP_HOST='smtp.example.invalid',SMTP_FROM='operations@example.invalid')
        with patch('binflow_interstate.send_smtp') as send:
            self.post(CAL+'/1/lock',dict(version=1))
            body=send.call_args.args[1].get_content()
            for line in ('Base freight: AUD $100.04 ex GST','Fuel surcharge (12.5%): AUD $12.51 ex GST','Total: AUD $112.55 ex GST'):
                self.assertIn(line,body)

    def test_preexisting_rigid_freight_is_not_converted_to_hourly(self):
        from binflow_freight_rates import migrate
        aid=self.account('legacy-rigid',custom_permissions='yes',permission=['bookings.add','bookings.edit'])
        client=self.visit('legacy-rigid')
        self.send(client,CLIENT+'/new',data())
        with sqlite3.connect(self.path) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("UPDATE bf_interstate_bookings SET rate_cents=180000,vehicle='RIGID' WHERE id=1")
            conn.execute("INSERT INTO bf_interstate_rates VALUES(?,'VIC','QLD','RIGID',180000)",(aid,))
            migrate(conn)
        self.assertIn('Price to be confirmed',client.get('/binflow/client/local-rigid/quote').text)
        self.assertNotIn('180000',client.get(CLIENT+'/new').text)
        self.assertIn('$1,800.00',client.get(CLIENT+'/1').text)
        self.post(CAL+'/access/fuel',dict(version=0,percent='25'))
        response=self.send(client,CLIENT+'/1/edit',data(vehicle='RIGID',version='1',shown_rate='180000',origin='VIC',destination='QLD'))
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.send(client,CLIENT+'/1/edit',data(vehicle='RIGID',version='2',destination='NSW')).status_code,400)
        self.assertEqual(self.rows('SELECT rate_cents,fuel_bps FROM bf_interstate_bookings'),[dict(rate_cents=180000,fuel_bps=0)])

    def test_route_matrix_round_trip_prices_are_independent(self):
        from binflow_freight_rates import matrix_version
        aid=self.account('national-rates')
        path=f'{CAL}/access/{aid}/rates'
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO bf_interstate_rates VALUES(?,'WA','TAS','B-DOUBLE',99900)",(aid,))
        fields=matrix_fields(self.client.get(path+'?origin=NSW').text)
        expected={f'{start}:{end}:{vehicle}' for start in STATES for end in STATES if start!=end for vehicle in VEHICLES}
        self.assertEqual({key for key in fields if ':' in key},expected)
        self.assertEqual(fields['WA:TAS:B-DOUBLE'],'999.00')
        fields.update({'NSW:QLD:B-DOUBLE':'2000.00','QLD:NSW:B-DOUBLE':'1750.00',
                       'NSW:QLD:SEMI TRAILER':'1350.00','QLD:NSW:SEMI TRAILER':'0.00'})
        self.assertEqual(self.post(path,fields).status_code,200)
        self.assertEqual(self.post(path,fields).status_code,409)
        stored=matrix_fields(self.client.get(path).text)
        for key in expected:
            self.assertEqual(stored[key],fields[key])
        self.assertEqual(self.post(path,dict(stored,**{'NSW:QLD:B-DOUBLE':'123','WA:TAS:B-DOUBLE':'-2'})).status_code,400)
        incomplete=dict(stored)
        del incomplete['NT:ACT:B-DOUBLE']
        self.assertEqual(self.post(path,incomplete).status_code,400)
        self.assertEqual(matrix_fields(self.client.get(path).text),stored)
        # Pre-release per-state forms may still be open. A scoped save must preserve other states' rates.
        older={f'{dest}:{truck}':'' for dest in STATES if dest!='QLD' for truck in VEHICLES}
        older.update({'version':matrix_version({'NSW:B-DOUBLE':175000,'NSW:SEMI TRAILER':0},None),'NSW:B-DOUBLE':'1600'})
        self.assertEqual(self.post(path+'?origin=QLD',older).status_code,200)
        final=matrix_fields(self.client.get(path).text)
        self.assertEqual(final['QLD:NSW:B-DOUBLE'],'1600.00')
        self.assertEqual(final['QLD:NSW:SEMI TRAILER'],'')
        self.assertEqual(final['NSW:QLD:B-DOUBLE'],'2000.00')
        self.assertEqual(final['WA:TAS:B-DOUBLE'],'999.00')

    def test_vehicle_choice_local_booking_edits_confirmation_and_calendar(self):
        from unittest.mock import patch

        aid=self.account('local-customer',custom_permissions='yes',permission=['bookings.add','bookings.edit'])
        client=self.visit('local-customer')
        self.assertNotIn('/binflow/client/local-rigid/quote',client.get(CLIENT).text)
        page=client.get(CLIENT+'/new').text
        vehicle_select=page.split('<select name="vehicle"',1)[1].split('</select>',1)[0]
        self.assertEqual(re.findall(r'>([^<>]+)</option>',vehicle_select),['Select vehicle','RIGID','B DOUBLE','SEMI TRAILER'])

        def set_rate(rate):
            with sqlite3.connect(self.path) as conn:
                conn.execute('INSERT OR REPLACE INTO bf_rigid_hourly_rates VALUES(?,?)',(aid,rate))

        set_rate(12000)
        self.post(CAL+'/access/fuel',dict(version=0,percent='12.5'))
        form=data(vehicle='RIGID',origin='NSW',destination='NSW',hours='2',handling='scanned',shown_rate='48000+1250')
        for changes in [dict(destination='VIC'),dict(hours=''),dict(hours='0'),dict(hours='-1'),dict(hours='2.777'),dict(shown_rate='1')]:
            self.assertEqual(self.send(client,CLIENT+'/new',dict(form,**changes)).status_code,400)
        self.assertEqual(self.rows('SELECT id FROM bf_interstate_bookings'),[])
        response=self.send(client,CLIENT+'/new',form)
        self.assertEqual(response.status_code,200)
        self.assertIn('Billable 4 hours',response.text)
        self.assertIn('$540.00',response.text)
        self.assertEqual(self.rows('SELECT rigid_hours_units,rigid_hourly_cents,rate_cents,fuel_bps,delivery_date,handling FROM bf_interstate_bookings'),
                         [dict(rigid_hours_units=200,rigid_hourly_cents=12000,rate_cents=48000,fuel_bps=1250,delivery_date=form['pickup_date'],handling='bulk')])
        self.assertIn('Local RIGID',self.client.get(CAL).text)
        set_rate(18000)
        self.post(CAL+'/access/fuel',dict(version=1,percent='20'))
        self.send(client,CLIENT+'/new',form)
        self.assertEqual(len(self.rows('SELECT id FROM bf_interstate_bookings')),1)
        edited=self.send(client,CLIENT+'/1/edit',dict(form,hours='5.25',version=1,shown_rate='63000+1250'))
        self.assertIn('$708.75',edited.text)
        self.app.config.update(SMTP_HOST='smtp.example.invalid',SMTP_FROM='office@example.invalid')
        with patch('binflow_interstate.send_smtp') as mail:
            self.post(CAL+'/1/lock',dict(version=2))
            msg=mail.call_args.args[1]
            self.assertIn('local RIGID',msg['Subject'])
            self.assertIn('Billable hours: 5.25',msg.get_content())
            self.assertIn('AUD $708.75 ex GST',msg.get_content())
        self.assertIn('Local RIGID · NSW',client.get(CLIENT+'?date='+form['pickup_date']).text)
        self.assertEqual(self.send(client,CLIENT+'/1/edit',dict(form,version=3)).status_code,409)

    def test_unpriced_local_booking_gets_hourly_price_when_locked(self):
        aid=self.account('pending-local')
        client=self.visit('pending-local')
        response=self.send(client,CLIENT+'/new',data(vehicle='RIGID',hours='3.5',origin='VIC',destination='VIC'))
        self.assertIn('Price to be confirmed',response.text)
        with sqlite3.connect(self.path) as conn:
            conn.execute('INSERT INTO bf_rigid_hourly_rates VALUES(?,?)',(aid,10100))
        self.post(CAL+'/1/lock',dict(version=1))
        self.assertIn('$404.00',client.get(CLIENT+'/1').text)
