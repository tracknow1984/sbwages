import sqlite3
import unittest
from binflow_manual_collections import migrate,save,rows,summary,weights,classify_and_sign

class ManualCollectionTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
        CREATE TABLE users(id INTEGER PRIMARY KEY);
        INSERT INTO users VALUES(1);
        CREATE TABLE bf_clients(id INTEGER PRIMARY KEY,name TEXT);
        INSERT INTO bf_clients VALUES(1,'ALSCO'),(2,'Sample');
        CREATE TABLE bf_locations(id INTEGER PRIMARY KEY,kind TEXT,client_id INTEGER,name TEXT,state TEXT);
        INSERT INTO bf_locations VALUES(8,'client',1,'Adelaide','SA'),(9,'client',2,'Test','QLD');
        CREATE TABLE bf_live_cycle(client_id INTEGER);
        INSERT INTO bf_live_cycle VALUES(2);
        CREATE TABLE bf_pickup_rates(id INTEGER PRIMARY KEY,units INTEGER);
        INSERT INTO bf_pickup_rates VALUES(1,16100);
        CREATE TABLE bf_bins(id INTEGER);
        INSERT INTO bf_bins VALUES(1);
        """)
        self.conn.execute('PRAGMA foreign_keys=ON')
        migrate(self.conn)
        self.form=dict(request_key='unique_request_key_012345',site_id='8',collection_date='2026-12-19',
            reference='Historical collection',material='Textiles',packaging='1100 L',weight_basis='estimated',
            source_note='Reported total, estimated per container.',weights='618,714,662,723,645,692,607,753,681,638,705,670,731,624,695,642\n699,641,728,608,677,715,652,744,625,683,706,619,734,661,687,621')
    def test_loads_totals_and_filters(self):
        with self.conn:
            ids=save(self.conn,self.form,1,'Admin','2026-12-22T18:00:00+10:00')
        self.assertEqual(len(ids),2)
        result=rows(self.conn,'2026-12-01','2026-12-31','SA','alsco')
        self.assertEqual([r['item_count'] for r in result],[16,16])
        self.assertEqual(summary(result),dict(count=2,signed_count=0,estimated=21600000,documented=0,value=3477600))
        self.assertEqual(rows(self.conn,'2026-12-01','2026-12-31','NSW'),[])
        self.assertEqual(rows(self.conn,'2026-12-20','2026-12-31'),[])
        self.assertEqual(len(rows(self.conn,'2026-12-01','2026-12-31',query='MC-000001')),1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM bf_bins').fetchone()[0],1)
        self.conn.execute("UPDATE bf_manual_collections SET void_at='now' WHERE id=?",(ids[0],))
        self.assertEqual(len(rows(self.conn,'2026-12-01','2026-12-31')),1)
        self.assertEqual(len(rows(self.conn,'2026-12-01','2026-12-31',void=True)),1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM bf_manual_collection_weights').fetchone()[0],32)
    def test_reject_duplicate_and_future_and_live_test(self):
        with self.conn: save(self.conn,self.form,1,'Admin','2026-12-22')
        for update in ({},{'request_key':'different_request_key_0123'},{'collection_date':'2026-12-23'},
                       {'site_id':'9'},{'weights':'1,-2'},{'weights':'NaN'},{'packaging':'Loose / bulk'}):
            with self.assertRaises(ValueError), self.conn:
                save(self.conn,dict(self.form,**update),1,'Admin','2026-12-22')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM bf_manual_collections').fetchone()[0],2)
    def test_decimal_and_bulk(self):
        self.assertEqual(weights('1.23, 0.001\n500'),[[1230,1],[500000]])
        for invalid in ('','1,','0','-1','1.0001','100001','Infinity'):
            with self.assertRaises(ValueError): weights(invalid)

    def test_classify_and_sign_locks_and_preserves_weight_basis(self):
        with self.conn: ids=save(self.conn,self.form,1,'Admin','2026-12-22')
        first=ids[0]
        signed_form=dict(version='0',action='sign',attest='yes',**{f'material_{i}':'Linen' for i in range(1,17)})
        with self.assertRaises(ValueError), self.conn:
            classify_and_sign(self.conn,first,dict(signed_form,material_1=''),1,'Admin','2026-12-22')
        with self.assertRaises(ValueError), self.conn:
            classify_and_sign(self.conn,first,dict(signed_form,attest=''),1,'Admin','2026-12-22')
        with self.conn: classify_and_sign(self.conn,first,dict(signed_form,action='classify',attest='',material_16='PC MIX'),1,'Admin','2026-12-22')
        with self.assertRaises(ValueError), self.conn:
            classify_and_sign(self.conn,first,signed_form,1,'Admin','2026-12-22')
        with self.conn: classify_and_sign(self.conn,first,dict(signed_form,version='1',material_16='PC MIX'),1,'Admin','2026-12-22')
        result=rows(self.conn,'2026-12-01','2026-12-31','SA',sign_status='signed')
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]['net_g'],10800000)
        self.assertEqual(result[0]['weight_basis'],'estimated')
        self.assertEqual(result[0]['classified_count'],16)
        self.assertIn('Linen',result[0]['classifications'])
        self.assertIn('PC MIX',result[0]['classifications'])
        self.assertEqual(result[0]['signed_name'],'Admin')
        self.assertEqual(len(rows(self.conn,'2026-12-01','2026-12-31','SA',sign_status='unfinished')),1)
        self.assertEqual(len(rows(self.conn,'2026-12-01','2026-12-31','SA','linen')),1)
        with self.assertRaises(ValueError), self.conn:
            classify_and_sign(self.conn,first,dict(signed_form,version='2'),1,'Admin','2026-12-22')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM bf_manual_collection_audit').fetchone()[0],2)
        migrate(self.conn)
        self.assertEqual(rows(self.conn,'2026-12-01','2026-12-31','SA',sign_status='signed')[0]['net_g'],10800000)
