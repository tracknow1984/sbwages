"""Atomic calendar moves using the existing weekly approval and custody rules."""
import copy
import hashlib
import json
import re
import sqlite3
from itertools import groupby
from datetime import date, timedelta

from flask import g, jsonify, request


def fingerprint(row, plan):
    value = dict(revision=row['revision'] if row else 0, plan=plan,
                 driver=row['driver_id'] if row else None, status=row['status'] if row else 'draft')
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def key(state, day):
    from binflow_schedule import monday
    return state + ':' + monday(day)


def checked_day(value):
    from binflow_route_calendar import START
    try:
        day = date.fromisoformat(value)
        if day < START or day.year > 2100:
            raise ValueError()
        return day
    except (ValueError, TypeError):
        raise ValueError('Choose a calendar date from 26 October 2026 to 31 December 2100.') from None


def apply_move(plans, operation):
    """Only move existing work; never accept replacement plans from the browser."""
    from binflow_schedule import STATES
    if not isinstance(operation, dict):
        raise ValueError('Invalid calendar move.')
    state = operation.get('state')
    if state not in STATES or operation.get('kind') not in ('day', 'move_day', 'item', 'cancel'):
        raise ValueError('Choose a state and a day or stop to move.')
    uid = operation.get('uid', '')
    if not isinstance(uid, str) or not re.fullmatch(r'[a-f0-9]{32}', uid):
        raise ValueError('Invalid move reference. Reload the calendar.')
    source_date = checked_day(operation.get('source')).isoformat()
    target_date = checked_day(operation.get('target')).isoformat()
    source_key, target_key = key(state, source_date), key(state, target_date)
    source = next(d for d in plans[source_key]['days'] if d['date'] == source_date)
    target = next(d for d in plans[target_key]['days'] if d['date'] == target_date)
    cross_week = source_key != target_key
    from binflow_calendar_limits import baling_day
    if operation['kind'] in ('day', 'move_day') and source_date != target_date and (baling_day(source_date) or baling_day(target_date)):
        raise ValueError('Wednesday Warehouse baling day cannot be moved or replaced. Move individual existing bookings to another day.')
    if operation['kind'] in ('day', 'move_day'):
        if source_date == target_date:
            raise ValueError('Choose a different destination date.')
        if not source['items'] and not source['notes'].strip():
            raise ValueError('This day has no scheduled work or notes to move.')
    if operation['kind'] == 'move_day':
        if cross_week:
            for n, item in enumerate(source['items']):
                item['id'] = f'cal-{uid}-b{n}'
        target['items'].extend(source['items'])
        target['notes'] = '\n'.join(filter(None, (target['notes'], source['notes'])))
        source['items'], source['notes'] = [], ''
    elif operation['kind'] == 'day':
        source['items'], target['items'] = target['items'], source['items']
        source['notes'], target['notes'] = target['notes'], source['notes']
        if cross_week:
            for label, day in (('a', source), ('b', target)):
                for n, item in enumerate(day['items']):
                    item['id'] = f'cal-{uid}-{label}{n}'
    else:
        item_id = operation.get('item_id')
        item = next((i for i in source['items'] if i['id'] == item_id), None)
        if item and item['kind']=='baling' and baling_day(source_date):
            raise ValueError('Mandatory Wednesday Warehouse baling day cannot be moved.')
        if item is None:
            raise ValueError('That stop has changed. Reload the calendar before moving it.')
        if operation['kind'] == 'cancel':
            reason = operation.get('reason')
            if source is not target or not isinstance(reason,str) or not 1 <= len(reason.strip()) <= 500:
                raise ValueError('Give a cancellation reason of up to 500 characters.')
            source['items'].remove(item)
            source['estimate_valid'] = False
            return item
        before = operation.get('before')
        if before == item_id and source is target:
            return
        if before is not None and not any(i['id'] == before for i in target['items']):
            raise ValueError('The destination stop has changed. Reload the calendar.')
        source['items'].remove(item)
        position = next((n for n, i in enumerate(target['items']) if i['id'] == before), len(target['items']))
        if cross_week:
            item['id'] = f'cal-{uid}-item'
        target['items'].insert(position, item)
    source['estimate_valid'] = target['estimate_valid'] = False


