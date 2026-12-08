"""Personal dispatch preview, independent of the driver clock."""
from collections import Counter
from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

from flask import abort, g, make_response, request

from binflow_calendar_bins import bin_lines, stop_counts
from binflow_calendar_labels import add_stop_labels
from binflow_calendar_limits import protect_baling
from binflow_permissions import can_view_run, is_driver, state_scope
from binflow_schedule import job_item

ZONES = dict(QLD='Brisbane', NSW='Sydney', ACT='Sydney', VIC='Melbourne', TAS='Hobart',
             SA='Adelaide', NT='Darwin', WA='Perth')


def driver_only(conn):
    if not is_driver(conn, g.user) or g.get('live_cycle') or g.get('bf_demo_token'):
        abort(403)


def local_date(stamp, state):
    return datetime.fromisoformat(stamp).astimezone(ZoneInfo('Australia/' + ZONES[state])).date()


def add_transfers(conn, uid, state, days):
    """Show only the latest active Empire Wire assignment, with no PO or price data."""
    from binflow_interstate import PLACES
    from binflow_transfer_dispatch import ACTIVE
    for row in conn.execute("""SELECT b.id,b.origin,b.pickup_date,b.delivery_date,b.pickup_time,
            b.pickup_company,b.delivery_company,b.pickup_address,b.delivery_address,b.client_name,
            b.goods,b.client_notes,b.bulk_dispatched_at,b.bulk_delivered_at,d.decision,d.event,
            (SELECT t.status FROM bf_interstate_manifests m JOIN bf_bale_transfers t ON t.id=m.transfer_id
             WHERE m.booking_id=b.id ORDER BY m.transfer_id DESC LIMIT 1) AS manifest_status
            FROM bf_load_dispatches d JOIN bf_interstate_bookings b ON b.id=d.booking_id
            WHERE d.target=? AND b.locked_at IS NOT NULL AND b.cancelled_at IS NULL
            AND (b.pickup_date BETWEEN ? AND ? OR b.delivery_date BETWEEN ? AND ?)
            AND d.id=(SELECT MAX(x.id) FROM bf_load_dispatches x WHERE x.booking_id=b.id)
            ORDER BY b.pickup_date,b.pickup_time,b.id""",
            (f'driver:{uid}',min(days),max(days),min(days),max(days))):
        if (row['event'] not in ACTIVE or row['decision']=='denied'
                or PLACES.get(row['origin'], ('',''))[1] != state):
            continue
        delivered = row['bulk_delivered_at'] or row['manifest_status'] in ('received','handed_over')
        picked = delivered or row['bulk_dispatched_at'] or row['manifest_status']=='transit'
        for prefix, label, done in [('pickup','Pickup',picked), ('delivery','Drop-off',delivered)]:
            when = row[prefix+'_date']
            if when in days:
                company = row[prefix+'_company'] or row['client_name']
                days[when]['stops'].append(dict(kind='transfer',transfer_id=row['id'],leg=prefix,title=f'{label} · {company}',
                    reference=f"IT-{row['id']:06d}", address=row[prefix+'_address'],
                    time=row['pickup_time'] if prefix=='pickup' else '', notes=row['client_notes'],
                    instructions=row['goods'], calendar_outcome='completed' if done else '',
                    pending=not row['decision']))


