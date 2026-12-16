"""Quantity planning uses a shared warehouse pool, not preselected BF IDs."""
import sqlite3
import unittest
from unittest.mock import patch
from binflow_rollout_stock import warehouse_empty_counts, parse_delivery_quantities, schedule_slots, scan, pending_rows, pool

class Form(dict):
    def getlist(self,key):
        return self[key] if isinstance(self[key],list) else [self[key]]

class QuantityDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE bf_sizes (id INTEGER PRIMARY KEY,name TEXT,litres INTEGER);
            INSERT INTO bf_sizes VALUES (1,'240 L',240),(2,'1100 L',1100);
            CREATE TABLE bf_locations (id INTEGER PRIMARY KEY,name TEXT);
            INSERT INTO bf_locations VALUES (1,'QLD warehouse'),(2,'Client A'),(3,'Client B');
            CREATE TABLE bf_bins (id INTEGER PRIMARY KEY,code TEXT,size_id INTEGER,tare_g INTEGER,
                location_id INTEGER,state TEXT,status TEXT,truck_id INTEGER,truck_load TEXT,archived INTEGER,service_status TEXT);
            INSERT INTO bf_bins VALUES
              (489,'BF000489',1,13000,1,'QLD','empty',NULL,NULL,0,'in_service'),
              (518,'BF000518',1,13000,1,'QLD','empty',NULL,NULL,0,'in_service'),
              (777,'BF000777',2,50000,1,'QLD','empty',NULL,NULL,0,'in_service'),
              (801,'BF000801',1,13000,2,'QLD','full',NULL,NULL,0,'in_service'),
              (802,'BF000802',1,13000,3,'QLD','full',NULL,NULL,0,'in_service'),
              (999,'BF000999',1,13000,1,'VIC','empty',NULL,NULL,0,'in_service');
            CREATE TABLE bf_jobs (id INTEGER PRIMARY KEY,truck_id INTEGER,scheduled_date TEXT,warehouse_id INTEGER,
                warehouse_name TEXT,site_id INTEGER,site_name TEXT,client_name TEXT,state TEXT,status TEXT,
                approval_status TEXT,schedule_live INTEGER,run_order INTEGER);
            INSERT INTO bf_jobs VALUES
              (10,1,'2026-12-17',1,'QLD warehouse',2,'Client A','Client A','QLD','scheduled','approved',1,1),
              (11,1,'2026-12-17',1,'QLD warehouse',3,'Client B','Client B','QLD','scheduled','approved',1,2);
            CREATE TABLE bf_job_bins (id INTEGER PRIMARY KEY,job_id INTEGER,bin_id INTEGER,direction TEXT,
                bin_code TEXT,size_name TEXT,tare_g INTEGER,loaded_at TEXT,delivered_at TEXT);
            INSERT INTO bf_job_bins(job_id,bin_id,direction,bin_code,size_name,tare_g) VALUES
                (10,801,'collect','BF000801','240 L',13000),(11,802,'collect','BF000802','240 L',13000);
            CREATE TABLE bf_rollout_slots (id INTEGER PRIMARY KEY,job_id INTEGER,size_id INTEGER,item_id INTEGER UNIQUE);
            CREATE TABLE bf_rollout_loads (id INTEGER PRIMARY KEY,bin_id INTEGER,truck_id INTEGER,run_date TEXT,
                warehouse_id INTEGER,loaded_at TEXT,delivered_at TEXT,returned_at TEXT,retained_on TEXT);
        """)
    def test_booking_two_swaps_reserves_quantities_not_serials(self):
        available=warehouse_empty_counts(self.conn,1,'QLD')
        self.assertEqual(available,{1:2,2:1})
        for jid in (10,11):
            schedule_slots(self.conn,jid,parse_delivery_quantities(Form(delivery_qty_1='1'),{}))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM bf_job_bins WHERE direction='deliver'").fetchone()[0],0)
        self.assertEqual(warehouse_empty_counts(self.conn,1,'QLD'),available)
        self.assertEqual(len(pending_rows(self.conn,1,'2026-12-17',[])),2)
    def test_old_form_is_quantity_only_and_invalid_input_rejected(self):
        self.assertEqual(parse_delivery_quantities(Form(),{1:2}),{1:2})
        for invalid in (Form(delivery_qty_1='-1'),Form(delivery_qty_1='1.5'),Form(delivery_qty_1=['1','2']),Form(delivery_qty_1='10001')):
            with self.assertRaises(ValueError): parse_delivery_quantities(invalid,{})
        with self.assertRaises(ValueError): parse_delivery_quantities(Form(delivery_qty_1='1'),{1:1})
    def test_arbitrary_serials_loaded_then_assigned_at_delivery(self):
        for jid in (10,11): schedule_slots(self.conn,jid,{1:1})
        day='2026-12-17'; stamp=day+'T08:00'; user={'id':7}
        events=[]
        job=lambda jid: self.conn.execute('SELECT * FROM bf_jobs WHERE id=?',(jid,)).fetchone()
        stock=lambda bid: dict(self.conn.execute("""SELECT b.*,s.name AS size_name,NULL AS reserved_job
              FROM bf_bins b JOIN bf_sizes s ON s.id=b.size_id WHERE b.id=?""",(bid,)).fetchone())
        event=lambda *a,**k:events.append(a)
        with patch('binflow_runs.guard_movement'),patch('binflow_journey.complete_scanned_client'),patch('binflow_reports.begin_current'),patch('binflow_reports.finish_scan'),patch('binflow_empty_stock.substitute'):
            scan(self.conn,job(10),stock(518),'load',user,day,stamp,event)
            scan(self.conn,job(11),stock(489),'load',user,day,stamp,event)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM bf_job_bins WHERE direction='deliver'").fetchone()[0],0)
            self.assertEqual(len(pool(self.conn,1,day)),2)
            scan(self.conn,job(10),stock(489),'deliver',user,day,stamp,event)
            scan(self.conn,job(11),stock(518),'deliver',user,day,stamp,event)
        self.assertEqual([(r['job_id'],r['bin_id']) for r in self.conn.execute("SELECT * FROM bf_job_bins WHERE direction='deliver' ORDER BY job_id")],[(10,489),(11,518)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM bf_job_bins WHERE direction='collect'").fetchone()[0],2)
        self.assertEqual(len(pool(self.conn,1,day)),0)

if __name__=='__main__': unittest.main()
