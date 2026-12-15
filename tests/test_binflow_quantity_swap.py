"""Regression checks for releasing only unstarted empty reservations on swap jobs."""
import sqlite3
import unittest
from unittest.mock import patch
from binflow_rollout_stock import convertible, schedule_slots


class QuantitySwapEligibility(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE bf_job_bins (
                id INTEGER PRIMARY KEY, job_id INTEGER, direction TEXT, active INTEGER,
                loaded_at TEXT, delivered_at TEXT, picked_up_at TEXT, returned_at TEXT, weighed_at TEXT);
            CREATE TABLE bf_rollout_slots (id INTEGER PRIMARY KEY, job_id INTEGER, size_id INTEGER, item_id INTEGER);
            CREATE TABLE bf_live_cycle (client_id INTEGER);
            CREATE TABLE bf_runs (truck_id INTEGER, run_date TEXT, departed_at TEXT);
            CREATE TABLE bf_manual_day_closures (state TEXT, work_date TEXT);
            INSERT INTO bf_job_bins (job_id,direction,active) VALUES (148,'deliver',1),(148,'deliver',1),(148,'collect',1);
        """)
        self.job = dict(id=148, scan_mode=1, status='scheduled', approval_status='approved',
                        pod_client_id=7, truck_id=1, scheduled_date='2026-12-18',
                        state='QLD', pod_signed_at=None, pod_deleted_at=None)

    def test_unstarted_swap_is_eligible_for_quantity_conversion(self):
        self.assertTrue(convertible(self.conn,self.job))
        schedule_slots(self.conn,148,{1:2})
        self.assertFalse(convertible(self.conn,self.job))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM bf_rollout_slots').fetchone()[0],2)

    def test_started_collection_prevents_conversion(self):
        self.conn.execute("UPDATE bf_job_bins SET picked_up_at='now' WHERE direction='collect'")
        self.assertFalse(convertible(self.conn,self.job))

    def test_started_delivery_prevents_conversion(self):
        self.conn.execute("UPDATE bf_job_bins SET loaded_at='now' WHERE direction='deliver'")
        self.assertFalse(convertible(self.conn,self.job))

    def test_closed_day_prevents_conversion(self):
        self.conn.execute("INSERT INTO bf_manual_day_closures VALUES ('QLD','2026-12-18')")
        self.assertFalse(convertible(self.conn,self.job))

    def test_collection_only_cannot_convert(self):
        self.conn.execute("DELETE FROM bf_job_bins WHERE direction='deliver'")
        self.assertFalse(convertible(self.conn,self.job))