def week_data(conn, user, state, selected):
    start = selected - timedelta(days=selected.weekday())
    days = {}
    for offset in range(7):
        d = start + timedelta(days=offset)
        days[d.isoformat()] = dict(date=d, stops=[], notes=[], counts={'deliver': Counter(), 'collect': Counter()})
    uid = user['id']
    jobs, sites, runs = {}, {}, {}
    # Read live dockets, never the snapshot of jobs saved at publication.
    for row in conn.execute("""SELECT j.*,t.name AS truck,p.driver_instructions
            FROM bf_jobs j LEFT JOIN bf_trucks t ON t.id=j.truck_id
            LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=j.scheduled_date
            LEFT JOIN bf_client_site_profiles p ON p.location_id=j.site_id
            WHERE j.scheduled_date BETWEEN ? AND ? AND j.state=? AND j.schedule_live=1
            AND j.approval_status='approved' AND j.status!='cancelled' AND COALESCE(r.driver_id,j.driver_id)=?
            AND (j.driver_id IS NULL OR j.driver_id=?)
            ORDER BY j.scheduled_date,t.name,j.run_order,j.id""", (min(days), max(days), state, uid, uid)):
        when, truck = row['scheduled_date'], row['truck_id']
        if truck:
            if (truck, when) not in runs:
                runs[truck, when] = can_view_run(conn, user, truck, when, include_available=False)
            if not runs[truck, when]:
                continue
        item = job_item(row)
        item.update(truck_id=truck,truck=row['truck'], depot=row['warehouse_name'], notes=row['notes'],
                    instructions=row['driver_instructions'])
        jobs[when, row['id']] = item
        sites[when, row['site_id']] = item
        days[when]['stops'].append(item)

    for record in conn.execute("""SELECT plan_json FROM bf_schedule_weeks
            WHERE driver_id=? AND state=? AND week_start=? AND status='published'""", (uid, state, min(days))):
        for plan in protect_baling(json.loads(record['plan_json']))['days']:
            when = plan['date']
            if when not in days:
                continue
            if plan.get('notes'):
                days[when]['notes'].append(plan['notes'])
            for entry in plan['items']:
                kind = entry['kind']
                match = jobs.get((when, entry.get('job_id'))) if kind == 'job' else sites.get((when, entry.get('site_id')))
                if match:
                    if entry.get('notes') and entry['notes'] != match['notes']:
                        match['dispatch'] = entry['notes']
                    match['time'] = match['time'] or entry.get('time')
                elif kind in ('visit', 'baling'):
                    days[when]['stops'].append(entry)
    add_transfers(conn,uid,state,days)
    stops = [item for day in days.values() for item in day['stops']]
    add_stop_labels(conn, stops)
    for day in days.values():
        for item in day['stops']:
            item['day'] = day['date'].isoformat()
    for item, counts in stop_counts(conn, stops):
        item['lines'] = bin_lines(counts or {})
        for kind in ('deliver', 'collect'):
            days[item['day']]['counts'][kind].update((counts or {}).get(kind, {}))
    totals = Counter()
    for day in days.values():
        day['lines'] = bin_lines(day['counts'])
        for line in day['lines']:
            totals[line['kind']] += line['total']
        day['visits'] = sum(i['kind'] != 'baling' for i in day['stops'])
        totals['stops'] += day['visits']
        day['done'] = sum(i.get('calendar_outcome') == 'completed' for i in day['stops'])
        if day['stops'] or day['notes']:
            totals['days'] += 1
    return days, totals


def register(app, db, access, render, now, event):
    @app.get('/binflow/driver/calendar')
    @access
    def bf_driver_calendar():
        conn = db()
        driver_only(conn)
        state = state_scope(g.user)
        today = local_date(now(), state)
        tomorrow = today + timedelta(days=1)
        try:
            selected = date.fromisoformat(request.args.get('date', today.isoformat()))
            if not 1900 <= selected.year <= 2200:
                abort(400)
        except ValueError:
            abort(400)
        days, totals = week_data(conn, g.user, state, selected)
        from binflow_driver_requests import preview_actions
        active_run, past_requests = preview_actions(conn,g.user,days[selected.isoformat()],today)
        response = make_response(render('driver_calendar', driver_mode=True, journey_mode=True,active_run=active_run,past_requests=past_requests,
            today=today, tomorrow=tomorrow, selected=selected, state=state, days=list(days.values()),
            chosen=days[selected.isoformat()], totals=totals,
            previous=selected-timedelta(days=7), following=selected+timedelta(days=7)))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    from binflow_preload import register_preload
    register_preload(app, db, access, render, now, event)
