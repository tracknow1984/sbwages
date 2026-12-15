"""Match a physical warehouse scan to booked quantities inside the scan write lock."""
from binflow_acceptance import manifest


def _assign(conn, item_id, stock):
    conn.execute("""UPDATE bf_job_bins SET bin_id=?,bin_code=?,size_name=?,tare_g=?,active=1 WHERE id=?""",
                 (stock['id'],stock['code'],stock['size_name'],stock['tare_g'],item_id))


def _affected_runs(conn, jobs):
    # Only advance a signature that matched immediately before this serial-only change.
    runs = {}
    for job in jobs:
        if not job or not job['truck_id'] or not job['schedule_live'] or job['approval_status']!='approved':
            continue
        key = job['truck_id'], job['scheduled_date']
        if key in runs:
            continue
        run = conn.execute('SELECT * FROM bf_runs WHERE truck_id=? AND run_date=?',key).fetchone()
        if run and (run['departed_at'] or run['returned_at']):
            raise ValueError('This bin belongs to a run that has already left the warehouse.')
        runs[key] = bool(run and run['accepted_at'] and run['accepted_manifest']==manifest(conn,*key)[2])
    return runs


def substitute(conn, b, actor, stamp, event, job=None):
    """Use the outgoing reservation or a free equivalent to cover another booking.

    The caller has validated the physical empty, depot, state and remaining size.
    A quantity-based load (including preload) has no outgoing reservation.
    """
    other = conn.execute("""SELECT j.*,i.id AS item_id,i.direction,i.loaded_at,i.delivered_at,
            i.picked_up_at,i.returned_at AS item_returned_at,i.weighed_at
        FROM bf_job_bins i JOIN bf_jobs j ON j.id=i.job_id WHERE i.bin_id=? AND i.active=1""",
        (b['id'],)).fetchone()
    if not job and not other:
        return ''
    if other:
        from binflow_day_close import closure
        if (other['direction']!='deliver' or other['status']!='scheduled'
                or other['approval_status'] not in ('approved','pending')
                or other['warehouse_id']!=b['location_id'] or other['state']!=b['state']
                or any(other[k] for k in ('loaded_at','delivered_at','picked_up_at','item_returned_at',
                                         'weighed_at','pod_signed_at','pod_deleted_at'))
                or closure(conn,other['state'],other['scheduled_date'])
                or conn.execute('SELECT 1 FROM bf_live_cycle WHERE client_id=?',(other['pod_client_id'],)).fetchone()):
            raise ValueError('This label has a recorded movement or a closed allocation. Check with dispatch.')

    if job:
        old = conn.execute("""SELECT i.id AS item_id,s.*,z.name AS size_name FROM bf_job_bins i
            JOIN bf_bins s ON s.id=i.bin_id JOIN bf_sizes z ON z.id=s.size_id
            WHERE i.job_id=? AND i.direction='deliver' AND i.active=1 AND i.loaded_at IS NULL
              AND i.delivered_at IS NULL AND s.size_id=? AND s.location_id=? AND s.status='empty'
              AND s.state=? AND s.truck_id IS NULL ORDER BY s.archived,s.service_status!='in_service',i.id LIMIT 1""",
            (job['id'],b['size_id'],b['location_id'],b['state'])).fetchone()
        if not old:
            raise ValueError('No empty bins of that size remain to load for this stop.')
    else:
        old = None

    # Untouched future bookings need quantities, not exclusive empty serials.
    # Never convert a stop after actual movement; retain its existing swap safeguards.
    from binflow_rollout_stock import convertible, release_preselected
    release_other = False
    spare = old
    if other and (not spare or spare['archived'] or spare['service_status']!='in_service' or
                  conn.execute('SELECT 1 FROM bf_job_bins WHERE job_id=? AND bin_id=?',
                               (other['id'],spare['id'])).fetchone()):
        spare = conn.execute("""SELECT s.*,z.name AS size_name FROM bf_bins s JOIN bf_sizes z ON z.id=s.size_id
            WHERE s.location_id=? AND s.state=? AND s.size_id=? AND s.truck_id IS NULL
              AND s.status='empty' AND s.archived=0 AND s.service_status='in_service'
              AND NOT EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.bin_id=s.id AND (i.active=1 OR i.job_id=?))
            ORDER BY s.id LIMIT 1""", (b['location_id'],b['state'],b['size_id'],other['id'])).fetchone()
        if not spare:
            release_other = bool(convertible(conn,other))
            if not release_other:
                raise ValueError('No spare empty of this size remains here to cover the other booking. Contact dispatch.')

    runs = _affected_runs(conn,(job,other))
    if old:
        # Release only for the duration of this transaction. Never delete a booked line.
        conn.execute('UPDATE bf_job_bins SET active=0 WHERE id=?',(old['item_id'],))
    if release_other:
        count = release_preselected(conn,other,event)
        moved = f"{other['code']} · {count} untouched empty delivery reservations released; booked sizes retained."
    elif other:
        _assign(conn,other['item_id'],spare)
        moved = f"{other['code']} · {spare['code']} replaces {b['code']} · {spare['size_name']}"
        event(b['id'],'Empty bin reservation released',other['id'],notes=moved)
        event(spare['id'],'Replacement empty reserved',other['id'],notes=moved)
    if old:
        _assign(conn,old['item_id'],b)
        note = f"{job['code']} · {b['code']} replaces {old['code']} · {b['size_name']}"
        event(old['id'],'Empty bin reservation released',job['id'],notes=note)
    for (truck,day), accepted in runs.items():
        _, snapshot, version = manifest(conn,truck,day)
        if accepted:
            conn.execute('UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=?',(version,truck,day))
        notes = []
        if job and (job['truck_id'],job['scheduled_date'])==(truck,day):
            notes.append(note)
        if other and (other['truck_id'],other['scheduled_date'])==(truck,day):
            notes.append(moved)
        conn.execute("""INSERT INTO bf_run_acceptance_history(truck_id,run_date,action,user_id,actor,manifest,notes,created_at)
            VALUES(?,?,'Empty bin substituted',?,?,?,?,?)""",
            (truck,day,actor['id'],(actor['first_name']+' '+actor['last_name']).strip(),snapshot,' / '.join(notes),stamp))
    return note if old else ''
