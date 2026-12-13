import unittest
from binflow_calendar_limits import baling_day, ensure_collection_day, protect_baling


class ManualBalingPolicyTests(unittest.TestCase):
    def test_future_wednesdays_are_bookable(self):
        for day in ('2026-12-16', '2026-12-23', '2027-01-06'):
            self.assertFalse(baling_day(day))
            ensure_collection_day(day)

    def test_existing_jobs_and_manual_blocks_survive(self):
        day = '2026-12-16'
        job = dict(id='job-1', kind='job', job_id=1)
        manual = dict(id='custom-1', kind='baling', notes='manual booking')
        generated = dict(id='mandatory-baling-'+day, kind='baling', notes='')
        plan = dict(days=[dict(date=day, items=[generated, job, manual],
                               baling_reserved=True, booking_conflict=True)])
        result = protect_baling(plan)['days'][0]
        self.assertEqual(result['items'], [job, manual])
        self.assertFalse(result['baling_reserved'])
        self.assertFalse(result['booking_conflict'])
        self.assertFalse(result['estimate_valid'])

    def test_previous_rollout_exceptions_remain(self):
        self.assertFalse(baling_day('2026-12-02'))
        self.assertFalse(baling_day('2026-12-09'))


if __name__ == '__main__':
    unittest.main()
