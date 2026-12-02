"""Sequence one calendar day's existing bookings without changing their assignments."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby

from binflow_calendar_labels import _address_suburb
from binflow_gps import distance_m
from binflow_route_calendar import geography
import binflow_road_routes as roads


@dataclass(frozen=True)
class Place:
    address: str = ''
    point: tuple = ()
    fence: bool = False

    def waypoint(self):
        if self.point and (self.fence or not self.address):
            lat, lng = self.point
            return {'location': {'latLng': {'latitude': lat, 'longitude': lng}}}
        return {'address': self.address} if self.address else None


def location(row):
    """Use a saved fence or street for Google and a local point for estimates."""
    if row is None:
        return Place()
    street = (row['address'] or '').strip()
    suburb = (row['suburb'] or '').strip()
    state = row['state']
    parts = [street]
    for part in (suburb, row['postcode']):
        if part and part.casefold() not in street.casefold():
            parts.append(part)
    address = ', '.join([*parts, state, 'Australia']) if street else ''
    if row['latitude'] is not None and row['longitude'] is not None:
        return Place(address, (row['latitude'], row['longitude']), True)
    points = geography()['points']
    for name in (suburb, _address_suburb(street, state), row['name']):
        point = points.get(state + '|' + (name or '').strip().casefold())
        if point:
            return Place(address, (point['lat'], point['lon']))
    return Place(address)


@dataclass(frozen=True)
class BookedStop:
    block: int
    depot: int | None
    slot: int
    place: Place
    progressed: bool
    timed: bool


@dataclass(frozen=True)
class Segment:
    owner: tuple
    start: Place
    stops: tuple  # (calendar index, Place) in their saved order
    finish: Place


def segments(conn, state, day, keep_first):
    date = day['date']
    jobs = {r['id']: dict(r) for r in conn.execute("""
        SELECT j.id,j.state,j.site_id,j.site_address,j.warehouse_id,j.truck_id,j.driver_id,j.run_order,
               j.status,j.approval_status,j.schedule_live,j.scheduled_time,j.driver_arrived_at,
               r.departed_at,r.returned_at, EXISTS(SELECT 1 FROM bf_job_bins b WHERE b.job_id=j.id
               AND (b.delivered_at IS NOT NULL OR b.picked_up_at IS NOT NULL)) AS scanned
        FROM bf_jobs j LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=j.scheduled_date
        WHERE j.scheduled_date=? ORDER BY j.truck_id,j.run_order,j.id""", (date,))}
    live = [j for j in jobs.values() if j['schedule_live'] and j['approval_status']=='approved' and j['status']!='cancelled']
    pinned = set()
    shared = set()
    listed = {i.get('job_id') for i in day['items']}
    for truck, group in groupby(live, key=lambda j:j['truck_id']):
        if truck is None:
            continue
        route = list(group)
        if any(j['id'] not in listed for j in route):
            shared.add(truck)
        last = max((n for n,j in enumerate(route) if j['status']!='scheduled' or j['scanned'] or j['driver_arrived_at']), default=-1)
        if route[0]['departed_at']:
            current = next((n for n,j in enumerate(route) if j['status']=='scheduled'), -1)
            last = max(current, last)
        pinned.update(j['id'] for j in route[:last+1])

    places = {}
    depots = []
    site_depots = {}
    for r in conn.execute("""SELECT l.id,l.kind,l.name,l.address,l.state,p.suburb,p.postcode,
            f.latitude,f.longitude,cp.warehouse_id,
            EXISTS(SELECT 1 FROM bf_live_cycle x WHERE l.id IN (x.origin_id,x.destination_id)) AS test_depot
        FROM bf_locations l LEFT JOIN bf_client_site_profiles p ON p.location_id=l.id
        LEFT JOIN bf_collection_profiles cp ON cp.location_id=l.id
        LEFT JOIN bf_geofences f ON f.location_id=l.id WHERE l.state=?""", (state,)):
        if r['kind']=='warehouse' and not r['test_depot']:
            depots.append(r['id'])
        places[r['id']] = r
        site_depots[r['id']] = r['warehouse_id']
    @lru_cache(None)
    def place(lid, saved_address=''):
        row = places.get(lid)
        if row and not row['address'] and saved_address:
            row = dict(row, address=saved_address)
        return location(row)

    runs = defaultdict(list)
    blocked = set()
    block = 0
    for slot, item in enumerate(day['items']):
        if item['kind'] not in ('job', 'visit'):
            block += 1
            continue
        job = jobs.get(item.get('job_id'), {})
        if item['kind']=='job' and (not job or job['status']=='cancelled' or job['approval_status']=='rejected'):
            continue
        truck = job.get('truck_id')
        if truck in shared or job.get('returned_at'):
            blocked.add(truck)
            continue
        site = job.get('site_id') or item.get('site_id')
        depot = job.get('warehouse_id') or site_depots.get(site) or (depots[0] if len(depots)==1 else None)
        owner = ('truck', truck) if truck else ('driver', job.get('driver_id'))
        progressed = job.get('id') in pinned or (bool(job) and
            (job['status']!='scheduled' or job['scanned'] or job['driver_arrived_at']))
        destination = place(site, job.get('site_address') or item.get('address', ''))
        timed = bool(item.get('time') or job.get('scheduled_time'))
        runs[owner].append(BookedStop(block, depot, slot, destination, progressed, timed))

    result = []
    for owner, stops in runs.items():
        # All blocks before the current physical stop are already behind this driver.
        last = max((n for n,rec in enumerate(stops) if rec.progressed), default=-1)
        if keep_first:
            last = max(0, last)
        for (_, depot), section in groupby(enumerate(stops), key=lambda pair:(pair[1].block, pair[1].depot)):
            base = place(depot)
            start = base
            pending = []
            for n, stop in section:
                if n <= last or stop.timed:
                    if len(pending)>1:
                        result.append(Segment(owner, start, tuple(pending), stop.place))
                    start, pending = stop.place, []
                else:
                    pending.append((stop.slot, stop.place))
            if len(pending)>1:
                result.append(Segment(owner, start, tuple(pending), base))
    return result, blocked


def local_order(origin, points, finish):
    """Optimise distance between anchors. Keep the current order on equal cost."""
    nodes = [origin, *points, finish]
    distances = [[distance_m(*p, *q) for q in nodes] for p in nodes]
    end = len(nodes)-1
    initial = list(range(1, end))

    def length(route):
        return sum(distances[a][b] for a,b in zip([0,*route], [*route,end]))

    if len(points) <= 10:
        @lru_cache(None)
        def shortest(a, remaining):
            if not remaining:
                return distances[a][end], ()
            candidates = []
            for b in remaining:
                cost, tail = shortest(b, tuple(i for i in remaining if i!=b))
                candidates.append((distances[a][b]+cost, (b,)+tail))
            return min(candidates)
        _, path = shortest(0, tuple(initial))
    else:
        remaining = set(initial)
        nearest = []
        current = 0
        while remaining:
            current = min(remaining, key=lambda i:(distances[current][i],i))
            nearest.append(current)
            remaining.remove(current)
        path = min((initial[:], nearest), key=length)
        # 2-opt includes the return leg and can improve an already good manual order.
        for _ in range(len(path)):
            best, swap = 0.01, None
            chain = [0, *path, end]
            for a in range(1, len(chain)-2):
                for b in range(a+1, len(chain)-1):
                    x,y,u,v = chain[a-1],chain[a],chain[b],chain[b+1]
                    gain = distances[x][y]+distances[u][v]-distances[x][u]-distances[y][v]
                    if gain > best:
                        best, swap = gain, (a-1,b)
            if swap is None:
                break
            a,b = swap
            path[a:b] = reversed(path[a:b])
    if length(initial) <= length(path)+0.01:
        path = initial
    return [i-1 for i in path]


def optimise(segment, api_key):
    start, stops, finish = segment.start, list(segment.stops), segment.finish
    if api_key and start.waypoint() and finish.waypoint():
        routable = [(slot,p.waypoint()) for slot,p in stops if p.waypoint()]
        if 2 <= len(routable) <= 25:
            slots, waypoints = zip(*routable)
            try:
                order = roads.optimised_indices(api_key, start.waypoint(), list(waypoints), finish.waypoint())
                return dict(zip(slots, (slots[i] for i in order))), {'Google road routing'}, len(stops)-len(slots)
            except ValueError:
                pass
    mapped = [(slot,p.point) for slot,p in stops if p.point]
    if len(mapped)<2 or not start.point or not finish.point:
        return {}, set(), len(stops)
    usable, points = zip(*mapped)
    order = local_order(start.point, points, finish.point)
    return dict(zip(usable, (usable[i] for i in order))), {'geographic estimate'}, len(stops)-len(mapped)


def road_sections(segment):
    # Google accepts 25 intermediates. Seed large routes geographically, then hold a
    # shared stop fixed between neighbouring sections so their endpoints agree.
    stops = list(segment.stops)
    if len(stops) <= 25:
        return [(segment, [slot for slot,_ in stops])]
    slots = [slot for slot,_ in stops]
    if all(p.point for _,p in stops) and segment.start.point and segment.finish.point:
        seed = local_order(segment.start.point, [p.point for _,p in stops], segment.finish.point)
        stops = [stops[i] for i in seed]
    count = (len(stops)+25)//26
    size = min(25, (len(stops)+count-1)//count)
    result = []
    start = segment.start
    for i in range(0, len(stops), size+1):
        join = i+size
        finish = stops[join][1] if join<len(stops) else segment.finish
        # One fixed connector is included as a single-stop mapping after each batch.
        result.append((Segment(segment.owner, start, tuple(stops[i:join]), finish), slots[i:join]))
        if join<len(stops):
            result.append((Segment(segment.owner, finish, (stops[join],), finish), slots[join:join+1]))
        start = finish
    return result


def propose(items, segments, api_key, blocked):
    ordered = items[:]
    methods = set()
    missing = 0
    batches = []
    for segment in segments:
        if api_key:
            batches.extend(road_sections(segment))
        else:
            batches.append((segment, [slot for slot,_ in segment.stops]))

    def calculate(batch):
        segment, targets = batch
        sources = [s for s,_ in segment.stops]
        if len(sources) == 1:
            return dict(zip(targets,sources)), set(), 0
        result, used, skipped = optimise(segment, api_key)
        return dict(zip(targets, (result.get(s,s) for s in sources))), used, skipped

    if len(batches)>1 and api_key:
        with ThreadPoolExecutor(max_workers=4) as pool:
            changes = list(pool.map(calculate,batches))
    else:
        changes = [calculate(batch) for batch in batches]
    for mapping, used, skipped in changes:
        methods.update(used)
        missing += skipped
        for slot, source in mapping.items():
            ordered[slot] = items[source]
    moved = sum(a['id'] != b['id'] for a,b in zip(items,ordered))
    if moved:
        message = f'Optimised and saved. {moved} stops changed position.'
    elif methods:
        message = 'Route checked. The stops are already in the recommended order.'
    else:
        message = 'No stops could be reordered on this day.'
    if methods:
        message += ' Routing used ' + ' and '.join(sorted(methods)) + '.'
    if 'geographic estimate' in methods:
        message += (' Check Google Maps settings and stop addresses for road routing.' if api_key else
                    ' Connect a Google Maps server key in Setup to optimise by road.')
    if missing:
        unit = 'stop' if missing == 1 else 'stops'
        message += f' Kept {missing} {unit} in place. Check the site and depot addresses or geofences.'
    if blocked:
        message += ' Closed runs and trucks with bookings outside this day view were kept in place.'
    return ordered, message