def reorder_approved_day(conn, state, old_day, new_day, uid, actor, stamp, *, optimising=False, routed_trucks=()):
    """A calendar permutation may change the sequence of live jobs, never their publication or custody."""
    from binflow_acceptance import manifest
    day = new_day['date']
    old_ids = [i['job_id'] for i in old_day['items'] if i['kind'] == 'job']
    new_ids = [i['job_id'] for i in new_day['items'] if i['kind'] == 'job']
    jobs = conn.execute("""SELECT j.id,j.state,j.truck_id,j.run_order,j.status,j.driver_arrived_at,j.approval_status,j.schedule_live,
            EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id AND
                (i.delivered_at IS NOT NULL OR i.picked_up_at IS NOT NULL)) AS site_scanned
        FROM bf_jobs j WHERE j.scheduled_date=? AND ((j.schedule_live=1 AND j.approval_status='approved') OR (? AND j.state=?))
            AND j.approval_status!='rejected' AND j.status!='cancelled' AND (j.truck_id IS NOT NULL OR j.state=?)
        ORDER BY j.truck_id,j.run_order,j.id""", (day, optimising, state, state)).fetchall()
    visible = set(old_ids) & {j['id'] for j in jobs if j['state'] == state}
    if not visible:
        return False
    written = False
    for truck, group in groupby(jobs, key=lambda j: j['truck_id']):
        route = list(group)
        by_id = {j['id']: j for j in route}
        members = visible.intersection(by_id)
        desired = [jid for jid in new_ids if jid in members]
        if truck not in routed_trucks and desired == [jid for jid in old_ids if jid in members]:
            continue
        # Other states' stops on the same truck retain their positions.
        replacements = iter(desired)
        ordered = [by_id[next(replacements)] if j['id'] in members else j for j in route]
        if ordered == route:
            continue
        pinned = max((n+1 for n,j in enumerate(route)
                      if j['status'] != 'scheduled' or j['driver_arrived_at'] or j['site_scanned']), default=0)
        if ordered[:pinned] != route[:pinned]:
            raise ValueError('Move remaining stops after the last completed or arrived stop.')
        run = conn.execute('SELECT * FROM bf_runs WHERE truck_id=? AND run_date=?', (truck,day)).fetchone()
        if optimising and g.user['role'] != 'admin':
            from binflow_acceptance import ensure_run_unstarted
            ensure_run_unstarted(conn, truck, day)
        if optimising and run and run['departed_at']:
            live = [j for j in route if j['schedule_live'] and j['approval_status']=='approved']
            active = next((j for j in live if j['status']=='scheduled'), None)
            if active:
                position = route.index(active)+1
                if ordered[:position] != route[:position]:
                    raise ValueError('This run changed. Refresh the day to keep the driver’s current stop in place.')
                pinned = max(pinned,position)
        if run and run['returned_at']:
            raise ValueError('This truck has returned to the depot and its run is closed.')
        accepted = run and run['accepted_at'] and run['accepted_manifest'] == manifest(conn,truck,day)[2]
        rank = route[pinned-1]['run_order'] if pinned else -1
        for slot, job in zip(route[pinned:], ordered[pinned:]):
            # Older bookings may have identical run_order values. Give the remaining stops distinct ranks.
            rank = max(rank+1, slot['run_order'])
            if rank != job['run_order']:
                conn.execute('UPDATE bf_jobs SET run_order=? WHERE id=?', (rank,job['id']))
        written = True
        if accepted:
            _, snapshot, version = manifest(conn,truck,day)
            conn.execute('UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=?', (version,truck,day))
            conn.execute("""INSERT INTO bf_run_acceptance_history(truck_id,run_date,action,user_id,actor,manifest,created_at)
                VALUES(?,?,?,?,?,?,?)""", (truck,day,'Day route optimised' if optimising else 'Stop order changed by admin',uid,actor,snapshot,stamp))
    return written if optimising else True


