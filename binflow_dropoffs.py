"""Customer-delivered stock bookings, separate from truck collections."""
import re
import secrets
from datetime import date, datetime
from zoneinfo import ZoneInfo

from flask import abort, g, redirect, render_template, request, url_for
from binflow_warehouse_messages import WAREHOUSES

ZONES = {'QLD':'Australia/Brisbane', 'VIC':'Australia/Melbourne', 'NSW':'Australia/Sydney'}


BOOKINGS_WITH_RECEIPTS = """SELECT d.*,
    (SELECT COUNT(*) FROM bf_warehouse_receipts r WHERE r.booking_id=d.id) AS received_packages
    FROM bf_dropoffs d """


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bf_dropoffs (
        id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES bf_client_accounts(id),
        token TEXT NOT NULL, state TEXT NOT NULL, day TEXT NOT NULL, arrival TEXT NOT NULL,
        stock TEXT NOT NULL, contact TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Pending',
        created_at TEXT NOT NULL, reviewed_at TEXT, reviewed_by INTEGER REFERENCES users(id),
        UNIQUE(account_id,token))""")


def register_client(app,db,client_access,now):
    @app.route('/binflow/client/drop-offs',methods=['GET','POST'])
    @client_access
    def bf_client_dropoffs():
        if not g.client_site_approval:
            abort(403)
        aid=g.bf_client['id']
        values=request.form
        error=None
        if request.method=='POST':
            state=values.get('state','')
            day=values.get('day','')
            arrival=values.get('arrival','')
            stock=values.get('stock','').strip()
            contact=values.get('contact','').strip()
            token=values.get('token','')
            try:
                if state not in WAREHOUSES or not re.fullmatch(r'[0-9a-f]{32}',token):
                    raise ValueError('Choose a warehouse and refresh the form if necessary.')
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day) or date.fromisoformat(day)<datetime.now(ZoneInfo(ZONES[state])).date():
                    raise ValueError('Choose today or a future delivery date.')
                from binflow_calendar_limits import ensure_collection_day
                from binflow_stop_exceptions import ensure_day_open
                ensure_collection_day(day)
                ensure_day_open(db(),state,day)
                if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',arrival) or not 1<=len(stock)<=500 or not 1<=len(contact)<=180:
                    raise ValueError('Enter an arrival time, stock and quantity, and a delivery contact.')
                db().execute("""INSERT INTO bf_dropoffs(account_id,token,state,day,arrival,stock,contact,created_at)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_id,token) DO NOTHING""",
                    (aid,token,state,day,arrival,stock,contact,now()))
                db().commit()
                return redirect(url_for('bf_client_dropoffs'),303)
            except ValueError as exc:
                error=str(exc)
        rows=db().execute(BOOKINGS_WITH_RECEIPTS+'WHERE d.account_id=? ORDER BY d.id DESC',(aid,)).fetchall()
        return render_template('binflow/client_dropoffs.html',account=g.bf_client,warehouses=WAREHOUSES,
            rows=rows,error=error,token=secrets.token_hex(16)),400 if error else 200


def register_review(app,db,require,success,now):
    @app.post('/binflow/collection-requests/drop-offs/<int:rid>')
    @require('binflow_office')
    def bf_review_dropoff(rid):
        decision=request.form.get('decision')
        if decision not in ('Approved','Declined'):abort(400)
        db().execute('BEGIN IMMEDIATE')
        if decision=='Approved':
            booking=db().execute('SELECT state,day FROM bf_dropoffs WHERE id=?',(rid,)).fetchone()
            if not booking:abort(404)
            from binflow_stop_exceptions import ensure_day_open
            try:
                ensure_day_open(db(),booking['state'],booking['day'])
            except ValueError as exc:
                db().rollback()
                abort(409,str(exc))
        changed=db().execute("""UPDATE bf_dropoffs SET status=?,reviewed_at=?,reviewed_by=?
            WHERE id=? AND status='Pending'""",(decision,now(),g.user['id'],rid))
        if not changed.rowcount:
            db().rollback()
            abort(409,'This request has already been reviewed or is unavailable.')
        return success('Warehouse drop-off '+decision.lower()+'.','bf_collection_requests')
