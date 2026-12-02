"""Record an office-confirmed rollout delivery from stock retained at day close."""
import re
from collections import defaultdict

from binflow_approvals import allocation_history
from binflow_stop_exceptions import copy_stop

EVENT = 'Empty delivery confirmed by office after day close'


def missed_rollouts(conn,state,day):
    return conn.execute("""SELECT j.*,t.name AS truck_name FROM bf_jobs j JOIN bf_trucks t ON t.id=j.truck_id
        JOIN bf_stop_exceptions e ON e.job_id=j.id WHERE j.state=? AND j.scheduled_date=?
        AND j.status='cancelled' AND j.approval_status='approved' AND e.replacement_id IS NULL
        AND e.decision IN ('approved','pending')
        AND EXISTS(SELECT 1 FROM bf_rollout_slots s WHERE s.job_id=j.id AND s.item_id IS NULL)
        AND NOT EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id)
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=j.pod_client_id OR x.truck_id=j.truck_id)
        ORDER BY j.site_name,j.id""",(state,day)).fetchall()


def after_close(conn,state,day):
    adjustments = conn.execute("""SELECT e.job_id,j.code,j.site_name,t.name AS truck,b.code AS bin_code,
            s.name AS size,e.created_at,e.actor FROM bf_events e JOIN bf_jobs j ON j.id=e.job_id
            JOIN bf_trucks t ON t.id=e.from_truck JOIN bf_bins b ON b.id=e.bin_id JOIN bf_sizes s ON s.id=b.size_id
            WHERE j.state=? AND j.scheduled_date=? AND e.event=? ORDER BY j.id,b.code""",(state,day,EVENT)).fetchall()
    balances = conn.execute("""SELECT t.name AS truck,s.name AS size,COUNT(*) AS qty FROM bf_rollout_loads l
        JOIN bf_bins b ON b.id=l.bin_id AND b.truck_id=l.truck_id JOIN bf_trucks t ON t.id=l.truck_id
        JOIN bf_sizes s ON s.id=b.size_id WHERE b.state=? AND l.retained_on=? AND b.truck_load='empty'
        AND b.status='transit' AND l.delivered_at IS NULL AND l.returned_at IS NULL
        GROUP BY t.id,s.id ORDER BY t.name,s.litres""",(state,day)).fetchall()
    return adjustments,balances


def record_delivery(conn,state,day,job_id,raw,uid,who,stamp,event):
    # The caller holds the write lock for validation, stock movement, exception split and audit.
    from binflow_day_close import closure
    if not closure(conn,state,day):
        raise ValueError('Select a day that has been closed by admin.')
    codes = re.split(r'[\s,]+',raw.strip().upper()) if raw.strip() else []
    if not 1<=len(codes)<=200 or len(set(codes))!=len(codes) or any(not re.fullmatch(r'BF[0-9]{6,}',c) for c in codes):
        raise ValueError('Enter each BF bin ID once, separated by commas or spaces.')
    candidates = {j['id']:j for j in missed_rollouts(conn,state,day)}
    job = candidates.get(job_id)
    if not job:
        already={r['bin_code'] for r in after_close(conn,state,day)[0] if r['job_id']==job_id}
        if set(codes)<=already:
            return job_id
        raise ValueError('This stop has changed. Select a cancelled rollout with outstanding bins.')
    slots=defaultdict(list)
    for row in conn.execute('SELECT * FROM bf_rollout_slots WHERE job_id=? AND item_id IS NULL ORDER BY id DESC',(job_id,)):
        slots[row['size_id']].append(row['id'])
    moves=[]
    for code in codes:
        stock=conn.execute("""SELECT b.*,s.name AS size,l.id AS load_id,l.loaded_at FROM bf_bins b
            JOIN bf_rollout_loads l ON l.bin_id=b.id AND l.truck_id=b.truck_id JOIN bf_sizes s ON s.id=b.size_id
            WHERE b.code=? AND b.state=? AND b.truck_id=? AND b.location_id IS NULL AND b.truck_load='empty'
            AND b.status='transit' AND b.archived=0 AND l.retained_on=? AND l.warehouse_id=?
            AND l.delivered_at IS NULL AND l.returned_at IS NULL AND NOT EXISTS(
                SELECT 1 FROM bf_job_bins i WHERE i.bin_id=b.id AND i.active=1)""",
            (code,state,job['truck_id'],day,job['warehouse_id'])).fetchone()
        if not stock:
            raise ValueError(f'{code} is no longer available on this truck from this closeout. Check its movement history.')
        if not slots[stock['size_id']]:
            raise ValueError(f'{code} exceeds the outstanding {stock["size"]} quantity on this docket.')
        moves.append((stock,slots[stock['size_id']].pop()))
    note=f'Office confirmed delivery on {day} from {job["truck_name"]} to {job["site_name"]}. Time shown is the office entry time.'
    for b,slot_id in moves:
        item=conn.execute("""INSERT INTO bf_job_bins(job_id,bin_id,direction,bin_code,size_name,tare_g,active,loaded_at,delivered_at)
            VALUES(?,?,'deliver',?,?,?,0,?,?)""",(job_id,b['id'],b['code'],b['size'],b['tare_g'],b['loaded_at'],stamp)).lastrowid
        conn.execute('UPDATE bf_rollout_slots SET item_id=? WHERE id=?',(item,slot_id))
        conn.execute('UPDATE bf_rollout_loads SET delivered_at=? WHERE id=?',(stamp,b['load_id']))
        conn.execute("UPDATE bf_bins SET truck_id=NULL,truck_load=NULL,status='at_client',location_id=? WHERE id=?",(job['site_id'],b['id']))
        event(b['id'],EVENT,job_id,target=job['site_id'],from_truck=job['truck_id'],notes=note)
    outstanding=sum(map(len,slots.values()))
    if outstanding:
        remainder=copy_stop(conn,job,day,uid,stamp,cancelled=True)
        conn.execute('UPDATE bf_rollout_slots SET job_id=? WHERE job_id=? AND item_id IS NULL',(remainder,job_id))
        conn.execute('UPDATE bf_stop_exceptions SET job_id=? WHERE job_id=?',(remainder,job_id))
        allocation_history(conn,remainder,'Undelivered rollout balance',who,uid,stamp,f'{outstanding} outstanding from {job["code"]}.')
    else:
        conn.execute("""UPDATE bf_stop_exceptions SET decision='approved',reviewed_at=?,reviewed_by=?
            WHERE job_id=? AND decision='pending'""",(stamp,who,job_id))
    conn.execute("""UPDATE bf_jobs SET status='complete',collected_at=?,completed_at=?,collected_by=?,
        confirmation='Office-confirmed delivery',confirmation_note=? WHERE id=?""",(stamp,stamp,who,note,job_id))
    allocation_history(conn,job_id,EVENT,who,uid,stamp,note+' '+', '.join(codes))
    from binflow_acceptance import manifest
    conn.execute('UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=? AND accepted_at IS NOT NULL',
                 (manifest(conn,job['truck_id'],day)[2],job['truck_id'],day))
    return job_id
