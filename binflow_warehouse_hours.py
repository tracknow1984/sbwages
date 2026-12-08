"""Local opening hours, independent of job moves and calendar publication."""
import json
import re
from datetime import timedelta

from flask import abort, g, request


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bf_warehouse_hours(
            id INTEGER PRIMARY KEY,
            warehouse_id INTEGER NOT NULL REFERENCES bf_locations(id),
            monday TEXT NOT NULL,
            scope TEXT NOT NULL CHECK(scope IN ('repeat','week')),
            hours TEXT,
            updated_by INTEGER NOT NULL REFERENCES users(id),
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS bf_hours_lookup ON bf_warehouse_hours(warehouse_id,monday,scope,id);
    """)
    if 'inactive_from' not in {r[1] for r in conn.execute('PRAGMA table_info(bf_warehouse_hours)')}:
        conn.execute('ALTER TABLE bf_warehouse_hours ADD COLUMN inactive_from TEXT')


def reset_nsw_december_2026(conn, stamp):
    """End existing NSW schedules once, retaining the original revisions and prior weeks."""
    marker = conn.execute("""INSERT OR IGNORE INTO bf_portal_migrations(id,created_at)
        VALUES('nsw-warehouse-hours-fresh-start-20261207',?)""",(stamp,))
    if not marker.rowcount:
        return None
    first = '2026-12-07'
    changed = conn.execute("""UPDATE bf_warehouse_hours SET inactive_from=?
        WHERE warehouse_id IN (SELECT id FROM bf_locations WHERE kind='warehouse' AND state='NSW')
        AND (scope='repeat' OR monday>=?) AND inactive_from IS NULL""",(first,first)).rowcount
    depots = warehouses(conn,'NSW')
    remaining = 0
    for depot in depots:
        history = rules(conn,depot['id'])
        dates = {first} | {r['monday'] for r in history if r['monday']>=first}
        remaining += sum(effective(history,day) is not None for day in dates)
    return dict(warehouses=len(depots), revisions_ended=changed, remaining=remaining)


def warehouses(conn, state):
    return conn.execute("""SELECT id,name,state,address FROM bf_locations
        WHERE kind='warehouse' AND (?='' OR state=?) ORDER BY state,name,id""",(state,state)).fetchall()


def rules(conn, warehouse_id):
    # A null revision ends a repeat or removes a one-week override.
    return conn.execute("""SELECT * FROM bf_warehouse_hours WHERE id IN (
        SELECT MAX(id) FROM bf_warehouse_hours WHERE warehouse_id=? GROUP BY monday,scope
        ) ORDER BY monday,id""", (warehouse_id,)).fetchall()


def schedules(history, monday):
    repeat = override = None
    for row in history:
        if row['monday'] > monday:
            break
        if row['inactive_from'] and monday>=row['inactive_from']:
            continue
        if row['scope']=='repeat':
            repeat = row if row['hours'] is not None else None
        elif row['monday']==monday and row['hours'] is not None:
            override = row
    return repeat, override


def effective(history, monday):
    repeat, override = schedules(history, monday)
    return override or repeat


def calendar_hours(conn, start, end, state):
    days = {}
    for depot in warehouses(conn,state):
        history = rules(conn,depot['id'])
        if not history:
            continue
        monday = start - timedelta(days=start.weekday())
        while monday <= end:
            rule = effective(history,monday.isoformat())
            if rule:
                for index, interval in enumerate(json.loads(rule['hours'])):
                    # A blank day has no calendar entry. Explicitly closed days use null.
                    if interval == []:
                        continue
                    key = (monday + timedelta(days=index)).isoformat()
                    days.setdefault(key,[]).append(dict(warehouse=depot['id'],name=depot['name'],
                        heading=f"WAREHOUSE OPEN {depot['state']}" if interval else None,
                        state=depot['state'],label=' – '.join(interval) if interval else 'Closed',
                        override=rule['scope']=='week'))
            monday += timedelta(days=7)
    return days


def parse_week(form, names):
    hours = []
    for i, name in enumerate(names):
        if form.get(f'closed_{i}')=='yes':
            hours.append(None)
            continue
        pair = [form.get(f'{key}_{i}','') for key in ('open','close')]
        if pair==['','']:
            hours.append([])
            continue
        if not all(re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', v) for v in pair):
            raise ValueError(f'{name} needs both times or a tick in Closed.')
        if pair[0] >= pair[1]:
            raise ValueError(f'{name} closing time must be after opening time.')
        hours.append(pair)
    if all(day==[] for day in hours):
        raise ValueError('Set at least one day or use Cancel hours to remove the schedule.')
    return hours


def register(app,db,require,render,success,now):
    from binflow_collections import DAYS, STATES, dated

    @app.route('/binflow/collection-calendar/warehouse-hours', methods=['GET','POST'])
    @require('binflow_office')
    def bf_warehouse_hours():
        if g.user['role']!='admin' or g.get('bf_demo_token') or g.get('live_cycle'):
            abort(403)
        state = request.args.get('state','')
        view = request.args.get('view','week')
        if state not in ('',)+STATES or view not in ('week','month'):
            abort(400)
        try:
            chosen = dated(request.args.get('date') or now()[:10])
        except ValueError:
            abort(400)
        monday = chosen - timedelta(days=chosen.weekday())
        week = monday.isoformat()
        conn = db()
        saving = request.method=='POST'
        if saving:
            conn.execute('BEGIN IMMEDIATE')
        all_depots = warehouses(conn,'')
        available_states = sorted({w['state'] for w in all_depots})
        depots = [w for w in all_depots if not state or w['state']==state]
        wid = request.args.get('warehouse',type=int)
        if 'warehouse' in request.args or saving:
            depot = next((w for w in depots if w['id']==wid),None)
            if not depot:
                abort(404)
            state=depot['state']
            depots=[w for w in depots if w['state']==state]
        else:
            depot = depots[0] if state and depots else None
        history = rules(conn,depot['id']) if depot else []
        version = str(max((r['id'] for r in history), default=0))
        if any(r['inactive_from'] for r in history):
            version += '-reset'
        repeat, exception = schedules(history, week)
        current = exception or repeat
        values = json.loads(current['hours']) if current else [[] for _ in DAYS]
        has_hours = any(day!=[] for day in values)
        error = None
        if saving:
            scope = 'restore' if request.form.get('restore')=='yes' else request.form.get('scope')
            def record(mode, intervals):
                conn.execute("""INSERT INTO bf_warehouse_hours(warehouse_id,monday,scope,hours,updated_by,updated_at)
                    VALUES(?,?,?,?,?,?)""", (wid,week,mode,json.dumps(intervals) if intervals is not None else None,
                                              g.user['id'],now()))
            if (request.form.get('version')!=version or request.form.get('monday')!=week
                    or request.form.get('warehouse')!=str(wid)):
                conn.rollback()
                abort(409,'Warehouse hours changed. Reload the week and review the current hours before saving.')
            try:
                cancel=request.form.get('cancel')
                if cancel=='week' and has_hours:
                    # Mask a repeat for this Monday only. Do not mark any day as Closed.
                    record('week',[[] for _ in DAYS] if repeat else None)
                    message='Hours cleared for this week only.'
                elif cancel=='repeat' and repeat:
                    if exception and not has_hours:
                        record('week',None)
                    record('repeat',None)
                    message='Repeating hours stopped from this week. Separate one-off weeks remain unchanged.'
                elif cancel is not None:
                    abort(409,'There are no matching hours to cancel. Refresh the week.')
                elif scope=='restore' and exception:
                    record('week',None)
                    message = 'Week override removed. The normal schedule applies again.'
                elif scope in ('week','repeat'):
                    hours = parse_week(request.form,DAYS)
                    if scope=='repeat' and exception:
                        record('week',None)
                    record(scope,hours)
                    message = 'Repeating hours saved.' if scope=='repeat' else 'Hours saved for this week only.'
                else:
                    raise ValueError('Choose this week only or repeat weekly.')
                return success(depot['name']+' · '+message,'bf_collection_calendar',
                               state=state,view=view,date=chosen.isoformat())
            except ValueError as exc:
                conn.rollback()
                error = str(exc)
                values = [None if request.form.get(f'closed_{i}')=='yes' else
                          [request.form.get(f'open_{i}',''),request.form.get(f'close_{i}','')] for i in range(7)]
        return render('warehouse_hours',section='collection_calendar',depots=depots,depot=depot,
            available_states=available_states,repeat=repeat,has_hours=has_hours,
            selected=state,view=view,chosen=chosen.isoformat(),week=week,version=version,current=current,
            exception=exception,error=error,values=values,dates=[monday+timedelta(days=i) for i in range(7)],
            previous=(monday-timedelta(days=7)).isoformat(),following=(monday+timedelta(days=7)).isoformat())
