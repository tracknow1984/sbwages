"""Server-side Google road routes using the current saved street addresses."""
import base64
import hashlib
import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, request


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS bf_road_routing (
        id INTEGER PRIMARY KEY CHECK(id=1),key_cipher BLOB,updated_at TEXT NOT NULL,updated_by TEXT NOT NULL)''')


def cipher():
    key = hashlib.sha256(('binflow:road-routing:v1:'+str(current_app.config['SECRET_KEY'])).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


ROUTES_KEY_ENV = ('BINFLOW_GOOGLE_ROUTES_API_KEY', 'GOOGLE_ROUTES_API_KEY', 'GOOGLE_MAPS_API_KEY')


def saved_key(row):
    if row and row[0]:
        try:
            return cipher().decrypt(row[0]).decode()
        except InvalidToken:
            pass
    return ''


def geocoding_credential(conn):
    return os.environ.get('BINFLOW_GOOGLE_GEOCODING_API_KEY') or saved_key(
        conn.execute('SELECT key_cipher FROM bf_geocode_config WHERE id=1').fetchone())


def api_key(conn):
    for name in ROUTES_KEY_ENV:
        if os.environ.get(name):
            return os.environ[name]
    return saved_key(conn.execute('SELECT key_cipher FROM bf_road_routing WHERE id=1').fetchone()) or geocoding_credential(conn)


def address(location):
    raw = (location['address'] or '').strip()
    # Do not route from a suburb placeholder or the missing SA depot.
    if not raw or not re.search(r'\d', raw) or re.search(r'\b(pending|unconfirmed|to confirm|tba|tbc)\b',raw,re.I):
        return None
    return ', '.join((raw,location['state'],'Australia'))


def maps_link(origin, destination):
    if not origin or not destination:
        return None
    return 'https://www.google.com/maps/dir/?'+urlencode(dict(api=1,origin=origin,destination=destination,travelmode='driving'))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(key, method, payload, fields):
    req = Request('https://routes.googleapis.com/'+method, data=json.dumps(payload).encode(), method='POST',
                  headers={'Content-Type':'application/json','X-Goog-Api-Key':key,'X-Goog-FieldMask':fields})
    try:
        with build_opener(NoRedirect).open(req, timeout=6) as response:
            body = response.read(1024*1024+1)
        if len(body)>1024*1024:
            raise ValueError('Road service response was too large.')
        return json.loads(body)
    except HTTPError as error:
        if error.code == 429:
            raise ValueError('Google Routes quota reached. Check the project quota or try again later.') from None
        if error.code in (400,401,403):
            # Only present known reasons. Google's raw error may contain credential details.
            messages = {
                'API_KEY_INVALID': 'Google rejected this API key. Check the key in Google Cloud.',
                'SERVICE_DISABLED': 'Enable Routes API in the Google Cloud project for this key.',
                'BILLING_DISABLED': 'Enable billing on the Google Cloud project for this key.',
                'API_KEY_SERVICE_BLOCKED': 'Allow Routes API in this key’s API restrictions in Google Cloud.',
                'API_KEY_HTTP_REFERRER_BLOCKED': 'Use a server key for BinFlow. Google rejected the website-restricted key.',
                'API_KEY_IP_ADDRESS_BLOCKED': 'Google rejected the server IP. Check this key’s IP restrictions in Google Cloud.',
            }
            try:
                details = json.loads(error.read(32768)).get('error', {}).get('details', [])
            except (OSError, ValueError, TypeError, AttributeError):
                details = []
            for detail in details if isinstance(details, list) else ():
                if isinstance(detail, dict) and detail.get('reason') in messages:
                    raise ValueError(messages[detail['reason']]) from None
            raise ValueError('Google Routes connection needs checking in Setup (key, API access or billing).') from None
        raise ValueError('Road routing is temporarily unavailable. Try again shortly.') from None
    except (URLError,OSError,TimeoutError,json.JSONDecodeError):
        raise ValueError('Road routing could not be reached. Try again shortly.') from None


def measures(row):
    try:
        metres=float(row.get('distanceMeters',0))
        seconds=float(row.get('duration','0s').removesuffix('s'))
        if not all(math.isfinite(x) and x>=0 for x in (metres,seconds)):
            return None
        return dict(distance_km=round(metres/1000,1),drive_minutes=math.ceil(seconds/60))
    except (ValueError,TypeError,AttributeError):
        return None


def matrix_elements(key, origin, destinations):
    payload=dict(origins=[dict(waypoint=origin)],
                 destinations=[dict(waypoint=waypoint) for waypoint in destinations],
                 travelMode='DRIVE',routingPreference='TRAFFIC_UNAWARE',regionCode='AU')
    rows=call(key,'distanceMatrix/v2:computeRouteMatrix',payload,
              'originIndex,destinationIndex,status,condition,distanceMeters,duration')
    result={}
    if not isinstance(rows,list):
        raise ValueError('Road routing returned an unexpected response.')
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('status', {}), dict):
            continue
        index=row.get('destinationIndex',0)
        if (row.get('originIndex',0)!=0 or type(index) is not int or not 0<=index<len(destinations)
                or row.get('status',{}).get('code',0)!=0 or row.get('condition')!='ROUTE_EXISTS'):
            continue
        result[index] = row
    return result


def matrix(key, origin, destinations):
    rows = matrix_elements(key, {'address': origin}, [{'address': a} for a in destinations])
    return {i: value for i, row in rows.items() if (value := measures(row)) is not None}


def distances(conn, warehouse, sites):
    key=api_key(conn)
    origin=address(warehouse) if warehouse else None
    if not warehouse:
        return {},'Select a starting depot from Setup.',bool(key)
    if not origin:
        return {},'Depot street address pending in Setup.',bool(key)
    if not key:
        return {},'Connect Google road distances in Setup for address-to-address kilometres. Approximate distances below use suburb centres.',False
    eligible=[(s['id'],address(s)) for s in sites if address(s)]
    if len(eligible)>196:
        return {},'Too many sites for one road-distance lookup; narrow the state client list.',True
    batches=[eligible[i:i+49] for i in range(0,len(eligible),49)]
    def batch(items):
        try:
            values=matrix(key,origin,[a for _,a in items])
            return {items[i][0]:v for i,v in values.items()},''
        except ValueError as error:
            return {},str(error)
    result={};issues=[]
    # No client data or Google route response is written to an external cache.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for values,error in pool.map(batch,batches):
            result.update(values)
            if error:issues.append(error)
    message=issues[0] if issues else ('Some sites need a complete street address or a routable address.' if len(result)!=len(sites) else '')
    return result,message,True


def road_metres(key, origin, destinations):
    """Compare all candidates from one origin, keeping metre precision across batches."""
    result = {}
    for offset in range(0, len(destinations), 49):
        batch = destinations[offset:offset + 49]
        for index, row in matrix_elements(key, origin, batch).items():
            # Protobuf can omit a zero scalar for a zero-length route.
            metres = row.get('distanceMeters', 0 if row.get('duration') == '0s' else None)
            if type(metres) is int and metres >= 0:
                result[offset + index] = metres
    return result


def round_trip(key, origin, stops):
    if not origin or not stops or not all(stops):
        return None
    # Each request can have 25 intermediate stops. Continue from the previous
    # endpoint so a long run makes just one final return to the depot.
    # Saved geofences can supply precise waypoints instead of a street address.
    points = [p if isinstance(p, dict) else dict(address=p) for p in (origin, *stops, origin)]
    metres = seconds = 0
    try:
        for start in range(0,len(points)-1,26):
            segment = points[start:start+27]
            result = call(key,'directions/v2:computeRoutes',dict(origin=segment[0],
                destination=segment[-1],intermediates=segment[1:-1],
                travelMode='DRIVE',routingPreference='TRAFFIC_UNAWARE',regionCode='AU'),
                'routes.distanceMeters,routes.duration')
            if not result.get('routes'):
                return None
            route = result['routes'][0]
            metres += float(route.get('distanceMeters',0))
            seconds += float(route.get('duration','0s').removesuffix('s'))
        return measures(dict(distanceMeters=metres,duration=f'{seconds}s'))
    except (ValueError,TypeError,KeyError):
        return None


def check_optimisation(key):
    from binflow_day_optimise import Place, nearest_stops
    # Exercise the same comparisons as the calendar without using customer bookings.
    depot = Place('Parramatta Town Hall, Parramatta NSW, Australia')
    stops = [(0, Place('Sydney Olympic Park Station, Sydney Olympic Park NSW, Australia')),
             (1, Place('Strathfield Station, Strathfield NSW, Australia'))]
    nearest_stops(depot, stops, key, ['Sydney Olympic Park Station', 'Strathfield Station'])


def register(app,db,require,render,success,failure,now,actor):
    @app.route('/binflow/setup/road-distances',methods=['GET','POST'])
    @require('binflow_office')
    def bf_road_settings():
        if request.method=='POST':
            try:
                if request.form.get('action') == 'test_optimisation':
                    key = api_key(db())
                    if not key:
                        raise ValueError('Save a Google Maps server key here to test route optimisation.')
                    check_optimisation(key)
                    return success('Google road distances verified for the two-stop Sydney test route.', 'bf_road_settings')
                if any(os.environ.get(n) for n in ROUTES_KEY_ENV):
                    raise ValueError('Road routing is configured on the server; update that connection through your administrator.')
                key=request.form.get('api_key','').strip()
                if not re.fullmatch(r'[A-Za-z0-9_-]{25,200}',key):
                    raise ValueError('Enter a Google Maps API key with Routes API enabled.')
                check_optimisation(key)
                with db():
                    db().execute('''INSERT INTO bf_road_routing VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET
                        key_cipher=excluded.key_cipher,updated_at=excluded.updated_at,updated_by=excluded.updated_by''',
                                 (cipher().encrypt(key.encode()),now(),actor()))
                return success('Google road distances and route optimisation connected. Select Optimise on a calendar day to order its stops.','bf_road_settings')
            except ValueError as error:
                return failure(error,'bf_road_settings')
        return render('road_settings',section='setup',connected=bool(api_key(db())),
                      environment_key=any(os.environ.get(n) for n in ROUTES_KEY_ENV))
