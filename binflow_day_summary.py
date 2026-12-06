"""Read-only forecast for one state-day in the current calendar order."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import binflow_road_routes as roads
from binflow_day_optimise import location
from binflow_route_calendar import BREAK, DAY_LIMIT, PREP, WAIT, leg
from binflow_schedule import get_plan, monday
from binflow_stop_exceptions import closeouts


def travel(key, places):
    """Return to the same warehouse. Never silently skip an unknown leg."""
    if key:
        route = roads.round_trip(key, places[0].waypoint(), [p.waypoint() for p in places[1:]])
        if route:
            return route['distance_km'], route['drive_minutes'], 'Google Maps'
    if any(not p.point for p in places):
        return None, None, 'Missing location'
    geo = {'points': {i: dict(lat=p.point[0], lon=p.point[1]) for i, p in enumerate(places)}}
    legs = [leg(geo, '', i, (i+1) % len(places)) for i in range(len(places))]
    return round(sum(k for _, k in legs), 1), sum(m for m, _ in legs), 'Location estimate'


def bin_counts(conn, job):
    # A scanned rollout slot now has a serial in bf_job_bins. Count it only once.
    counts = {'collect': Counter(), 'deliver': Counter()}
    for r in conn.execute("""SELECT direction,size_name,COUNT(*) AS n FROM bf_job_bins
            WHERE job_id=? AND (active=1 OR delivered_at IS NOT NULL OR picked_up_at IS NOT NULL)
            GROUP BY direction,size_name""", (job['id'],)):
        counts[r['direction']][r['size_name']] += r['n']
    if job['status'] == 'scheduled':
        for r in conn.execute("""SELECT z.name,COUNT(*) AS n FROM bf_rollout_slots s
                JOIN bf_sizes z ON z.id=s.size_id WHERE s.job_id=? AND s.item_id IS NULL
                GROUP BY z.id""", (job['id'],)):
            counts['deliver'][r['name']] += r['n']
    return counts


def day_summary(conn, state, date):
    week, plan = get_plan(conn, state, monday(date))
    day = next(d for d in plan['days'] if d['date'] == date)
    locked = (state, date) in closeouts(conn, date, date, state)
    rows = {r['id']: dict(r) for r in conn.execute("""SELECT l.id,l.name,l.kind,l.client_id,l.address,l.state,
            p.suburb,p.postcode,f.latitude,f.longitude,cp.warehouse_id,
            EXISTS(SELECT 1 FROM bf_live_cycle x WHERE l.id IN (x.origin_id,x.destination_id)) AS test_depot
        FROM bf_locations l LEFT JOIN bf_client_site_profiles p ON p.location_id=l.id
        LEFT JOIN bf_collection_profiles cp ON cp.location_id=l.id
        LEFT JOIN bf_geofences f ON f.location_id=l.id WHERE l.state=?""", (state,))}
    depots = [r['id'] for r in rows.values() if r['kind']=='warehouse' and not r['test_depot']]
    totals = {'deliver': Counter(), 'collect': Counter(), 'visit': Counter()}
    clients, sites, issues = set(), set(), set()
    routes, latest = [], {}
    visits = baling = stops = 0
    for item in day['items']:
        if item['kind'] == 'baling':
            baling = 480
            latest.clear()
            continue
        job = None
        if item['kind']=='job':
            job = conn.execute("""SELECT j.*,t.name AS truck_name FROM bf_jobs j
                LEFT JOIN bf_trucks t ON t.id=j.truck_id WHERE j.id=? AND j.state=?""",
                (item['job_id'], state)).fetchone()
            if not job or job['status']=='cancelled' or job['approval_status']=='rejected':
                continue
        site = job['site_id'] if job else item.get('site_id')
        row = rows.get(site, {})
        name = row.get('name') or item['title']
        clients.add(('client', row['client_id']) if row.get('client_id') else ('site', site or item['id']))
        sites.add(site or item['id'])
        stops += 1
        if job:
            counts = bin_counts(conn, job)
            for direction, sizes in counts.items():
                totals[direction].update(sizes)
            # Existing planner treats an exchange as one bin position handled at both ends.
            units = max(sum(sizes.values()) for sizes in counts.values())
        else:
            visits += 1
            sizes = Counter({r['name']: r['quantity'] for r in conn.execute("""SELECT z.name,r.quantity
                FROM bf_site_requirements r JOIN bf_sizes z ON z.id=r.size_id WHERE r.location_id=?""", (site,))})
            totals['visit'].update(sizes)
            units = sum(sizes.values())
        if not units:
            issues.add('Confirm bin quantities for ' + name)
        depot = (job['warehouse_id'] if job else row.get('warehouse_id')) or (depots[0] if len(depots)==1 else None)
        truck = job['truck_id'] if job else None
        driver = (job['driver_id'] if job else None) or (week or {}).get('driver_id')
        owner = ('driver', driver) if driver else ('truck', truck)
        route = latest.get(owner)
        if not route or route['depot'] != depot or route['truck'] != truck:
            warehouse = rows.get(depot)
            route = dict(owner=owner, depot=depot, truck=truck, name=(job['truck_name'] if job else None) or 'Unassigned truck',
                         warehouse=warehouse['name'] if warehouse else 'Depot to confirm', places=[location(warehouse)],
                         stops=0, units=0, names=[])
            latest[owner] = route
            routes.append(route)
        if not row.get('address') and job and job['site_address'] and row:
            row = dict(row, address=job['site_address'])
        route['places'].append(location(row or None))
        route['stops'] += 1
        route['units'] += units
        route['names'].append(name)

    key = roads.api_key(conn) if routes else None
    # Runs sharing either a driver or a truck must be counted sequentially.
    groups = []
    for route in routes:
        resources = {route['owner']}
        if route['truck']:
            resources.add(('truck', route['truck']))
        for group in groups[:]:
            if resources & group:
                resources.update(group)
                groups.remove(group)
        groups.append(resources)
    workloads = defaultdict(int)
    distance = drive = service = handling = 0
    if routes:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda r: travel(key, r['places']), routes))
        for route, (km, minutes, basis) in zip(routes, results):
            route.update(km=km, drive=minutes, basis=basis)
            if km is None:
                missing = [name for name, place in zip([route['warehouse'], *route['names']], route['places'])
                           if not place.point]
                issues.add('Route unavailable. Check ' + ', '.join(dict.fromkeys(missing)))
            distance += km or 0
            drive += minutes or 0
            onsite = 10 * route['stops'] + 3 * route['units']
            depot_time = 20 + 4 * route['units']
            service += onsite
            handling += depot_time
            route['minutes'] = onsite + depot_time + (minutes or 0)
            crew = next(i for i, group in enumerate(groups) if route['owner'] in group)
            route['crew'] = crew
            workloads[crew] += route['minutes']
    allowance = PREP + BREAK + WAIT
    crews = []
    for i, minutes in workloads.items():
        runs = [r for r in routes if r['crew'] == i]
        total = minutes + allowance + baling
        crews.append(dict(name=' / '.join(dict.fromkeys(r['name'] for r in runs)),
                          duration=total, margin=DAY_LIMIT-total))
    duration = max((c['duration'] for c in crews), default=baling)
    sizes = sorted(set().union(*totals.values()))
    return dict(state=state, date=date, clients=len(clients), sites=len(sites), stops=stops,
                visits=visits, sizes=sizes, totals=totals, booked=sum(totals['deliver'].values())+sum(totals['collect'].values()),
                km=round(distance, 1) if all(r['km'] is not None for r in routes) else None,
                routes=routes, crews=crews, duration=duration, margin=DAY_LIMIT-duration,
                drive=drive, service=service, handling=handling, allowances=allowance*len(workloads),
                issues=sorted(issues), baling=baling, locked=locked, unassigned=any(not r['truck'] for r in routes))
