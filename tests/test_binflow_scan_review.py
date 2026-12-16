"""A review reconciles rejected labels, never resubmits a movement."""
import json
import unittest

import test_binflow_rollout_scans as rollout
import test_binflow_staff_loading as staff
from binflow_helpers import RUN_DATE


def review(case, entries, **override):
    session = case.client.get('/binflow/driver/scan-session').get_json()
    data = dict(device_owner=session['owner'], csrf=session['csrf'], rows=json.dumps(entries))
    return case.client.post('/binflow/driver/scan-review', data={**data, **override},
                            headers={'Accept': 'application/json'})


class ScanReviewTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','action','scan','book','prepare_run'):
        locals()[method] = getattr(rollout.RolloutScanTests, method)

    def test_review_matches_labels_across_devices_and_preserves_other_work(self):
        self.prepare_run()
        token = self.rows('SELECT token FROM bf_bins WHERE id=5')[0]['token']
        row = dict(seq=1, path='/binflow/driver/1/day/scan-bin', code=token, action='load',
                   date=RUN_DATE, truck_id='1')
        items = [row, dict(row, seq=2, code='bf000005'), dict(row, seq=3, code='BF000006'),
                 dict(row, seq=4, action='deliver', stop_id='3'), dict(row, seq=5, truck_id='2'),
                 dict(row, seq=6, code='BF000009'), dict(row, seq=7, date='2026-10-18'),
                 dict(row, seq=8, action='deliver', stop_id='4')]
        self.assertFalse(any(r['confirmed'] for r in review(self, items).json['results']))
        self.assertTrue(self.scan('load', 'BF000005').json['ok'])
        before = self.rows('SELECT * FROM bf_events')
        result = review(self, items)
        self.assertEqual(result.json['today'], RUN_DATE)
        self.assertNotIn(token, result.text)
        self.assertIn('no-store', result.headers['Cache-Control'])
        saved = result.json['results']
        self.assertEqual([r['seq'] for r in saved if r['confirmed']], [1, 2])
        self.assertEqual([r['code'] for r in saved[:2]], ['BF000005'] * 2)
        self.assertIsNone(saved[5]['code'])  # NSW stock from a QLD account
        self.assertEqual(self.rows('SELECT * FROM bf_events'), before)
        self.assertEqual(len(self.rows('SELECT * FROM bf_rollout_loads')), 1)
        self.assertFalse(self.rows('SELECT * FROM bf_device_scans'))
        for code in ('BF000006', 'BF000007'):
            self.assertTrue(self.scan('load', code).json['ok'])
        self.action('depart')
        self.action('client-arrival', job_id=3)
        self.assertTrue(self.scan('deliver', 'BF000005').json['ok'])
        self.assertEqual([r['seq'] for r in review(self, items).json['results'] if r['confirmed']], [1,2,3,4])

    def test_owner_and_request_limits(self):
        self.prepare_run()
        self.assertEqual(review(self, [], device_owner='different').status_code, 403)
        self.assertEqual(review(self, [], csrf='expired').status_code, 400)
        self.assertEqual(review(self, [], rows='invalid').status_code, 400)
        self.assertEqual(review(self, [dict(seq=i) for i in range(41)]).status_code, 400)
        self.assertEqual(self.app.test_client().post('/binflow/driver/scan-review',
                         headers={'Accept':'application/json'}).status_code, 401)


class HelperReviewTests(unittest.TestCase):
    for method in ('setUp','tearDown','post','rows','login','job','initial_delivery','exchange','stamp',
                   'choose','stage','start','accept_overview','simple_prestart','helper','save','url'):
        locals()[method] = getattr(staff.StaffTests, method)

    def test_helper_can_match_own_receipt_but_cannot_review_another_run(self):
        from uuid import uuid4
        self.start()
        self.accept_overview()
        self.choose()
        self.simple_prestart()
        self.helper()
        token = self.rows('SELECT token FROM bf_bins WHERE id=5')[0]['token']
        record = dict(seq=1, path=self.target, code=token, date=RUN_DATE, truck_id='1', action='load')
        self.assertFalse(review(self, [record]).json['results'][0]['confirmed'])
        saved = self.save('BF000005', device_owner=self.loader, device_scan_id=str(uuid4()),
                          device_captured_at=RUN_DATE+'T00:30:00Z')
        self.assertTrue(saved.json['ok'])
        result = review(self, [record, dict(record, seq=2, path=self.url+'/999')])
        self.assertEqual([r['confirmed'] for r in result.json['results']], [True, False])