def write_week_revision(conn, row, state, start, plan, action, uid, stamp):
    if row is None:
        wid = conn.execute("""INSERT INTO bf_schedule_weeks
            (state,week_start,revision,status,plan_json,updated_at,updated_by)
            VALUES(?,?,0,'draft','{}',?,?)""", (state,start,stamp,uid)).lastrowid
        row = dict(id=wid, revision=0, status='draft', driver_id=None)
    revision = row['revision'] + 1
    conn.execute("""UPDATE bf_schedule_weeks SET revision=?,plan_json=?,updated_at=?,updated_by=? WHERE id=?""",
                 (revision,json.dumps(plan),stamp,uid,row['id']))
    snapshot = dict(plan=plan,state=state,week=start,driver_id=row['driver_id'],status=row['status'])
    conn.execute("""INSERT INTO bf_schedule_history(week_id,revision,action,actor_id,created_at,snapshot)
        VALUES(?,?,?,?,?,?)""", (row['id'],revision,action,uid,stamp,json.dumps(snapshot)))


def calendar_progress_response(conn, *, editable=False):
    from binflow_schedule import STATES
    from binflow_calendar_progress import progress
    try:
        first = date.fromisoformat(request.args.get('first',''))
        last = date.fromisoformat(request.args.get('last',''))
        state = request.args.get('state','')
        if not 0 <= (last-first).days <= 41 or state not in ('',*STATES):
            raise ValueError('Choose one calendar month and a valid state.')
        days=progress(conn,first,last,state)
        if editable:
            from binflow_calendar_bins import add_stop_bins
            add_stop_bins(conn, (entry for day in days.values() for entry in day['entries']))
        if not g.get('bf_client'):
            from binflow_stop_exceptions import closeouts
            for (region,day),info in closeouts(conn,first.isoformat(),last.isoformat(),state).items():
                record=days.get(region+':'+day)
                if record is not None: record['closed']=info
        response = jsonify(days=days)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except (ValueError,TypeError) as exc:
        return jsonify(error=str(exc)),400


def calendar_weeks_response(conn, editable=False):
    from binflow_schedule import STATES, monday, get_plan
    try:
        state = request.args.get('state')
        if state not in STATES:
            raise ValueError('Choose a calendar state.')
        first = date.fromisoformat(monday(request.args.get('first')))
        last = date.fromisoformat(monday(request.args.get('last')))
        if not 0 <= (last-first).days <= 42:
            raise ValueError('Load one calendar month at a time.')
        from binflow_route_calendar import START
        weeks = []
        while first <= last:
            if first >= START:
                start = first.isoformat()
                row, plan = get_plan(conn, state, start)
                weeks.append(dict(key=key(state, start), state=state, start=start, plan=plan,
                                  status=row['status'] if row else 'draft',
                                  driver=row['driver_name'] if row else None))
                if editable:
                    from binflow_stop_exceptions import closeouts
                    from binflow_warehouse_hours import calendar_hours
                    weeks[-1]['hours'] = calendar_hours(conn,first,first+timedelta(days=6),state)
                    weeks[-1]['closed']={day:info for (_,day),info in closeouts(conn,start,(first+timedelta(days=6)).isoformat(),state).items()}
                    weeks[-1]['token'] = fingerprint(row,plan)
            first += timedelta(days=7)
        from binflow_calendar_labels import add_stop_labels, plan_items
        items = [item for week in weeks for item in plan_items(week['plan'])]
        add_stop_labels(conn, items)
        for week in weeks:
            for item in plan_items(week['plan']):
                if not item.get('job_id'):
                    item['driver_name'] = week['driver'] or 'Unassigned'
        if editable:
            from binflow_calendar_bins import add_stop_bins
            add_stop_bins(conn, items)
            held={r[0] for r in conn.execute('SELECT job_id FROM bf_calendar_holds')}
            pending={r[0] for r in conn.execute("SELECT job_id FROM bf_stop_exceptions WHERE decision='pending'")}
            for item in items:
                if item.get('job_id') in held:
                    item['detail']='Planning only · move to an open day to dispatch'
                if item.get('job_id') in pending:
                    item['can_rebook']=True
        return jsonify(weeks=weeks)
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400


