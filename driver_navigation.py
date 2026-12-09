"""Return destinations for driver screens. Only read-only page URLs enter the tab trail."""
import hashlib

from flask import g, request, url_for

from binflow_permissions import current_workspace

# Exclude login, resume redirects, QR tokens, uploads, download URLs and action endpoints.
PAGES = {
    'employee_dashboard', 'employee_details_menu', 'employee_details', 'employee_documents',
    'employee_timesheet', 'employee_payslips', 'employee_hit_me', 'history', 'employee_induction',
    'employee_leave_history', 'employee_leave', 'employee_prestart', 'employee_prestart_detail',
    'bf_workday', 'bf_run', 'bf_driver_calendar', 'bf_driver_preload', 'bf_daily_pods',
    'bf_driver_pods', 'bf_job', 'bf_pod', 'bf_load_list', 'bf_delivery_photos',
    'bf_receipts', 'bf_receipt_new', 'bf_receipt_detail',
    'bf_phone_weigh', 'bf_bin_weigh', 'bf_warehouse', 'bf_bales', 'bf_bale_new', 'bf_bale',
    'bf_bale_transfer', 'bf_bale_transfer_new', 'bf_warehouse_messages',
}
FILTERS = ('date', 'week', 'day', 'state', 'view', 'review', 'stop', 'period', 'job',
           'sign', 'preview', 'page', 'month', 'year', 'warehouse', 'message')


def driver_navigation(csrf):
    endpoint = request.endpoint
    warehouse = current_workspace(g.user) == 'warehouse'
    demo = bool(g.get('bf_demo_token'))
    root = endpoint == 'employee_dashboard'
    page = ''
    if not demo and request.method == 'GET' and endpoint in PAGES:
        args = {k:request.args[k] for k in FILTERS if k in request.args and len(request.args[k])<=64}
        if endpoint == 'bf_workday':
            # Without summary=1 an open shift redirects straight back to the scanner.
            args.pop('review', None)
            args['summary'] = 1
        page = url_for(endpoint, **{**args, **(request.view_args or {})})

    parent = url_for('employee_dashboard')
    if endpoint in ('employee_details','employee_documents','employee_payslips','history',
                    'employee_induction','employee_leave_history'):
        parent = url_for('employee_details_menu')
    elif endpoint == 'employee_leave':
        parent = url_for('employee_leave_history')
    elif endpoint == 'employee_prestart_detail':
        parent = url_for('employee_prestart')
    elif endpoint == 'bf_run' and request.args.get('review') in ('bins','skip'):
        parent = url_for('bf_run',truck_id=request.view_args['truck_id'],date=request.args.get('date'))
    elif endpoint == 'bf_load_list':
        parent = url_for('bf_run',truck_id=request.view_args['truck_id'],date=request.args.get('date'))
    elif endpoint == 'bf_run':
        parent = url_for('bf_workday',summary=1)
    elif endpoint in ('bf_receipt_label', 'bf_receipt_weigh'):
        parent = url_for('bf_receipt_detail', rid=request.view_args['rid'])
    elif endpoint in ('bf_receipt_new', 'bf_receipt_detail'):
        parent = url_for('bf_receipts')
    elif endpoint == 'bf_pod':
        parent = url_for('bf_job',job_id=request.view_args['job_id'])
    elif endpoint == 'bf_job':
        parent = url_for('bf_daily_pods')
    elif endpoint in ('bf_driver_preload','bf_driver_pods','bf_delivery_photos','bf_qr_driver','bf_daily_pods'):
        parent = url_for('bf_workday')
    elif demo:
        parent = url_for('bf_demo_cycle') if endpoint=='bf_workday' else url_for('bf_workday',summary=1)

    scope = hashlib.sha256(f"{g.user['id']}:{current_workspace(g.user)}:{csrf}:{demo}".encode()).hexdigest()[:24]
    return dict(scope=scope, page=page, parent=parent, root=root, warehouse=warehouse and not demo)
