"""Address-based site fences and notifications for observed truck entries."""
import json
import os
import re
import smtplib
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import urlencode
from urllib.request import build_opener
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken
from binflow_road_routes import NoRedirect, address, api_key, cipher
from binflow_pods import send_smtp


def migrate(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS bf_geocode_config(
        id INTEGER PRIMARY KEY CHECK(id=1), key_cipher BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS bf_fence_settings(
        location_id INTEGER PRIMARY KEY REFERENCES bf_geofences(location_id) ON DELETE CASCADE,
        source_address TEXT NOT NULL, email_mode TEXT NOT NULL, email TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS bf_arrival_mail(
        event_id INTEGER PRIMARY KEY REFERENCES bf_geofence_events(id) ON DELETE CASCADE,
        recipient TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        next_try INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS bf_arrivals_day ON bf_geofence_events(inside,position_time);
    """)


def geocode_key(conn):
    key = os.environ.get('BINFLOW_GOOGLE_GEOCODING_API_KEY')
    if key: return key
    saved = conn.execute('SELECT key_cipher FROM bf_geocode_config WHERE id=1').fetchone()
    if saved:
        try: return cipher().decrypt(saved[0]).decode()
        except InvalidToken: return ''
    return api_key(conn)


def connect(conn, location, key):
    if os.environ.get('BINFLOW_GOOGLE_GEOCODING_API_KEY'):
        raise ValueError('The Google geocoding key is managed on the server.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{25,200}',key):
        raise ValueError('Enter a valid Google Maps server API key.')
    maps_point(conn,location,key)
    conn.execute("""INSERT INTO bf_geocode_config VALUES(1,?) ON CONFLICT(id)
        DO UPDATE SET key_cipher=excluded.key_cipher""",(cipher().encrypt(key.encode()),))


def site_address(conn,location):
    if not address(location): return ''
    profile = conn.execute('SELECT suburb,postcode FROM bf_client_site_profiles WHERE location_id=?',
                           (location['id'],)).fetchone()
    street = location['address'].strip()
    components = [street]
    if profile:
        for part in (profile['suburb'].strip(),profile['postcode'].strip()):
            if part and part.casefold() not in street.casefold(): components.append(part)
    return ', '.join([*components,location['state'],'Australia'])


def maps_point(conn, location, key=None):
    query = site_address(conn,location)
    if not query: raise ValueError('Save the full site street address before creating its geofence.')
    key = key or geocode_key(conn)
    if not key: raise ValueError('Open Google Maps connection below and save a key with Geocoding API enabled.')
    url = 'https://maps.googleapis.com/maps/api/geocode/json?' + urlencode(
        dict(address=query,components='country:AU',region='au',key=key))
    try:
        with build_opener(NoRedirect).open(url,timeout=7) as response:
            result = json.loads(response.read(250000))
    except (OSError,ValueError):
        raise ValueError('Google address lookup is unavailable. Try saving again.') from None
    if result.get('status') in ('REQUEST_DENIED','OVER_DAILY_LIMIT','OVER_QUERY_LIMIT'):
        raise ValueError('Check Geocoding API access, billing and quota for the Google Maps connection below.')
    matches = []
    for item in result.get('results',[]):
        geometry = item.get('geometry',{})
        parts = {t:c.get('short_name') for c in item.get('address_components',[]) for t in c.get('types',[])}
        if (item.get('partial_match') or parts.get('country')!='AU' or
                parts.get('administrative_area_level_1')!=location['state'] or
                geometry.get('location_type') not in ('ROOFTOP','RANGE_INTERPOLATED')): continue
        point = geometry.get('location',{})
        lat,lon = point.get('lat'),point.get('lng')
        if type(lat) in (float,int) and type(lon) in (float,int) and -90<=lat<=90 and -180<=lon<=180:
            matches.append((lat,lon))
    if len(set(matches))!=1:
        raise ValueError('Google could not pinpoint one street address in this state. Check the saved site address.')
    return matches[0]


def single_email(value):
    from app import valid_email
    value = (value or '').strip()
    return value if valid_email(value) and not any(c in value for c in ',;') else ''


def profile_email(conn, location_id):
    row = conn.execute("""SELECT p.contact_email,c.email FROM bf_locations l
        LEFT JOIN bf_client_site_profiles p ON p.location_id=l.id LEFT JOIN bf_clients c ON c.id=l.client_id
        WHERE l.id=?""",(location_id,)).fetchone()
    return (single_email(row['contact_email']) or single_email(row['email'])) if row else ''


def recipient(conn, location_id):
    pref = conn.execute('SELECT * FROM bf_fence_settings WHERE location_id=?',(location_id,)).fetchone()
    if pref and pref['email_mode']=='custom': return pref['email']
    if pref and pref['email_mode']=='profile': return profile_email(conn,location_id)
    return ''


def save(conn, location, form, stamp, who):
    from binflow_gps import distance_m
    lid = location['id']
    old = conn.execute('SELECT * FROM bf_geofences WHERE location_id=?',(lid,)).fetchone()
    pref = conn.execute('SELECT * FROM bf_fence_settings WHERE location_id=?',(lid,)).fetchone()
    try: radius = int(form.get('radius_m','50'))
    except ValueError: raise ValueError('Enter a whole number for the radius.') from None
    if not 25<=radius<=5000: raise ValueError('Choose a radius between 25 and 5,000 metres.')
    mode = form.get('email_mode',pref['email_mode'] if pref else 'off')
    email = single_email(form.get('email','')) if mode=='custom' else ''
    if mode not in ('off','custom','profile') or mode=='custom' and not email:
        raise ValueError('Enter one valid notification email address.')
    if mode=='profile' and not profile_email(conn,lid):
        raise ValueError('Add an email to the client profile or enter a notification email here.')
    source = site_address(conn,location)
    if form.get('latitude') or form.get('longitude'): # Existing coordinate forms remain compatible.
        try: lat,lon = float(form['latitude']),float(form['longitude'])
        except (ValueError,KeyError): raise ValueError('Enter valid coordinates.') from None
        if not -90<=lat<=90 or not -180<=lon<=180: raise ValueError('Enter valid coordinates.')
    elif old and (not pref or pref['source_address']==source):
        lat,lon = old['latitude'],old['longitude']
    else:
        lat,lon = maps_point(conn,location)
    conn.execute('BEGIN IMMEDIATE')
    current = conn.execute('SELECT id,address,state FROM bf_locations WHERE id=?',(lid,)).fetchone()
    latest = conn.execute('SELECT * FROM bf_geofences WHERE location_id=?',(lid,)).fetchone()
    latest_pref = conn.execute('SELECT * FROM bf_fence_settings WHERE location_id=?',(lid,)).fetchone()
    if not current or site_address(conn,current)!=source or latest!=old or latest_pref!=pref:
        raise ValueError('The site or geofence changed. Review it and save again.')
    conn.execute("""INSERT INTO bf_geofences VALUES(?,?,?,?,?,?) ON CONFLICT(location_id) DO UPDATE SET
        latitude=excluded.latitude,longitude=excluded.longitude,radius_m=excluded.radius_m,
        updated_at=excluded.updated_at,updated_by=excluded.updated_by""",(lid,lat,lon,radius,stamp,who))
    conn.execute("""INSERT INTO bf_fence_settings VALUES(?,?,?,?) ON CONFLICT(location_id) DO UPDATE SET
        source_address=excluded.source_address,email_mode=excluded.email_mode,email=excluded.email""",(lid,source,mode,email))
    if old and (old['radius_m']!=radius or distance_m(lat,lon,old['latitude'],old['longitude'])>0.01):
        conn.execute('DELETE FROM bf_geofence_observations WHERE location_id=?',(lid,))


def enqueue(conn, event_id, location_id):
    email = recipient(conn,location_id)
    if email:
        conn.execute("""INSERT OR IGNORE INTO bf_arrival_mail(event_id,recipient,status)
            VALUES(?,?,'queued')""",(event_id,email))


def recent(conn, day, state):
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo('Australia/Brisbane'))
    rows = conn.execute("""SELECT t.name,l.name AS site,e.position_time,m.status FROM bf_geofence_events e
        JOIN bf_trucks t ON t.id=e.truck_id JOIN bf_locations l ON l.id=e.location_id
        LEFT JOIN bf_arrival_mail m ON m.event_id=e.id WHERE e.inside=1 AND e.position_time>=?
        AND e.position_time<? AND (?='' OR l.state=?) ORDER BY e.position_time DESC,e.id DESC LIMIT 50""",
        (start.timestamp(),(start+timedelta(days=1)).timestamp(),state,state))
    labels={'sent':'Email sent','queued':'Email queued','sending':'Email processing',
            'failed':'Email failed','uncertain':'Check email delivery','cancelled':'Email cancelled'}
    return [dict(name=r['name'],site=r['site'],time=datetime.fromtimestamp(r['position_time'],start.tzinfo).strftime('%H:%M'),
                 mail=labels.get(r['status'],'')) for r in rows]


def send_due(conn, config):
    if not config['SMTP_HOST'] or not config['SMTP_FROM']: return
    epoch = int(time.time())
    conn.execute("UPDATE bf_arrival_mail SET status='uncertain' WHERE status='sending' AND next_try<?",(epoch,))
    conn.commit()
    for row in conn.execute("""SELECT m.*,e.position_time,e.location_id,l.name AS site,t.name AS truck
        FROM bf_arrival_mail m JOIN bf_geofence_events e ON e.id=m.event_id
        JOIN bf_locations l ON l.id=e.location_id JOIN bf_trucks t ON t.id=e.truck_id
        WHERE m.status='queued' AND m.next_try<=? ORDER BY m.event_id LIMIT 15""",(epoch,)).fetchall():
        conn.execute('BEGIN IMMEDIATE')
        allowed = recipient(conn,row['location_id'])==row['recipient']
        claimed=conn.execute("""UPDATE bf_arrival_mail SET status=?,attempts=attempts+1,next_try=?
            WHERE event_id=? AND status='queued' AND next_try<=?""",
            ('sending' if allowed else 'cancelled',epoch+300,row['event_id'],epoch)).rowcount
        conn.commit()
        if not (claimed and allowed): continue
        try:
            msg=EmailMessage()
            msg['From'],msg['To']=config['SMTP_FROM'],row['recipient']
            msg['Subject']='SB Empire · Truck arrival at '+row['site']
            msg['Message-ID']=f"<binflow-arrival-{row['event_id']}@{config['SMTP_FROM'].split('@')[-1]}>"
            when=datetime.fromtimestamp(row['position_time'],ZoneInfo('Australia/Brisbane')).strftime('%d %b %Y at %H:%M')
            msg.set_content(f"SB Empire truck {row['truck']} was detected inside the geofence at {row['site']} on {when} Brisbane time.")
            send_smtp(config,msg)
            status='sent'
        except (smtplib.SMTPServerDisconnected,TimeoutError):
            status='uncertain'
        except (smtplib.SMTPException,OSError,ValueError):
            status='queued' if row['attempts']<2 else 'failed'
        conn.execute('UPDATE bf_arrival_mail SET status=?,next_try=? WHERE event_id=? AND status=\'sending\'',
                     (status,epoch+300,row['event_id']))
        conn.commit()