def register_calendar_edit(app, db, require, now, actor):
    from binflow_schedule import (STATES, monday, get_plan, clean_plan, drivers,
                                  job_positions, ensure_job_editable, sync_jobs, refresh_runs)

    @app.get('/binflow/schedule/calendar-progress')
    @require('binflow_office')
    def bf_calendar_progress():
        return calendar_progress_response(db(), editable=True)

    @app.get('/binflow/schedule/calendar-data')
    @require('binflow_office')
    def bf_calendar_edit_data():
        return calendar_weeks_response(db(), editable=True)

    @app.post('/binflow/schedule/day-summary')
    @require('binflow_office')
    def bf_day_summary():
        from flask import render_template
        from binflow_day_summary import day_summary
        state = request.form.get('state')
        if state not in STATES:
            return jsonify(error='Choose a calendar state.'), 400
        try:
            day = checked_day(request.form.get('date')).isoformat()
            summary = day_summary(db(), state, day)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(html=render_template('binflow/day_summary.html', s=summary))

    @app.post('/binflow/schedule/optimise')
    @require('binflow_office')
    def bf_optimise_day():
        from binflow_day_optimise import segments, propose
        from binflow_road_routes import api_key
        from binflow_stop_exceptions import ensure_day_open
        conn = db()
        try:
            state = request.form.get('state')
            if state not in STATES:
                raise ValueError('Choose a valid calendar state.')
            date = checked_day(request.form.get('date')).isoformat()
            start = monday(date)
            keep_first = request.form.get('keep_first') == '1'
            token = request.form.get('token')

            def read_day():
                ensure_day_open(conn,state,date)
                row, plan = get_plan(conn,state,start)
                day = next(d for d in plan['days'] if d['date']==date)
                return row, plan, day

            conn.execute('BEGIN')
            row, plan, day = read_day()
            if token != fingerprint(row,plan):
                conn.rollback()
                return jsonify(error='The calendar changed. Refresh the day and select Optimise again.'),409
            routes, blocked = segments(conn,state,day,keep_first)
            maps_key = api_key(conn)
            conn.rollback()

            # Route lookups run outside the write transaction so drivers can keep scanning.
            try:
                ordered, message = propose(day['items'], routes, maps_key, blocked)
            except ValueError as error:
                return jsonify(error=f'Route order was not saved. {error}'), 400
            conn.execute('BEGIN IMMEDIATE')
            row, plan, day = read_day()
            if token != fingerprint(row,plan) or (routes,blocked) != segments(conn,state,day,keep_first):
                conn.rollback()
                return jsonify(error='Bookings or driver progress changed. Refresh the day and select Optimise again.'),409
            changed = ordered != day['items']
            stamp, uid = now(), g.user['id']
            updated = dict(day, items=ordered, estimate_valid=False, loads=[])
            routed_trucks = {r.owner[1] if r.owner[0] == 'truck' else None for r in routes}
            synced = reorder_approved_day(conn, state, day, updated, uid, actor(), stamp,
                                         optimising=True, routed_trucks=routed_trucks)
            if synced and not changed:
                message += ' Driver run order updated to match the calendar.'
            changed = changed or synced
            if changed:
                day.update(updated)
                write_week_revision(conn,row,state,start,plan,'Day route optimised',uid,stamp)
            conn.commit()
            return jsonify(changed=changed,message=message)
        except (ValueError,TypeError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            return jsonify(error=str(exc) if isinstance(exc,ValueError) or str(exc).startswith('Shared rigid:') else 'The day could not be optimised. Refresh and try again.'),400

    @app.post('/binflow/schedule/calendar-save')
    @require('binflow_office')
    def bf_calendar_edit_save():
        try:
            try:
                operations = json.loads(request.form.get('moves', ''))
                tokens = json.loads(request.form.get('tokens', ''))
            except (ValueError, TypeError):
                raise ValueError('The calendar changes could not be read.') from None
            if not isinstance(operations, list) or not 1 <= len(operations) <= 200 or not isinstance(tokens, dict):
                raise ValueError('Save between 1 and 200 calendar moves at a time.')
            affected = set()
            for op in operations:
                if not isinstance(op, dict) or op.get('state') not in STATES:
                    raise ValueError('Choose a valid state for each move.')
                for field in ('source', 'target'):
                    affected.add(key(op['state'], checked_day(op.get(field)).isoformat()))
            if len(affected) > 48:
                raise ValueError('Save a smaller range of calendar changes.')
            if len({op.get('uid') for op in operations if isinstance(op.get('uid'), str)}) != len(operations):
                raise ValueError('Each calendar move needs its own reference.')
            conn = db()
            conn.execute('BEGIN IMMEDIATE')
            rows, original, plans = {}, {}, {}
            for identity in sorted(affected):
                state, start = identity.split(':')
                row, plan = get_plan(conn, state, start)
                if tokens.get(identity) != fingerprint(row, plan):
                    conn.rollback()
                    return jsonify(error='This calendar changed in another session. Reload before saving; no moves were applied.'), 409
                rows[identity], original[identity], plans[identity] = row, plan, copy.deepcopy(plan)
            from binflow_stop_exceptions import closeouts
            locked = {}
            for identity in affected:
                region, first = identity.split(':')
                locked.update(closeouts(conn,first,(checked_day(first)+timedelta(days=6)).isoformat(),region))
            admin_transfers = set()
            cancellations = []
            for operation in operations:
                for field in ('source','target'):
                    day_key = (operation['state'],operation[field])
                    if day_key in locked:
                        if (g.user['role']!='admin' or operation['kind'] not in ('item','move_day','day')
                                or operation['source']==operation['target']):
                            raise ValueError('This day is completed and locked. Only admins can transfer outstanding jobs.')
                        admin_transfers.add(day_key)
                removed = apply_move(plans, operation)
                if removed:
                    cancellations.append((removed, operation))

            # Cross-week transfers retain the docket, physical reservations and truck.
            # Detach only the weekly ownership inside this transaction, then reassign.
            old_owner = {jid: identity for identity, plan in original.items() for jid in job_positions(plan)}
            new_owner = {}
            for identity, plan in plans.items():
                for jid in job_positions(plan):
                    if jid in new_owner:
                        raise ValueError('A job cannot appear in two weeks.')
                    new_owner[jid] = identity
            transfers = {jid for jid in old_owner if new_owner.get(jid) != old_owner[jid]}
            records, changed_runs = {}, set()
            for jid in transfers:
                job = conn.execute('SELECT * FROM bf_jobs WHERE id=?', (jid,)).fetchone()
                closed_source = (job['state'],job['scheduled_date']) in admin_transfers
                ensure_job_editable(conn, job, closed_source=closed_source)
                records[jid] = job
                if job['truck_id'] and not closed_source:
                    changed_runs.add((job['truck_id'], job['scheduled_date']))
                conn.execute('UPDATE bf_jobs SET schedule_week_id=NULL WHERE id=?', (jid,))

            order_weeks = set()
            stamp, uid = now(), g.user['id']
            order_only = g.user['role'] == 'admin' and all(
                op['kind'] == 'item' and op['source'] == op['target'] for op in operations)
            for identity in sorted(affected):
                state, start = identity.split(':')
                row = rows[identity]
                if order_only:
                    moved_days = {op['source'] for op in operations if key(op['state'], op['source']) == identity}
                    for old_day, day in zip(original[identity]['days'], plans[identity]['days']):
                        if day['date'] in moved_days and reorder_approved_day(conn,state,old_day,day,uid,actor(),stamp):
                            order_weeks.add(identity)
                    if identity in order_weeks:
                        # apply_move permuted existing server-side items. Keep independently released jobs live,
                        # including when the surrounding week is a draft or has never been saved.
                        continue
                plans[identity] = clean_plan(conn, plans[identity], original[identity], state, start,
                                             row['id'] if row else None, admin_transfers=admin_transfers)
                if row and row['status'] == 'published' and row['driver_id'] not in {u['id'] for u in drivers(conn, state)}:
                    raise ValueError(f'Open Calendar options in the calendar to update the assigned {state} driver before saving.')

            for identity in sorted(affected):
                state, start = identity.split(':')
                row, plan = rows[identity], plans[identity]
                if not row:
                    wid = conn.execute('''INSERT INTO bf_schedule_weeks
                        (state,week_start,revision,status,plan_json,updated_at,updated_by)
                        VALUES(?,?,0,'draft','{}',?,?)''', (state, start, stamp, uid)).lastrowid
                    row = dict(id=wid, revision=0, status='draft', driver_id=None)
                # Keep source indices intact so jobs after a transfer close the gap.
                previous = original[identity]
                for jid in set(job_positions(previous)) | set(job_positions(plan)):
                    records.setdefault(jid, conn.execute('SELECT * FROM bf_jobs WHERE id=?', (jid,)).fetchone())
                publish = row['status'] == 'published'
                if identity not in order_weeks:
                    sync_jobs(conn, previous, plan, row, row['driver_id'], publish, uid, actor(), stamp,
                              app.extensions['bf_review_allocation'], deferred_runs=changed_runs, calendar_move=True,
                              admin_transfers=admin_transfers)
                label = 'Calendar moves saved and republished' if publish else 'Calendar moves saved as draft'
                if admin_transfers:
                    label = 'Admin transferred work across a locked day'
                if identity in order_weeks:
                    label = 'Same-day stop order saved by admin'
                write_week_revision(conn, row, state, start, plan, label, uid, stamp)
            for item, op in cancellations:
                if item.get('job_id'):
                    conn.execute("UPDATE bf_jobs SET schedule_live=0,driver_id=NULL,truck_id=NULL,vehicle='' WHERE id=?", (item['job_id'],))
                    app.extensions['bf_cancel_job_record'](item['job_id'],op['reason'].strip())
                conn.execute("UPDATE bf_schedule_history SET action=action || ? WHERE week_id=(SELECT id FROM bf_schedule_weeks WHERE state=? AND week_start=?) AND revision=(SELECT revision FROM bf_schedule_weeks WHERE state=? AND week_start=?)",
                    (' · Cancelled '+item['title']+' '+op['source']+' — '+op['reason'].strip(),op['state'],monday(op['source']),op['state'],monday(op['source'])))
            # Check destination truck assignments only after every transfer is in place.
            refresh_runs(conn, changed_runs, records, uid, actor(), stamp)
            conn.commit()
            if order_weeks == affected:
                return jsonify(message='Stop order saved. Drivers see the updated order on their run.')
            if len(operations) == 1 and operations[0]['kind'] in ('day', 'move_day', 'item'):
                op = operations[0]
                action = {'day':'Days swapped', 'move_day':'Day moved', 'item':'Job moved'}[op['kind']]
                target = rows[key(op['state'], op['target'])]
                status = 'Published schedule updated.' if target and target['status'] == 'published' else 'Destination week is a draft. Approve it to publish the schedule.'
                if (op['state'],op['target']) in admin_transfers:
                    status = 'Saved to the locked day for planning only. The finished run stays closed.'
                return jsonify(message=f"{action}. {op['state']} · {checked_day(op['target']):%a %d %b %Y}. {status}")
            return jsonify(message='Calendar changes saved. Published weeks updated. Draft weeks still need approval.')
        except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
            db().rollback()
            return jsonify(error=str(exc) if isinstance(exc,ValueError) or str(exc).startswith('Shared rigid:') else 'The calendar could not be saved. Reload and try again.'), 400
