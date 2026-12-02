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
    # Some depot addresses end with the suburb without a separating comma or state.
    words = street.rstrip(' ,').casefold().split()
    for length in range(min(5, len(words)), 0, -1):
        point = points.get(state + '|' + ' '.join(words[-length:]))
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


def segments(conn, state, day, keep_first):
    date = day['date']
    listed = {item['job_id'] for item in day['items'] if item.get('job_id')}
    placeholders = ','.join('?' for _ in listed) or 'NULL'
    jobs = {r['id']: dict(r) for r in conn.execute(f"""
        SELECT j.id,j.state,j.site_id,j.site_address,j.warehouse_id,j.truck_id,j.driver_id,j.run_order,
               j.status,j.approval_status,j.schedule_live,j.scheduled_time,j.driver_arrived_at,
               r.departed_at,r.returned_at, EXISTS(SELECT 1 FROM bf_job_bins b WHERE b.job_id=j.id
               AND (b.delivered_at IS NOT NULL OR b.picked_up_at IS NOT NULL)) AS scanned
        FROM bf_jobs j LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=?
        WHERE j.scheduled_date=? OR (j.schedule_live=0 AND j.id IN ({placeholders}))
        ORDER BY j.truck_id,j.run_order,j.id""", (date, date, *listed))}
    live = [j for j in jobs.values() if j['schedule_live'] and j['approval_status']=='approved' and j['status']!='cancelled']
    pinned = set()
    shared = set()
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
                        result.append(Segment(owner, start, tuple(pending)))
                    start, pending = stop.place, []
                else:
                    pending.append((stop.slot, stop.place))
            if len(pending)>1:
                result.append(Segment(owner, start, tuple(pending)))
    return result, blocked


def nearest_stops(start, stops, key, labels):
    """Each choice compares the remaining stops from the last selected location."""
    current = start
    remaining = dict(stops)
    ordered = []
    if not (start.waypoint() if key else start.point):
        raise ValueError('Check the starting depot or fixed stop location before optimising this run.')
    for slot, place in stops:
        if not (place.waypoint() if key else place.point):
            raise ValueError(f'Location needed for {labels[slot]}. Check its address or geofence before optimising.')

    while remaining:
        places = list(dict.fromkeys(remaining.values()))
        if key:
            origin = current.waypoint()
            others = [p for p in places if p.waypoint() != origin]
            measured = roads.road_metres(key, origin, [p.waypoint() for p in others])
            distances = {p: 0 for p in places if p.waypoint() == origin}
            distances.update((others[i], metres) for i, metres in measured.items())
            missing = [labels[slot] for slot, p in remaining.items() if p not in distances]
            if missing:
                raise ValueError('Google could not measure the drive to ' + ', '.join(missing) +
                                 '. Check the site addresses or geofences and try again.')
        else:
            distances = {p: distance_m(*current.point, *p.point) for p in places}
        # Stable on equal distances, including multiple jobs at the same location.
        closest = min(remaining, key=lambda slot: distances[remaining[slot]])
        current = remaining.pop(closest)
        ordered.append(closest)
    return ordered


def propose(items, segments, api_key, blocked):
    ordered = items[:]
    labels = [item.get('title') or str(item['id']) for item in items]

    def calculate(segment):
        return nearest_stops(segment.start, segment.stops, api_key, labels)

    if len(segments) > 1 and api_key:
        with ThreadPoolExecutor(max_workers=4) as pool:
            orders = list(pool.map(calculate, segments))
    else:
        orders = [calculate(segment) for segment in segments]
    for segment, order in zip(segments, orders):
        for (slot, _), source in zip(segment.stops, order):
            ordered[slot] = items[source]

    moved = sum(a['id'] != b['id'] for a, b in zip(items, ordered))
    if moved:
        message = f'Optimised and saved. {moved} stops changed position.'
    elif segments:
        message = 'Route checked. Each next stop is already the nearest remaining stop.'
    else:
        message = 'No stops are available to reorder. Check appointments, driver progress and the number of stops per truck.'
    if segments:
        message += (' Used Google road distances for each leg.' if api_key else
                    ' Used geographic estimates for each leg. Connect Google Maps in Setup for driving distances.')
    if blocked:
        message += ' Closed runs and trucks with bookings outside this day view were kept in place.'
    return ordered, message
