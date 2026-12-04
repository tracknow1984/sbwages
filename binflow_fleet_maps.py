"""Google roadway tiles and street addresses for the authenticated fleet dashboard."""
import json
import math
import os
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from flask import Response, abort, jsonify, request
from binflow_arrivals import geocode_key
from binflow_road_routes import NoRedirect

TILE_HOST = 'https://tile.googleapis.com'
session_lock = threading.Lock()
sessions = {}


def fetch(url, payload=None, *, image=False):
    req = Request(url, data=json.dumps(payload).encode() if payload else None,
                  headers={'Content-Type': 'application/json'} if payload else {})
    with build_opener(NoRedirect).open(req, timeout=4) as response:
        body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise ValueError('Oversized response')
        if image:
            mime = response.headers.get_content_type()
            if mime not in ('image/png', 'image/jpeg', 'image/webp'):
                raise ValueError('Missing tile')
            return body, mime
    return json.loads(body)


def street_address(results):
    road = ''
    for item in results:
        if not isinstance(item, dict) or item.get('partial_match'):
            continue
        parts = {t for part in item.get('address_components', []) for t in part.get('types', [])}
        text = item.get('formatted_address')
        if 'route' not in parts or not isinstance(text, str):
            continue
        if 'street_number' in parts:
            return text[:400]
        if not road and 'route' in item.get('types', []):
            road = text[:400]
    return road


def _google_address(key, latitude, longitude):
    query = urlencode(dict(latlng=f'{latitude},{longitude}', key=key, language='en', region='au'))
    result = fetch('https://maps.googleapis.com/maps/api/geocode/json?' + query)
    if result.get('status') not in ('OK', 'ZERO_RESULTS'):
        raise ValueError('Geocoder unavailable')
    return street_address(result.get('results', []))


def google_address(key, latitude, longitude):
    if key:
        try:
            return _google_address(key, latitude, longitude)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return ''


def tile_session(key):
    if not key:
        return ''
    with session_lock:
        token, until = sessions.get(key, ('', 0))
        if time.time() < until:
            return token
        try:
            data = fetch(TILE_HOST + '/v1/createSession?' + urlencode({'key': key}),
                         dict(mapType='roadmap', language='en-AU', region='AU'))
            token = data['session']
            until = float(data['expiry']) - 60
        except (OSError, ValueError, KeyError, TypeError):
            token, until = '', time.time() + 120
        sessions.clear()
        sessions[key] = (token, until)
        return token


def register_fleet_maps(app, db, require):
    def credentials():
        key = os.getenv('BINFLOW_GOOGLE_MAP_TILES_API_KEY') or geocode_key(db())
        return key, tile_session(key)

    @app.get('/binflow/gps/google-map')
    @require('binflow_office')
    def bf_fleet_google_map():
        key, token = credentials()
        if 'zoom' not in request.args:
            return jsonify(available=bool(token))
        try:
            bounds = {k: float(request.args[k]) for k in ('north', 'south', 'east', 'west')}
            zoom = int(request.args['zoom'])
            if not 0 <= zoom <= 20 or not all(math.isfinite(v) and abs(v) <= (
                    90 if k in ('north', 'south') else 180) for k, v in bounds.items()):
                abort(400)
        except (KeyError, ValueError):
            abort(400)
        if not token:
            abort(503)
        query = urlencode(dict(session=token, key=key, zoom=zoom, **bounds))
        try:
            data = fetch(TILE_HOST + '/tile/v1/viewport?' + query)
            return jsonify(copyright=data.get('copyright', ''))
        except (OSError, ValueError, AttributeError):
            abort(503)

    @app.get('/binflow/gps/google-map/<int:z>/<int:x>/<int:y>')
    @require('binflow_office')
    def bf_fleet_google_tile(z, x, y):
        if z > 20 or max(x, y) >= 2 ** z:
            abort(404)
        key, token = credentials()
        if not token:
            abort(503)
        query = urlencode(dict(session=token, key=key))
        try:
            tile, mime = fetch(f'{TILE_HOST}/v1/2dtiles/{z}/{x}/{y}?' + query, image=True)
        except (OSError, ValueError):
            abort(503)
        return Response(tile, mimetype=mime)
