"""Driver-controlled rest breaks alongside the existing lunch record."""


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_rest_breaks (
            id INTEGER PRIMARY KEY,
            workday_id INTEGER NOT NULL REFERENCES bf_workdays(id) ON DELETE CASCADE,
            started_at TEXT NOT NULL, finished_at TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS bf_one_active_rest_break
            ON bf_rest_breaks(workday_id) WHERE finished_at IS NULL;
        CREATE INDEX IF NOT EXISTS bf_rest_break_history ON bf_rest_breaks(workday_id,id);
    """)


def latest(conn, day_id):
    return conn.execute('SELECT * FROM bf_rest_breaks WHERE workday_id=? ORDER BY id DESC LIMIT 1',
                        (day_id,)).fetchone()


def active(conn, day_id):
    return conn.execute('SELECT 1 FROM bf_rest_breaks WHERE workday_id=? AND finished_at IS NULL',
                        (day_id,)).fetchone() is not None


def record(conn, day, action, expected, stamp):
    # The form identifies the last interval it displayed. A retried tap cannot change a later break.
    last = latest(conn, day['id'])
    if expected != (last['id'] if last else 0):
        raise ValueError('Your break status changed. Check the current timer.')
    if action == 'rest-start':
        if day['break_started_at'] and not day['break_finished_at']:
            raise ValueError('Finish lunch before starting another break.')
        if last and not last['finished_at']:
            return
        conn.execute('INSERT INTO bf_rest_breaks(workday_id,started_at) VALUES(?,?)', (day['id'],stamp))
        event = 'Rest break started'
    else:
        if not last or last['finished_at']:
            return
        conn.execute('UPDATE bf_rest_breaks SET finished_at=? WHERE id=?', (stamp,last['id']))
        event = 'Rest break ended'
    from binflow_workday import workday_event
    workday_event(conn,day['id'],day['user_id'],event,stamp)
