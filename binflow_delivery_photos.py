"""Optional drop-off photos are tied to the original stop and locked at POD sign-off."""
import hashlib
import io

from flask import abort, g, request, send_file
from binflow_permissions import is_office, is_driver
from prestart_media import photo_jpeg


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_delivery_photos (
        id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES bf_jobs(id) ON DELETE CASCADE,
        digest TEXT NOT NULL, jpeg BLOB NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL, UNIQUE(job_id,digest))""")


def photos(conn, jid):
    return conn.execute('SELECT id,created_at FROM bf_delivery_photos WHERE job_id=? ORDER BY id',(jid,)).fetchall()


def image(conn, jid, pid):
    row = conn.execute('SELECT jpeg FROM bf_delivery_photos WHERE job_id=? AND id=?',(jid,pid)).fetchone()
    if not row: abort(404)
    response = send_file(io.BytesIO(row['jpeg']),mimetype='image/jpeg')
    response.headers['Cache-Control']='private, no-store'
    return response


def eligible(conn, j):
    if j['status']=='cancelled' or j['approval_status']!='approved' or j['pod_signed_at'] or j['pod_deleted_at']:
        return False
    delivered = conn.execute("""SELECT 1 FROM bf_job_bins WHERE job_id=? AND direction='deliver'
        AND (delivered_at IS NOT NULL OR ?)""",(j['id'],bool(j['collected_at']))).fetchone()
    if delivered: return True
    # A one-bin stop advances immediately on scanning, so also allow photos during delivery.
    if not j['truck_id'] or j['status']!='scheduled': return False
    run=conn.execute('SELECT departed_at FROM bf_runs WHERE truck_id=? AND run_date=?',(j['truck_id'],j['scheduled_date'])).fetchone()
    if not run or not run['departed_at']: return False
    current=conn.execute("""SELECT id FROM bf_jobs WHERE truck_id=? AND scheduled_date=? AND schedule_live=1
        AND approval_status='approved' AND status='scheduled' ORDER BY run_order,id LIMIT 1""",
        (j['truck_id'],j['scheduled_date'])).fetchone()
    if not current or current['id']!=j['id']: return False
    simple=conn.execute('SELECT 1 FROM bf_workdays WHERE truck_id=? AND work_date=? AND flow_version=2',
                        (j['truck_id'],j['scheduled_date'])).fetchone()
    if simple and not j['driver_arrived_at']: return False
    return bool(conn.execute("""SELECT 1 FROM bf_job_bins WHERE job_id=? AND direction='deliver'
        UNION ALL SELECT 1 FROM bf_rollout_slots WHERE job_id=? LIMIT 1""",(j['id'],j['id'])).fetchone())


def uploader(conn,j):
    if is_office(g.user): return True
    if not is_driver(conn,g.user): return False
    if j['driver_id']: return j['driver_id']==g.user['id']
    return bool(conn.execute("""SELECT 1 FROM bf_runs WHERE truck_id=? AND run_date=? AND driver_id=?
        UNION ALL SELECT 1 FROM bf_workdays WHERE truck_id=? AND work_date=? AND user_id=? LIMIT 1""",
        (j['truck_id'],j['scheduled_date'],g.user['id'])*2).fetchone())


def register(app,db,access,render,job,success,failure,now):
    app.jinja_env.globals['delivery_photos'] = lambda jid: photos(db(),jid)
    app.jinja_env.globals['can_add_delivery_photos'] = lambda j: uploader(db(),j) and eligible(db(),j)

    @app.route('/binflow/pickups/<int:job_id>/delivery-photos',methods=['GET','POST'])
    @access
    def bf_delivery_photos(job_id):
        j = job(job_id)
        if request.method=='POST':
            try:
                if not uploader(db(),j): abort(403)
                if not eligible(db(),j): raise ValueError('This delivery is not open for photos.')
                images=[photo_jpeg(f) for k in ('camera','gallery') for f in request.files.getlist(k) if f.filename]
                if not images: raise ValueError('Take or choose a photo first.')
                db().execute('BEGIN IMMEDIATE')
                j=job(job_id)
                if not uploader(db(),j): abort(403)
                if not eligible(db(),j): raise ValueError('This delivery is not open for photos.')
                added=0
                for jpeg in images:
                    added+=db().execute("""INSERT OR IGNORE INTO bf_delivery_photos
                        (job_id,digest,jpeg,user_id,created_at) VALUES(?,?,?,?,?)""",
                        (job_id,hashlib.sha256(jpeg).hexdigest(),jpeg,g.user['id'],now())).rowcount
                if added:
                    db().execute('UPDATE bf_jobs SET pod_version=pod_version+1 WHERE id=?',(job_id,))
                return success('Drop-off photo saved to the POD.' if added else 'This photo is already on the POD.',
                               'bf_delivery_photos',job_id=job_id)
            except ValueError as error:
                return failure(error,'bf_delivery_photos',job_id=job_id)
        return render('delivery_photos',job=j,section='driver',driver_mode=not is_office(g.user))

    @app.get('/binflow/pickups/<int:job_id>/delivery-photos/<int:pid>.jpg')
    @access
    def bf_delivery_photo(job_id,pid):
        j=job(job_id)
        if j['pod_deleted_at']: abort(410)
        return image(db(),job_id,pid)
