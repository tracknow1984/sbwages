import csv
import io
import re
import sqlite3
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash
import test_binflow as legacy


class DailyPODTests(unittest.TestCase):
    setUp = legacy.BinFlowTests.setUp
    tearDown = legacy.BinFlowTests.tearDown
    post = legacy.BinFlowTests.post
    rows = legacy.BinFlowTests.rows
    login = legacy.BinFlowTests.login
    job = legacy.BinFlowTests.job
    def initial_delivery(self):
        legacy.BinFlowTests.initial_delivery(self)
        from pod_helpers import sign_pod
        sign_pod(self,1)
    exchange = legacy.BinFlowTests.exchange

    def file(self, action, version=None, follow=True):
        if version is None: version = self.rows('SELECT pod_version FROM bf_jobs WHERE id=1')[0]['pod_version']
        return self.post('/binflow/pods/1/file', dict(action=action, version=version), follow=follow)

    def email_form(self):
        page = self.client.get('/binflow/pods/1/email')
        self.assertEqual(page.status_code, 200)
        return dict(request_key=re.search(r'name="request_key" value="([^"]+)"', page.text).group(1),
                    version=self.rows('SELECT pod_version FROM bf_jobs WHERE id=1')[0]['pod_version'],
                    recipient='recipient@example.com', message='Please find your POD attached.')

    def client_portal(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("""INSERT INTO bf_client_accounts(id,username,name,password_hash,created_at,updated_at,updated_by)
                VALUES(1,'client','Client','unused','2026-10-19','2026-10-19','Admin')""")
            conn.execute('INSERT INTO bf_client_account_scope VALUES(1,1)')
        client=self.app.test_client()
        with client.session_transaction() as s:s['bf_client_uid']=1;s['bf_client_version']=1
        return client

    def test_pod_totals_include_all_filtered_rows(self):
        from binflow_pods import pod_totals
        rows=[dict(net=10000,collection_bins=1,pod_signed_at='signed',rate_units=16000) for _ in range(30)]
        rows.append(dict(net=None,collection_bins=1,pod_signed_at=None,rate_units=16000))
        self.assertEqual(pod_totals(rows,True),dict(count=31,signed=30,net=300000,pickup_value=48000))
        self.assertIsNone(pod_totals(rows,False)['pickup_value'])
        self.assertIsNone(pod_totals([])['net'])

    def test_daily_pods_month_search_and_export(self):
        self.initial_delivery()
        self.job(collect=(1,))
        url='/binflow/pods?period=month&month=2026-10&q=BF-000002'
        page=self.client.get(url)
        self.assertEqual(page.status_code,200)
        self.assertIn('01 Oct 2026 – 31 Oct 2026',page.text)
        self.assertIn('BF-000002',page.text)
        self.assertNotIn('BF-000001',page.text)
        self.assertIn('Showing 1–1 of 1 PODs',page.text)
        self.assertIn('All matching collections (all pages)',page.text)
        report=self.client.get('/binflow/pods/export.csv?period=month&month=2026-10&q=BF-000002')
        self.assertEqual(report.status_code,200)
        self.assertIn('BF-000002',report.text)
        self.assertNotIn('BF-000001',report.text)
        self.assertEqual(self.client.get('/binflow/pods?period=month&month=2026-99').status_code,400)
        self.assertIn('No matching PODs',self.client.get('/binflow/pods?period=month&month=2026-11').text)

    def test_daily_pods_separate_rollouts_and_collections(self):
        self.initial_delivery()
        self.job(collect=(1,),deliver=(3,))
        url='/binflow/pods?date=2026-10-19'
        all_pods=self.client.get(url).text
        self.assertIn('Bin roll out PODs',all_pods)
        self.assertIn('Collection / weighted PODs',all_pods)
        for kind, included, excluded in [('rollout','BF-000001','BF-000002'),
                                          ('collection','BF-000002','BF-000001')]:
            page=self.client.get(url+'&pod_type='+kind)
            self.assertEqual(page.status_code,200)
            self.assertIn(included,page.text)
            self.assertNotIn(excluded,page.text)
            csv_result=self.client.get('/binflow/pods/export.csv?date=2026-10-19&pod_type='+kind)
            self.assertEqual(csv_result.status_code,200)
            self.assertIn(included,csv_result.text)
            self.assertNotIn(excluded,csv_result.text)
        self.assertEqual(self.client.get(url+'&pod_type=invalid').status_code,400)

    def test_admin_force_completion_closes_only_the_selected_pod(self):
        self.job(deliver=(1,))
        self.job(deliver=(2,),site=4)
        listing = '/binflow/pods?date=2026-10-19&view=unfinished'
        self.assertIn('Awaiting sign off (2)', self.client.get(listing).text)
        self.assertIn('Awaiting sign off (0)', self.client.get(listing+'&state=NSW').text)
        self.assertIn('Awaiting sign off (0)', self.client.get(listing.replace('10-19','10-20')).text)
        route = '/binflow/pods/1/force-complete?date=2026-10-19&period=week&state=QLD'
        page = self.client.get(route)
        self.assertEqual(page.status_code,200)
        review = re.search(r'name="review" value="([^"]+)"',page.text)[1]
        fields = dict(review=review, reason='Depot confirmed by phone.', confirm='yes')
        self.assertEqual(self.client.post(route,data=fields).status_code,400)
        for field, value, message in [('reason','','Enter a reason'),('confirm','','Confirm the administrator'),
                                      ('review','old','This POD changed')]:
            self.assertIn(message,self.post(route,{**fields,field:value}).text)
        self.assertIsNone(self.rows('SELECT pod_signed_at FROM bf_jobs WHERE id=1')[0]['pod_signed_at'])
        before = {t:self.rows('SELECT * FROM '+t) for t in ('bf_bins','bf_events','bf_job_bins')}
        result = self.post(route,fields)
        self.assertIn('Awaiting sign off (1)',result.text)
        self.assertIn('BF-000002',result.text)
        self.assertEqual(result.request.args['period'],'week')
        self.assertEqual(result.request.args['state'],'QLD')
        first, second = self.rows('SELECT * FROM bf_jobs ORDER BY id')
        self.assertTrue(first['pod_signed_at'] and first['pod_signed_by'] and first['pod_signed_name'])
        self.assertEqual(first['pod_override_reason'],fields['reason'])
        self.assertIsNone(first['pod_signature'])
        self.assertEqual(first['status'],'scheduled')
        self.assertIsNone(first['collected_at'])
        self.assertIsNone(second['pod_signed_at'])
        for t, rows in before.items():
            self.assertEqual(self.rows('SELECT * FROM '+t),rows)
        self.assertIn('already been closed',self.post(route,fields).text)
        self.assertEqual(len(self.rows("SELECT id FROM bf_pod_history WHERE action LIKE 'POD force-completed%'")),1)
        self.assertIn('Admin force-completed',self.client.get(listing.replace('unfinished','signed')).text)
        client = self.client_portal()
        self.assertEqual(client.get('/binflow/client/pods/1.pdf').mimetype,'application/pdf')
        self.assertEqual(client.get('/binflow/client/pods/2.pdf').status_code,404)
        self.assertIn(fields['reason'],client.get('/binflow/pod/'+first['pod_token']).text)
        self.exchange(1,(1,))
        page = self.client.get('/binflow/pickups/1/pod').text
        for expected in ('Administrator sign-off','Planned delivery','Unverified',fields['reason']):
            self.assertIn(expected,page)
        self.assertNotIn('agreed unattended exchange',page)

    def test_force_completion_with_outstanding_warehouse_weights(self):
        from pypdf import PdfReader
        self.initial_delivery()
        self.job(collect=(1,2))
        self.exchange(2,(1,2))
        self.post('/binflow/pickups/2/receive',dict(confirmed=[1,2]))
        first = self.rows('SELECT id FROM bf_job_bins WHERE job_id=2 ORDER BY id')[0]['id']
        self.post(f'/binflow/pickups/2/weigh/{first}',dict(gross=15,tare=5,confirm_tare='yes'))
        route = '/binflow/pods/2/force-complete'
        page = self.client.get(route).text
        self.assertIn('1 of 2 collection bins',page)
        review = re.search(r'name="review" value="([^"]+)"',page)[1]
        self.post(route, dict(review=review,confirm='yes',reason='Site closed with one weight outstanding.'))
        self.assertIn('Awaiting sign off (0)',self.client.get('/binflow/pods?date=2026-10-19').text)
        self.assertEqual([r['net_g'] for r in self.rows('SELECT net_g FROM bf_job_bins WHERE job_id=2 ORDER BY id')],[10000,None])
        pdf = self.client_portal().get('/binflow/client/pods/2.pdf')
        self.assertEqual(pdf.mimetype,'application/pdf')
        document = ' '.join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.data)).pages)
        self.assertIn('Administrator sign-off',document)
        self.assertIn('Recorded net weight: Unverified',document)

    def test_force_completion_requires_admin_and_current_handover(self):
        self.job(deliver=(1,))
        route='/binflow/pods/1/force-complete'
        review=re.search(r'name="review" value="([^"]+)"',self.client.get(route).text)[1]
        self.exchange(1,(1,))
        data=dict(review=review,reason='Reviewed docket',confirm='yes')
        self.assertIn('This POD changed',self.post(route,data).text)
        with sqlite3.connect(self.path) as conn:
            conn.execute("""INSERT INTO users(role,first_name,last_name,email,username,password_hash,extra_business_roles,working_state)
                VALUES('employee','Warehouse','User','wh@example.com','wh',?,'warehouse','QLD')""",
                         (generate_password_hash('test-admin-password'),))
        self.post('/logout')
        self.login('employee','wh')
        self.assertEqual(self.client.get(route).status_code,403)
        self.assertEqual(self.post(route,data).status_code,403)
        self.assertNotIn('/force-complete',self.client.get('/binflow/pods?date=2026-10-19').text)
        self.assertIsNone(self.rows('SELECT pod_signed_at FROM bf_jobs')[0]['pod_signed_at'])

    def test_phone_queue_does_not_take_bins_from_another_docket(self):
        self.initial_delivery()
        self.job(collect=(1,))
        self.job(collect=(2,))
        for jid,bid in [(2,1),(3,2)]:
            self.exchange(jid,(bid,))
            self.post(f'/binflow/pickups/{jid}/receive',dict(confirmed=[bid]))
        first,other=self.rows("SELECT id,bin_code FROM bf_job_bins WHERE direction='collect' ORDER BY job_id")
        scan='/binflow/warehouse/scan'
        self.assertEqual(self.post(scan,dict(job=2,flow='phone',code=other['bin_code'])).status_code,409)
        self.assertTrue(self.post(scan,dict(job=2,flow='phone',code=first['bin_code'])).json['ok'])
        result=self.post(f"/binflow/pickups/2/weigh/{first['id']}",
                         dict(return_to='phone',gross=55,tare=5,confirm_tare='yes'))
        self.assertIn('>POD Sign Off</a>',result.text)
        self.assertNotIn('data-scan-form',result.text)
        queue=self.client.get('/binflow/warehouse/weigh-now')
        self.assertIn('data-scan-form',queue.text)
        self.assertIn('>POD Sign Off</a>',queue.text)

    def test_single_bin_next_and_read_only_receipt(self):
        self.initial_delivery()
        self.job(collect=(1,2))
        self.exchange(2,(1,2))
        self.post('/binflow/pickups/2/receive',dict(confirmed=[1,2]))
        first,second=self.rows("SELECT id,bin_code FROM bf_job_bins WHERE job_id=2 AND direction='collect' ORDER BY bin_code")
        def url(row):
            return '/binflow/pickups/2/weigh/'+str(row['id'])
        form=dict(gross='55',tare='5',confirm_tare='yes',return_to='bin')
        self.assertEqual(self.client.get('/binflow/pickups/2').text.count('name="gross"'),1)
        saved=self.post(url(first),form)
        self.assertEqual(saved.request.path,url(first))
        self.assertIn('Weight saved · Locked',saved.text)
        self.assertIn('Next bin · '+second['bin_code'],saved.text)
        self.assertNotIn('name="gross"',saved.text)
        self.assertNotIn(url(first)+'#weigh-',self.client.get('/binflow/pods').text)
        self.assertIn('cannot be overwritten',self.post(url(first),dict(form,gross='99')).text)
        self.assertEqual(self.rows('SELECT gross_g FROM bf_job_bins WHERE id=?',(first['id'],))[0]['gross_g'],55000)
        self.assertEqual(self.client.get(url(second)).text.count('name="gross"'),1)
        self.assertIn('No more bins',self.post(url(second),form).text)

    def test_returns_survive_date_changes_and_week_closes_only_after_signature(self):
        from pod_helpers import sign_pod
        self.initial_delivery()
        self.job(collect=(1,2))
        self.exchange(2,(1,2))
        first,second=self.rows('SELECT id,bin_id FROM bf_job_bins WHERE job_id=2 ORDER BY bin_id')
        with sqlite3.connect(self.path) as conn:
            conn.execute("""UPDATE bf_jobs SET scan_mode=1,collected_at='2026-10-16T13:00:00+10:00'
                WHERE id=2""")
            conn.execute("UPDATE bf_job_bins SET returned_at='2026-10-16T17:00:00+10:00' WHERE id=?", (first['id'],))
            conn.execute("UPDATE bf_bins SET status='received',location_id=1 WHERE id=1")
        url='/binflow/pods?date=2026-10-12'
        page=self.client.get(url).text
        self.assertIn('/binflow/bins/1/qr.png',page)
        self.assertNotIn('/binflow/bins/2/qr.png',page)
        self.assertIn('2d 15h waiting',page)
        self.assertIn('1 overdue',page)
        self.assertIn('0 / 2',page)
        form=dict(gross=15,tare=5,confirm_tare='yes',return_to='pods',date='2026-10-12')
        saved=self.post(f"/binflow/pickups/2/weigh/{first['id']}",form,follow=False)
        self.assertIn(url+'#pending-weigh-ins',saved.location)
        page=self.client.get(url).text
        self.assertNotIn('/binflow/bins/1/qr.png',page)
        self.assertIn('1 / 2',page)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE bf_jobs SET status='received',received_at='2026-10-19T08:00:00+10:00' WHERE id=2")
            conn.execute("UPDATE bf_job_bins SET returned_at='2026-10-19T08:00:00+10:00' WHERE id=?",(second['id'],))
            conn.execute("UPDATE bf_bins SET status='received',location_id=1 WHERE id=2")
        self.post(f"/binflow/pickups/2/weigh/{second['id']}",form)
        page=self.client.get(url).text
        self.assertIn('2 / 2',page)
        self.assertIn('1 overdue',page)
        self.assertIn('Check run &amp; sign off',page)
        self.assertEqual(self.client_portal().get('/binflow/client/pods/2.pdf').status_code,404)
        sign_pod(self,2)
        page=self.client.get(url).text
        self.assertNotIn('1 overdue',page)
        self.assertIn('1 signed after week-end',page)
        self.assertIn('1 / 1',page)

    def test_queue_groups_legacy_receipts_and_limits_warehouse_qrs(self):
        self.initial_delivery()
        self.job(collect=(1,))
        self.exchange(2,(1,))
        self.post('/binflow/pickups/2/receive',dict(confirmed=[1]))
        self.post('/binflow/bins',dict(warehouse_id=2,size_id=1,quantity=1,tare=5))
        self.job(deliver=(7,),site=5,warehouse=2)
        self.exchange(3,(7,))
        self.job(collect=(7,),site=5,warehouse=2)
        self.exchange(4,(7,))
        self.post('/binflow/pickups/4/receive',dict(confirmed=[7]))
        url='/binflow/pods?date=2026-10-22'
        page=self.client.get(url).text
        for value in ('<h3>NSW','<h3>QLD','/binflow/bins/1/qr.png','/binflow/bins/7/qr.png','2 bins'):
            self.assertIn(value,page)
        with sqlite3.connect(self.path) as conn:
            uid=conn.execute("""INSERT INTO users(role,first_name,last_name,email,username,password_hash,extra_business_roles,working_state)
                VALUES('employee','Warehouse','User','wh@example.com','wh',?,'warehouse','QLD')""",
                (generate_password_hash('test-admin-password'),)).lastrowid
        self.post('/logout');self.login('employee','wh')
        page=self.client.get(url).text
        self.assertIn('/binflow/bins/1/qr.png',page)
        self.assertNotIn('/binflow/bins/7/qr.png',page)
        self.assertEqual(self.client.get('/binflow/bins/1/qr.png').mimetype,'image/png')
        self.assertEqual(self.client.get('/binflow/bins/7/qr.png').status_code,404)
        self.assertEqual(self.client.get('/binflow/bins/2/qr.png').status_code,404)
        with sqlite3.connect(self.path) as conn:
            conn.execute('INSERT INTO bf_bale_managers(user_id,warehouse_id) VALUES(?,2)',(uid,))
        self.assertNotIn('/binflow/bins/1/qr.png',self.client.get(url).text)
        self.assertEqual(self.client.get('/binflow/bins/1/qr.png').status_code,404)

    def test_period_downloads_match_selected_dates_and_portal_access(self):
        import zipfile
        self.initial_delivery()
        client=self.client_portal()
        dates='?date=2026-10-25&period=week'
        self.assertIn('19 Oct 2026 – 25 Oct 2026',self.client.get('/binflow/pods'+dates).text)
        export='/binflow/pods/export'
        table=self.post(export+dates,dict(selection='period'))
        self.assertEqual(table.mimetype,'application/vnd.ms-excel')
        self.assertTrue(table.data.startswith(bytes.fromhex('d0cf11e0a1b11ae1')))
        self.assertIn(b'BF-000001',table.data)
        self.assertNotIn(b'BF-000001',self.post(export+'?date=2026-11-01&period=month',dict(selection='period')).data)
        self.assertEqual(self.post(export+dates,dict(selected='1',format='zip')).mimetype,'application/zip')
        with client.session_transaction() as session:
            session['csrf']='client-csrf'
        url='/binflow/client/pods'+dates
        form=dict(csrf='client-csrf',selected='1',format='zip')
        zipped=client.post(url,data=form)
        with zipfile.ZipFile(io.BytesIO(zipped.data)) as batch:
            self.assertEqual(batch.namelist(),['BF-000001.pdf'])
        self.assertEqual(client.post(url,data=dict(form,selected='999999')).status_code,404)
        self.file('delete')
        self.assertEqual(client.post(url,data=form).status_code,404)

    def test_filing_preserves_stock_history_and_client_visibility(self):
        self.initial_delivery(); client=self.client_portal()
        before={table:self.rows('SELECT * FROM '+table) for table in ('bf_bins','bf_job_bins','bf_events')}
        job=self.rows('SELECT * FROM bf_jobs')[0]
        self.assertEqual(job['status'],'complete')
        page=self.client.get('/binflow/pods?date=2026-10-19').text
        for text in ('Archive','Delete','Email','Export PDF','Export list CSV'):self.assertIn(text,page)
        self.file('archive')
        self.assertNotIn('BF-000001',self.client.get('/binflow/pods?date=2026-10-19').text)
        self.assertIn('BF-000001',self.client.get('/binflow/pods?date=2026-10-19&view=archived').text)
        self.assertIn('BF-000001',client.get('/binflow/client/pods?date=2026-10-19').text)
        self.assertEqual(client.get('/binflow/client/pods/1.pdf').status_code,200)
        self.file('delete')
        self.assertIn('BF-000001',self.client.get('/binflow/pods?date=2026-10-19&view=deleted').text)
        self.assertNotIn('BF-000001',client.get('/binflow/client/pods?date=2026-10-19').text)
        self.assertEqual(client.get('/binflow/client/pods/1.pdf').status_code,404)
        for path in ('/binflow/pickups/1/pod','/binflow/pickups/1/pod.pdf','/binflow/pods/1/email'):
            self.assertEqual(self.client.get(path).status_code,410,path)
        self.assertEqual(self.client.get('/binflow/pickups/1').status_code,200)
        self.file('restore')
        self.assertIn('BF-000001',self.client.get('/binflow/pods?date=2026-10-19').text)
        self.assertEqual(client.get('/binflow/client/pods/1.pdf').status_code,200)
        after=self.rows('SELECT * FROM bf_jobs')[0]
        for key,value in job.items():
            if key!='pod_version':self.assertEqual(after[key],value,key)
        for table,value in before.items():self.assertEqual(self.rows('SELECT * FROM '+table),value)
        self.assertEqual([h['action'] for h in self.rows('SELECT * FROM bf_pod_history')],['Warehouse weights checked and POD signed off','archive','delete','restore'])

    def test_only_completed_pods_and_admin_with_csrf_can_be_filed(self):
        self.job(deliver=(1,2))
        self.assertIn('Finish the handover',self.file('delete').text)
        self.assertIsNone(self.rows('SELECT pod_deleted_at FROM bf_jobs')[0]['pod_deleted_at'])
        self.assertEqual(self.client.get('/binflow/pods/1/email').status_code,400)
        self.exchange(1,(1,2))
        from pod_helpers import sign_pod
        sign_pod(self,1)
        self.assertEqual(self.client.post('/binflow/pods/1/file',data=dict(action='delete',version=0)).status_code,400)
        self.file('archive')
        self.assertIn('This POD changed',self.file('delete',0).text)
        self.assertIsNone(self.rows('SELECT pod_deleted_at FROM bf_jobs')[0]['pod_deleted_at'])
        with sqlite3.connect(self.path) as conn:
            uid=conn.execute("""INSERT INTO users(role,first_name,email,username,password_hash,business_role,working_state)
                VALUES('employee','Driver','driver@example.com','driver',?,'driver','QLD')""",
                (generate_password_hash('test-admin-password'),)).lastrowid
            conn.execute('UPDATE bf_jobs SET driver_id=?',(uid,))
        self.post('/logout');self.login('employee','driver')
        for path in ('/binflow/pods/1/email','/binflow/pods/export.csv?date=2026-10-19','/binflow/pods?view=deleted','/binflow/pods?view=archived'):
            self.assertEqual(self.client.get(path).status_code,403,path)
        self.assertEqual(self.file('delete').status_code,403)
        self.assertEqual(self.post('/binflow/pods/1/email',{}).status_code,403)

    def test_csv_respects_date_filing_and_neutralises_formula_values(self):
        self.initial_delivery()
        with sqlite3.connect(self.path) as conn:conn.execute("UPDATE bf_jobs SET site_name='=HYPERLINK(\"bad\")' WHERE id=1")
        response=self.client.get('/binflow/pods/export.csv?date=2026-10-19')
        data=list(csv.reader(io.StringIO(response.data.decode('utf-8-sig'))))
        self.assertEqual(len(data),2);self.assertEqual(data[1][0],'BF-000001');self.assertTrue(data[1][3].startswith("'="))
        self.assertIn('PODs-2026-10-19-active.csv',response.headers['Content-Disposition'])
        self.file('archive')
        self.assertNotIn(b'BF-000001',self.client.get('/binflow/pods/export.csv?date=2026-10-19').data)
        self.assertIn(b'BF-000001',self.client.get('/binflow/pods/export.csv?date=2026-10-19&view=archived').data)
        self.assertNotIn(b'BF-000001',self.client.get('/binflow/pods/export.csv?date=2026-10-20&view=archived').data)
        self.assertEqual(self.client.get('/binflow/pods/export.csv?view=invalid').status_code,400)

    def test_email_attaches_actual_pdf_records_delivery_and_deduplicates(self):
        self.initial_delivery()
        self.app.config.update(SMTP_HOST='smtp.example.com',SMTP_FROM='ops@example.com',SMTP_USERNAME='ops',SMTP_PASSWORD='test')
        values=self.email_form()
        with patch('binflow_pods.smtplib.SMTP') as smtp:
            response=self.post('/binflow/pods/1/email',values)
            self.assertIn('POD emailed to recipient@example.com.',response.text)
            server=smtp.return_value.__enter__.return_value
            server.starttls.assert_called_once();server.login.assert_called_once_with('ops','test')
            msg=server.send_message.call_args.args[0]
            self.assertEqual(msg['To'],'recipient@example.com')
            attachment=next(msg.iter_attachments())
            self.assertEqual(attachment.get_filename(),'BF-000001-POD.pdf')
            self.assertEqual(attachment.get_content_type(),'application/pdf')
            self.assertTrue(attachment.get_payload(decode=True).startswith(b'%PDF-'))
            self.assertIn('already been sent',self.post('/binflow/pods/1/email',values).text)
            server.send_message.assert_called_once()
        saved=self.rows('SELECT * FROM bf_pod_emails')
        self.assertEqual(len(saved),1);self.assertEqual(saved[0]['status'],'sent');self.assertTrue(saved[0]['sent_at'])

    def test_email_validation_config_failure_and_stale_form_never_claim_success(self):
        self.initial_delivery();self.app.config.update(SMTP_HOST='',SMTP_FROM='')
        values=self.email_form()
        self.assertIn('Email is not connected',self.post('/binflow/pods/1/email',values).text)
        self.app.config.update(SMTP_HOST='smtp.example.com',SMTP_FROM='ops@example.com')
        with patch('binflow_pods.smtplib.SMTP') as smtp:
            for recipient in ('bad','a@example.com,b@example.com','a@example.com\r\nBcc: b@example.com'):
                self.assertEqual(self.post('/binflow/pods/1/email',{**values,'recipient':recipient}).status_code,400)
            self.assertEqual(self.client.post('/binflow/pods/1/email',data=values).status_code,400)
            self.assertEqual(self.post('/binflow/pods/1/email',{**values,'request_key':'wrong'}).status_code,400)
            self.file('archive')
            self.assertEqual(self.post('/binflow/pods/1/email',values).status_code,409)
            smtp.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM bf_pod_emails'),[])
        values=self.email_form()
        with patch('binflow_pods.smtplib.SMTP',side_effect=OSError('offline')):
            response=self.post('/binflow/pods/1/email',values)
        self.assertEqual(response.status_code,502);self.assertIn('could not be emailed',response.text)
        row=self.rows('SELECT * FROM bf_pod_emails')[0];self.assertEqual(row['status'],'failed');self.assertIsNone(row['sent_at'])
        with patch('binflow_pods.smtplib.SMTP') as smtp:
            self.assertEqual(self.post('/binflow/pods/1/email',values).status_code,409);smtp.assert_not_called()


if __name__=='__main__':unittest.main()
