from io import BytesIO
import re
import sqlite3
import unittest

from openpyxl import load_workbook

import test_binflow_client_permissions as permissions
from binflow_adhoc import migrate
from test_binflow_interstate import CAL, CLIENT


class AdhocCalendarTests(unittest.TestCase):
    setUp = permissions.PortalPermissionTests.setUp
    tearDown = permissions.PortalPermissionTests.tearDown
    rows = permissions.PortalPermissionTests.rows
    login = permissions.PortalPermissionTests.login
    post = permissions.PortalPermissionTests.post
    account = permissions.PortalPermissionTests.account
    visit = permissions.PortalPermissionTests.visit
    send = permissions.PortalPermissionTests.send

    def submit(self, client):
        path = '/binflow/client/adhoc-collection'
        form = client.get(path)
        token = re.search(r'name="token" value="([^"]+)"',form.text)[1]
        size = self.rows('SELECT id FROM bf_sizes ORDER BY litres LIMIT 1')[0]['id']
        response = self.send(client,path,dict(site_id='3',token=token,kind=['Bag','Bin'],
                                              size=['',str(size)],quantity=['7','3']))
        self.assertEqual(response.status_code,200)
        return self.rows('SELECT id FROM bf_adhoc_requests WHERE token=?',(token,))[0]['id']

    def test_approval_places_one_collection_on_chosen_date_in_correct_calendars(self):
        self.account('blocktexx1')
        self.account('other-client')
        owner = self.visit('blocktexx1')
        other = self.visit('other-client')
        review = '/binflow/collection-requests/adhoc/'
        rid = self.submit(owner)
        declined = self.submit(owner)
        tag = f'id="adhoc-{rid}"'
        query = '?date=2026-12-02&state=QLD'
        self.assertNotIn(tag,self.client.get(CAL+query).text)
        self.assertEqual(self.post(review+str(rid),dict(decision='Approved',collection_date='2026-02-30')).status_code,400)
        self.assertEqual(self.rows('SELECT status FROM bf_adhoc_requests WHERE id=?',(rid,))[0]['status'],'Pending')
        response = self.post(review+str(rid),dict(decision='Approved',collection_date='2026-12-03'))
        self.assertIn('View on All Transfers',response.text)
        self.post(review+str(rid),dict(decision='Approved',collection_date='2026-12-09'))
        self.post(review+str(declined),dict(decision='Declined',collection_date=''))
        for view in ('month','week'):
            for user,path in ((self.client,CAL),(owner,CLIENT)):
                page = user.get(path+query+'&view='+view).text
                self.assertEqual(page.count(tag),1)
                cell = page[:page.index(tag)].rsplit('<td ',1)[1]
                self.assertIn('datetime="2026-12-03"',cell)
                self.assertNotIn(f'id="adhoc-{declined}"',page)
                self.assertIn('7 × bag',page)
        self.assertNotIn(tag,other.get(CLIENT+query).text)
        self.assertNotIn(tag,self.client.get(CAL+'?date=2026-12-03&state=NSW').text)
        self.assertNotIn(tag,self.client.get(CAL+query+'&vehicle=RIGID').text)
        self.assertIn(tag,self.client.get(CAL+query+'&vehicle=unassigned').text)
        self.assertNotIn(tag,self.client.get('/sbtx/'+query).text)
        for user,path,count in ((self.client,CAL,1),(owner,CLIENT,1),(other,CLIENT,0)):
            book = load_workbook(BytesIO(user.get(path+query+'&export=month').data))
            rows = [r for r in book.active.values if r[0]==f'AC-{rid}']
            self.assertEqual(len(rows),count)
            if rows:
                self.assertEqual(rows[0][2].date().isoformat(),'2026-12-03')
                self.assertTrue(any('7 × bag\n3 ×' in v for v in rows[0] if isinstance(v,str)))
            book.close()

    def test_large_adhoc_quantity_is_stored_once_without_expanding_bins(self):
        self.account('blocktexx1')
        owner=self.visit('blocktexx1')
        path='/binflow/client/adhoc-collection'
        token=re.search(r'name="token" value="([^"]+)"',owner.get(path).text)[1]
        size=self.rows('SELECT id FROM bf_sizes LIMIT 1')[0]['id']
        values=dict(site_id='3',token=token,kind='Bin',size=str(size),quantity='1000000000')
        self.send(owner,path,values)
        self.send(owner,path,values)
        self.assertEqual(self.rows('SELECT quantity FROM bf_adhoc_items'),[dict(quantity=1000000000)])

    def test_previous_approvals_acquire_site_local_dates_once(self):
        self.account('blocktexx1')
        rid = self.submit(self.visit('blocktexx1'))
        with sqlite3.connect(self.path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""UPDATE bf_adhoc_requests SET status='Approved',state='NSW',
                            reviewed_at='2026-12-02T23:30:00+10:00' WHERE id=?""",(rid,))
            migrate(conn)
            self.assertEqual(conn.execute('SELECT collection_date FROM bf_adhoc_requests').fetchone()[0],'2026-12-03')
            conn.execute("UPDATE bf_adhoc_requests SET collection_date='2026-12-14' WHERE id=?",(rid,))
            migrate(conn)
            self.assertEqual(conn.execute('SELECT collection_date FROM bf_adhoc_requests').fetchone()[0],'2026-12-14')
