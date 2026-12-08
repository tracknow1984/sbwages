"""Nightly SQLite backups and non-destructive recovery for SB Empire / BinFlow."""
import gzip
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Australia/Brisbane')
KEEP = 7
MIB = 1024 ** 2
RESERVE = 160 * MIB
RETRY = 15 * 60
ARCHIVE = re.compile(r'(\d{8}T\d{6})-([a-f0-9]{64})\.sqlite3\.gz')
LOG = logging.getLogger('sbwages.backup')


def latest_deadline(now):
    local = now.astimezone(ZONE)
    tonight = local.replace(hour=22, minute=0, second=0, microsecond=0)
    return tonight if local >= tonight else tonight - timedelta(days=1)


def folder(database):
    return database.with_name(database.name + '.backups')


def archives(root):
    return sorted(path for path in root.glob('*.sqlite3.gz')
                  if ARCHIVE.fullmatch(path.name) and not path.is_symlink() and path.is_file())


def stamp(path):
    # Avoid lazy _strptime imports in concurrent web and backup threads.
    match = ARCHIVE.fullmatch(path.name)
    if not match:
        raise ValueError('Invalid backup archive name')
    value = match[1]
    return datetime(int(value[:4]), int(value[4:6]), int(value[6:8]),
                    int(value[9:11]), int(value[11:13]), int(value[13:15]), tzinfo=ZONE)


def free(path):
    return shutil.disk_usage(path).free


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot(database, target):
    # SQLite includes committed WAL pages. Opening with mode=ro prevents creating
    # an empty database if the configured source goes missing.
    cutoff = time.monotonic() + 600

    def progress(status, remaining, total):
        if time.monotonic() > cutoff:
            raise TimeoutError('Online snapshot timed out')

    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
        size = source.execute('PRAGMA page_count').fetchone()[0] * source.execute('PRAGMA page_size').fetchone()[0]
        if free(target.parent) < size + RESERVE:
            raise OSError('Insufficient temporary space for snapshot')
        with closing(sqlite3.connect(target)) as dest:
            source.backup(dest, pages=256, progress=progress, sleep=0.1)
            dest.execute('PRAGMA journal_mode=DELETE')


def restore(archive, destination, expected=None):
    """Recover only into a new file. Never replace a running database."""
    if any(os.path.lexists(str(destination) + suffix) for suffix in ('', '-wal', '-shm', '-journal')):
        raise FileExistsError('Choose an unused recovery path without SQLite sidecars')
    if expected is None:
        match = ARCHIVE.fullmatch(archive.name)
        if not match:
            raise ValueError('Use the original archive filename including the SHA-256 digest')
        expected = match[2]
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        check = Path(tmp) / 'restore.db'
        with gzip.open(archive, 'rb') as src, check.open('xb') as out:
            os.fchmod(out.fileno(), 0o600)
            while block := src.read(MIB):
                digest.update(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != expected:
            raise ValueError('Backup checksum mismatch')
        with closing(sqlite3.connect(check.as_uri() + '?immutable=1', uri=True)) as db:
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('SQLite integrity check failed')
            for table in ('users', 'bf_jobs', 'bf_bins', 'sheets'):
                db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
        os.link(check, destination)
        sync_dir(destination.parent)


def publish(database, root, now):
    # Compress away from the production disk. Check the exact space needed
    # before writing anything large next to the live database.
    partial = root / '.incoming'
    partial.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='sb-backup-') as tmp:
        copy = Path(tmp) / 'snapshot.db'
        packed = Path(tmp) / 'snapshot.gz'
        snapshot(database, copy)
        size = copy.stat().st_size
        digest = hashlib.sha256()
        with copy.open('rb') as src, gzip.open(packed, 'wb', compresslevel=3) as dst:
            while block := src.read(MIB):
                digest.update(block)
                dst.write(block)
        copy.unlink()
        needed = packed.stat().st_size
        name = now.strftime('%Y%m%dT%H%M%S') + '-' + digest.hexdigest() + '.sqlite3.gz'
        older = archives(root)
        # Keep the most recent verified backup even if this attempt fails.
        while len(older) > 1 and free(root) < needed + RESERVE:
            older.pop(0).unlink()
        if free(root) < needed + RESERVE:
            raise OSError('Backup would consume reserved production space')
        try:
            with packed.open('rb') as src, partial.open('xb') as dst:
                os.fchmod(dst.fileno(), 0o600)
                while block := src.read(MIB):
                    if free(root) < RESERVE + len(block):
                        raise OSError('Disk reserve reached while writing backup')
                    dst.write(block)
                dst.flush()
                os.fsync(dst.fileno())
            # Read the persisted archive itself, not just the temporary snapshot.
            restore(partial, copy, digest.hexdigest())
            os.replace(partial, root / name)
            sync_dir(root)
        finally:
            partial.unlink(missing_ok=True)
    for old in older[:-(KEEP-1)]:
        old.unlink()
    LOG.warning('SBBackup verified at %s database_bytes=%d archive_bytes=%d free_bytes=%d copies=%d var_data=%s next=%s',
                now.isoformat(), size, needed, free(root), len(archives(root)), root.is_relative_to('/var/data'),
                (latest_deadline(now) + timedelta(days=1)).isoformat())


def run_due(database, now):
    import fcntl
    root = folder(database)
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        saved = archives(root)
        if saved and stamp(saved[-1]) >= latest_deadline(now):
            # The live database can grow between nights as photos are uploaded.
            while len(saved) > 1 and free(root) < RESERVE:
                saved.pop(0).unlink()
            return
        # First deployment and missed nights get an immediate, honestly dated copy.
        publish(database, root, now.astimezone(ZONE))


def status(database, now, error=False):
    root = folder(database)
    try:
        saved = archives(root)
        last = stamp(saved[-1]) if saved else None
        low = bool(saved and free(root) + sum(p.stat().st_size for p in saved[:-1])
                   < RESERVE + saved[-1].stat().st_size)
    except (OSError, ValueError):
        saved, last, low, error = [], None, False, True
    due = latest_deadline(now)
    overdue = (not last or last < due) and now >= due + timedelta(minutes=15)
    label = ('Backup failed · retrying' if error else 'Backup overdue' if overdue else
             'Backup in progress' if not last or last < due else
             'Low backup space' if low else 'Verified')
    return dict(label=label, alert=error or overdue or low, count=len(saved),
                last=last.strftime('%d %b %Y, %I:%M %p') if last else None)


def register(app):
    database = Path(app.config['DATABASE']).resolve()
    failed = threading.Event()
    def dashboard_status():
        try:
            return status(database, datetime.now(ZONE), failed.is_set())
        except Exception:
            # A monitoring widget must never prevent access to operations.
            LOG.exception('SBBackup dashboard status unavailable')
            return dict(label='Backup status unavailable', alert=True, count=0, last=None)

    app.jinja_env.globals['backup_status'] = dashboard_status
    if app.testing:
        return

    def worker():
        while True:
            try:
                run_due(database, datetime.now(ZONE))
                failed.clear()
                now = datetime.now(ZONE)
                delay = (latest_deadline(now) + timedelta(days=1) - now).total_seconds()
                time.sleep(min(60, max(0.1, delay)))
            except Exception:
                failed.set()
                LOG.exception('SBBackup failed. Retrying in 15 minutes.')
                time.sleep(RETRY)

    threading.Thread(target=worker, name='database-backup', daemon=True).start()


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Verify and restore a backup to a NEW database file')
    parser.add_argument('archive', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    restore(args.archive, args.destination.absolute())
    print('Verified and restored to', args.destination)
