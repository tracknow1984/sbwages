import fcntl
import gzip
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database_backups as backups
import test_binflow as fixture


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.db = self.base / 'production.db'
        self.root = backups.folder(self.db)
        self.now = datetime(2026, 12, 8, 17, 15, tzinfo=backups.ZONE)
        self.due = self.now.replace(hour=22, minute=0)
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA wal_autocheckpoint=0')
        for table in ('users', 'bf_jobs', 'bf_bins', 'sheets'):
            self.conn.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, photo BLOB)')
        self.conn.commit()

    def copies(self):
        return backups.archives(self.root)

    def test_archive_stamp_does_not_use_strptime(self):
        from datetime import datetime as real_datetime
        class NoStrptime(real_datetime):
            @classmethod
            def strptime(cls, *args, **kwargs):
                raise AttributeError('_strptime initialization failure')
        path = Path('20261208T171500-' + 'a' * 64 + '.sqlite3.gz')
        with patch.object(backups, 'datetime', NoStrptime):
            self.assertEqual(backups.stamp(path), self.now)
            with self.assertRaises(ValueError):
                backups.stamp(Path('invalid.sqlite3.gz'))

    def test_10pm_brisbane_bootstrap_dedup_restart_and_catchup(self):
        for month in (6, 12):
            at = self.due.replace(month=month).astimezone(timezone.utc)
            self.assertEqual(at.hour, 12)
            self.assertEqual(backups.latest_deadline(at), at)
            self.assertEqual(backups.latest_deadline(at - timedelta(seconds=1)), at - timedelta(days=1))
        backups.run_due(self.db, self.now)
        backups.run_due(self.db, self.due - timedelta(seconds=1))
        self.assertEqual(len(self.copies()), 1)
        backups.run_due(self.db, self.due)
        backups.run_due(self.db, self.due + timedelta(hours=4))
        self.assertEqual(len(self.copies()), 2)
        self.assertEqual(backups.stamp(self.copies()[-1]), self.due)
        late = self.due + timedelta(days=1, hours=6)
        self.assertTrue(backups.status(self.db, late)['alert'])
        backups.run_due(self.db, late)
        self.assertEqual(backups.stamp(self.copies()[-1]), late)
        self.assertFalse(backups.status(self.db, late)['alert'])

    def test_wal_uploads_and_safe_restore(self):
        photo = os.urandom(100000)
        self.conn.execute('INSERT INTO bf_jobs VALUES(1,?)', (photo,))
        self.conn.commit()
        self.conn.execute('INSERT INTO bf_jobs VALUES(2,NULL)')
        backups.run_due(self.db, self.now)
        self.conn.rollback()
        archive, = self.copies()
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        recovered = self.base / 'recovered.db'
        backups.restore(archive, recovered)
        with closing(sqlite3.connect(recovered)) as db:
            self.assertEqual(db.execute('SELECT * FROM bf_jobs').fetchall(), [(1, photo)])
        with self.assertRaises(FileExistsError):
            backups.restore(archive, self.db)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM bf_jobs').fetchone()[0], 1)
        self.assertFalse((self.root / '.incoming').exists())

    def test_retention_and_lock(self):
        self.root.mkdir()
        with (self.root / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            backups.run_due(self.db, self.now)
            self.assertEqual(self.copies(), [])
        unrelated = self.root / 'notes.txt'
        unrelated.touch()
        for n in range(9):
            backups.run_due(self.db, self.due + timedelta(days=n))
        self.assertTrue(unrelated.exists())
        self.assertEqual(len(self.copies()), 7)
        self.assertEqual(backups.stamp(self.copies()[0]), self.due + timedelta(days=2))
        last = self.copies()[-1]
        with patch.object(backups, 'free', return_value=10):
            backups.run_due(self.db, self.due + timedelta(days=8, minutes=10))
        self.assertEqual(self.copies(), [last])

    def test_failed_verification_and_disk_pressure_never_replace_last_backup(self):
        backups.run_due(self.db, self.now)
        old, = self.copies()
        with patch.object(backups, 'restore', side_effect=ValueError('integrity')):
            with self.assertRaises(ValueError):
                backups.run_due(self.db, self.due)
        self.assertEqual(self.copies(), [old])
        self.assertFalse((self.root / '.incoming').exists())
        with patch.object(backups, 'free', side_effect=lambda p: 10 if p == self.root else 2**30):
            with self.assertRaises(OSError):
                backups.run_due(self.db, self.due)
            self.assertTrue(backups.status(self.db, self.now)['alert'])
        self.assertEqual(self.copies(), [old])
        backups.run_due(self.db, self.due + timedelta(minutes=15))
        self.assertEqual(len(self.copies()), 2)

    def test_reject_corrupt_incomplete_and_missing_source(self):
        backups.run_due(self.db, self.now)
        archive, = self.copies()
        target = self.base / 'restored'
        archive.write_bytes(gzip.compress(b'bad data'))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            backups.restore(archive, target)
        self.assertFalse(target.exists())
        self.conn.execute('DROP TABLE bf_jobs')
        self.conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            backups.run_due(self.db, self.due)
        bad = self.base / 'unknown.db'
        with self.assertRaises(sqlite3.OperationalError):
            backups.run_due(bad, self.now)
        self.assertFalse(bad.exists())


class AdminBackupTests(unittest.TestCase):
    for method in ('setUp', 'tearDown', 'login', 'post', 'job', 'rows'):
        locals()[method] = getattr(fixture.BinFlowTests, method)

    def test_backup_status_exception_does_not_break_dashboard(self):
        with patch.object(backups, 'status', side_effect=AttributeError('_strptime initialization failure')):
            for url in ('/admin/dashboard', '/admin/bin-management'):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertIn('Backup status unavailable', page.text)

    def test_real_schema_dashboard_and_restore(self):
        now = datetime.now(backups.ZONE)
        path = Path(self.path)
        backups.run_due(path, now)
        for url in ('/admin/dashboard', '/admin/bin-management'):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertIn('Database backups · Verified', page.text)
            self.assertIn('10 pm Brisbane', page.text)
            self.assertNotIn('.sqlite3.gz', page.text)
        archive, = backups.archives(backups.folder(path))
        restored = path.with_name('restore.db')
        backups.restore(archive, restored)
        with closing(sqlite3.connect(restored)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'prestart_photos','bf_delivery_photos','company_documents','bf_jobs','entries'} <= tables)
            self.assertGreater(db.execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)
