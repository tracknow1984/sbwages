"""Administrative close of collection work, independent of physical receipts and payroll."""
import json
from collections import defaultdict

from flask import abort, g, request

from binflow_approvals import allocation_history
from binflow_collections import STATES, dated
from binflow_qr import reopen_requests


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_manual_day_closures (
        state TEXT NOT NULL, work_date TEXT NOT NULL, closed_at TEXT NOT NULL,
        closed_by INTEGER NOT NULL REFERENCES users(id), actor TEXT NOT NULL,
        summary TEXT NOT NULL, PRIMARY KEY(state,work_date))""")
    for table, column in (('bf_rollout_loads','retained_on'), ('bf_unused_returns','retained_at'),
                          ('bf_workdays','route_closed_at')):
        if column not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')
            if table=='bf_workdays':
                conn.execute('DROP INDEX IF EXISTS bf_one_workday_truck')
                conn.execute('''CREATE UNIQUE INDEX bf_one_workday_truck ON bf_workdays(truck_id)
                    WHERE finished_at IS NULL AND truck_id IS NOT NULL AND route_closed_at IS NULL''')


def closure(conn, state, day):
    return conn.execute('SELECT * FROM bf_manual_day_closures WHERE state=? AND work_date=?',(state,day)).fetchone()


def jobs_on(conn,state,day):
    return conn.execute("""SELECT j.* FROM bf_jobs j WHERE j.state=? AND j.scheduled_date=?
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.client_id=j.pod_client_id)
        ORDER BY j.id""",(state,day)).fetchall()


def truck_stock(conn,state,day):
    # Use actual custody, then trace the existing warehouse load. A planned bin is never truck stock.
    return conn.execute("""WITH trucks AS (
        SELECT truck_id FROM bf_jobs WHERE state=:state AND scheduled_date=:day
        UNION SELECT truck_id FROM bf_workdays WHERE state=:state AND work_date=:day
        UNION SELECT l.truck_id FROM bf_rollout_loads l JOIN bf_locations w ON w.id=l.warehouse_id
              WHERE w.state=:state AND l.run_date=:day)
        SELECT b.id,b.code,b.truck_id,b.truck_load,s.name AS size,t.name AS truck,l.id AS load_id,
            COALESCE(l.warehouse_id,j.warehouse_id) AS depot,COALESCE(l.loaded_at,i.loaded_at) AS loaded_at,
            i.id AS item_id
        FROM bf_bins b JOIN trucks ON trucks.truck_id=b.truck_id JOIN bf_trucks t ON t.id=b.truck_id
        JOIN bf_sizes s ON s.id=b.size_id
        LEFT JOIN bf_rollout_loads l ON l.bin_id=b.id AND l.truck_id=b.truck_id
            AND l.delivered_at IS NULL AND l.returned_at IS NULL
        LEFT JOIN bf_job_bins i ON i.id=(SELECT MAX(k.id) FROM bf_job_bins k JOIN bf_jobs old ON old.id=k.job_id
            WHERE k.bin_id=b.id AND old.truck_id=b.truck_id AND old.state=:state
            AND k.direction='deliver' AND k.loaded_at IS NOT NULL AND k.delivered_at IS NULL)
        LEFT JOIN bf_jobs j ON j.id=i.job_id
        WHERE b.state=:state AND b.status='transit' AND b.location_id IS NULL
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.truck_id=b.truck_id)
        AND NOT EXISTS(SELECT 1 FROM bf_workdays d WHERE d.truck_id=b.truck_id AND d.work_date>:day)
        AND (l.id IS NULL OR l.run_date<=:day) AND (l.id IS NOT NULL OR j.id IS NULL OR j.scheduled_date<=:day)
        ORDER BY t.name,s.litres,b.code""",dict(state=state,day=day)).fetchall()


def finish_stop(conn,job,who,uid,stamp):
    """Preserve scanned movements and put only the unserved portion in cancellation review."""
    from binflow_stop_exceptions import copy_stop
    jid = job['id']
    items = conn.execute('SELECT * FROM bf_job_bins WHERE job_id=?',(jid,)).fetchall()
    done = [i for i in items if i['delivered_at'] or i['picked_up_at']]
    missed = [i for i in items if not (i['delivered_at'] or i['picked_up_at'])]
    slots = conn.execute('SELECT 1 FROM bf_rollout_slots WHERE job_id=? AND item_id IS NULL',(jid,)).fetchone()
    reason = 'State day closed by admin. Unserved work available for a new allocation.'
    if not done or missed or slots:
        cancelled = copy_stop(conn,job,job['scheduled_date'],uid,stamp,True) if done else jid
        if done:
            conn.execute('UPDATE bf_rollout_slots SET job_id=? WHERE job_id=? AND item_id IS NULL',(cancelled,jid))
        for item in missed:
            conn.execute('UPDATE bf_job_bins SET job_id=?,active=0 WHERE id=?',(cancelled,item['id']))
            if item['direction']=='collect':
                conn.execute("UPDATE bf_collection_requests SET job_id=? WHERE job_id=? AND bin_id=? AND status='scheduled'",
                             (cancelled,jid,item['bin_id']))
        conn.execute("UPDATE bf_jobs SET status='cancelled' WHERE id=?",(cancelled,))
        reopen_requests(conn,cancelled,who,stamp)
        conn.execute("""INSERT OR IGNORE INTO bf_stop_exceptions
            (job_id,original_id,reason,reported_at,reported_by) VALUES(?,?,?,?,?)""",(cancelled,jid,reason,stamp,who))
        allocation_history(conn,cancelled,'Unserved at state day close',who,uid,stamp,reason)
    if done:
        picked = [i for i in done if i['picked_up_at']]
        last = max((i['delivered_at'] or i['picked_up_at']) for i in done)
        conn.execute("""UPDATE bf_jobs SET status=?,collected_at=COALESCE(collected_at,?),
            completed_at=COALESCE(completed_at,?),confirmation=COALESCE(NULLIF(confirmation,''),'driver_scanned'),
            confirmation_note=CASE WHEN COALESCE(confirmation_note,'')='' THEN 'Closed against recorded bin movements.'
                ELSE confirmation_note END WHERE id=?""",
            ('collected' if picked else 'complete',last,None if picked else last,jid))
        conn.execute("UPDATE bf_job_bins SET active=0 WHERE job_id=? AND direction='deliver'",(jid,))
        allocation_history(conn,jid,'Recorded movements preserved at state day close',who,uid,stamp)
    return bool(done)


def close(conn,state,day,uid,who,stamp):
    # Caller holds BEGIN IMMEDIATE across the custody snapshot, docket changes and persistent lock.
    saved = closure(conn,state,day)
    if saved:
        return json.loads(saved['summary'])
    stock = truck_stock(conn,state,day)
    jobs = jobs_on(conn,state,day)
    for j in jobs:
        if j['status']=='scheduled':
            finish_stop(conn,j,who,uid,stamp)
    from binflow_acceptance import manifest
    for truck in {j['truck_id'] for j in jobs if j['truck_id'] and j['status']=='scheduled'}:
        conn.execute('''UPDATE bf_runs SET accepted_manifest=? WHERE truck_id=? AND run_date=?
                     AND accepted_at IS NOT NULL''',(manifest(conn,truck,day)[2],truck,day))
    for b in stock:
        if b['truck_load']!='empty' or not b['depot']:
            continue
        if b['load_id']:
            conn.execute('UPDATE bf_rollout_loads SET retained_on=? WHERE id=?',(day,b['load_id']))
        else:
            conn.execute('''INSERT INTO bf_rollout_loads(bin_id,truck_id,run_date,warehouse_id,loaded_at,retained_on)
                VALUES(?,?,?,?,?,?)''',(b['id'],b['truck_id'],day,b['depot'],b['loaded_at'],day))
        if b['item_id']:
            conn.execute('UPDATE bf_unused_returns SET retained_at=? WHERE item_id=? AND returned_at IS NULL',(stamp,b['item_id']))
            conn.execute('UPDATE bf_job_bins SET active=0 WHERE id=?',(b['item_id'],))
    conn.execute("""UPDATE bf_workdays SET route_closed_at=? WHERE state=? AND work_date=?
        AND NOT EXISTS(SELECT 1 FROM bf_live_cycle x WHERE x.driver_id=bf_workdays.user_id)""",(stamp,state,day))
    summary = snapshot(conn,state,day,stock)
    conn.execute('INSERT INTO bf_manual_day_closures VALUES(?,?,?,?,?,?)',
                 (state,day,stamp,uid,who,json.dumps(summary)))
    return summary


def snapshot(conn,state,day,stock=None):
    jobs = jobs_on(conn,state,day)
    stock = truck_stock(conn,state,day) if stock is None else stock
    inventory = defaultdict(list)
    for b in stock:
        label = 'Ready for rollout' if b['truck_load']=='empty' and b['depot'] else 'Full on truck' if b['truck_load']=='full' else 'Check load origin'
        inventory[(b['truck'],b['size'],label)].append(b['code'])
    return dict(total=len(jobs),open=sum(j['status']=='scheduled' for j in jobs),
                complete=sum(j['status']=='complete' for j in jobs),cancelled=sum(j['status']=='cancelled' for j in jobs),
                handling=sum(j['status'] in ('collected','received') for j in jobs),
                inventory=[dict(truck=k[0],size=k[1],label=k[2],codes=v) for k,v in inventory.items()])


def register(app,db,require,render,now,actor,event):
    from binflow_close_delivery import missed_rollouts, after_close, record_delivery
    @app.route('/binflow/collection-calendar/close-day',methods=['GET','POST'])
    @require('admin')
    def bf_manual_close_day():
        fields = request.form if request.method=='POST' else request.args
        state = fields.get('state','')
        try:
            day = dated(fields.get('date','')).isoformat()
        except ValueError:
            abort(400,'Choose a valid collection date.')
        if state not in STATES:
            abort(400,'Choose one operating state.')
        conn = db()
        if request.method=='POST':
            from flask import redirect,url_for
            if request.form.get('decision')=='delivery':
                from flask import flash
                conn.execute('BEGIN IMMEDIATE')
                try:
                    record_delivery(conn,state,day,request.form.get('job_id',type=int),request.form.get('codes',''),
                                    g.user['id'],actor(),now(),event)
                    conn.commit()
                    flash('Delivery recorded at the client site.','success')
                except ValueError as error:
                    conn.rollback()
                    flash(str(error),'error')
                return redirect(url_for('bf_manual_close_day',state=state,date=day),303)
            if request.form.get('decision')!='close':
                abort(400)
            conn.execute('BEGIN IMMEDIATE')
            close(conn,state,day,g.user['id'],actor(),now())
            conn.commit()
            return redirect(url_for('bf_manual_close_day',state=state,date=day),303)
        record = closure(conn,state,day)
        report = json.loads(record['summary']) if record else snapshot(conn,state,day)
        adjustments,balances=after_close(conn,state,day) if record else ([],[])
        return render('manual_close_day',missed=missed_rollouts(conn,state,day) if record else [],adjustments=adjustments,balances=balances,section='collection_calendar',state=state,day=day,record=record,report=report)
