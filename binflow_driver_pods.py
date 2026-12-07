"""Driver review of live PODs on one scheduled work date."""
import hashlib
import json

from flask import g

from binflow_handover import pod_weights_ready
from binflow_permissions import can_view_job, is_driver


def enabled(conn):
    return is_driver(conn, g.user) and not g.get('bf_demo_token') and not g.get('live_cycle')


def review(conn, run_date):
    """Resolve ownership from the published job or its claimed run, never the form."""
    if not enabled(conn):
        return None
    jobs = conn.execute("""
        SELECT j.id,j.code,j.site_id,j.client_name,j.site_name,j.site_address,j.scheduled_date,
            j.truck_id,j.driver_id,j.warehouse_id,j.state,j.status,j.schedule_live,j.approval_status,
            j.collected_at,j.pod_version,j.pod_signed_at,j.pod_signed_name,j.pod_client_id
        FROM bf_jobs j LEFT JOIN bf_runs r ON r.truck_id=j.truck_id AND r.run_date=j.scheduled_date
        WHERE j.scheduled_date=? AND COALESCE(j.driver_id,r.driver_id)=?
          AND j.schedule_live=1 AND j.approval_status='approved' AND j.status!='cancelled'
          AND j.pod_deleted_at IS NULL AND j.pod_archived_at IS NULL
        ORDER BY j.truck_id,j.run_order,j.id""", (run_date, g.user['id']))
    ready, waiting, signed = [], [], []
    for job in jobs:
        if not can_view_job(conn, g.user, job):
            continue
        if job['pod_signed_at']:
            signed.append(job)
            continue
        bins = [dict(i) for i in conn.execute("""
            SELECT id,bin_id,bin_code,size_name,direction,material_id,material_name,
                gross_g,tare_g,net_g,weighed_at FROM bf_job_bins WHERE job_id=?
            ORDER BY direction,bin_code""", (job['id'],))]
        if not job['collected_at']:
            reason = 'Awaiting handover'
        elif job['status'] != 'complete':
            reason = 'Awaiting warehouse receipt or weighing'
        elif not pod_weights_ready(conn, job):
            reason = 'Awaiting remaining run weights'
        elif any(i['direction']=='collect' and (not i['material_id'] or not i['material_name']) for i in bins):
            reason = 'Awaiting material classification'
        else:
            ready.append(dict(job=dict(job),bins=bins))
            continue
        waiting.append(dict(job=job,reason=reason))
    # Bind consent to this exact review, including bin quantities, materials and weights.
    version = hashlib.sha256(json.dumps([g.user['id'],run_date,ready],sort_keys=True).encode()).hexdigest()
    return dict(ready=ready,waiting=waiting,signed=signed,version=version)
