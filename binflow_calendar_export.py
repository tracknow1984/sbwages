"""Calendar downloads use the same authorised data as the HTML views."""
from calendar import monthrange
from datetime import timedelta
from io import BytesIO

from flask import send_file
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def bounds(chosen, view):
    if view == 'week':
        first = chosen - timedelta(days=chosen.weekday())
        return first, first + timedelta(days=6)
    return chosen.replace(day=1), chosen.replace(day=monthrange(chosen.year, chosen.month)[1])


def download(conn, data, *, days=None, hours=None, dropoffs=None, office=False):
    first, last = bounds(data['chosen'], data['view'])
    book = Workbook()
    sheet = book.active
    sheet.title = 'Collections'
    sheet.freeze_panes = 'C2'
    sheet.sheet_view.showGridLines = False
    headings = ['Date', 'State', 'Driver full name', 'Client / site', 'Reference', 'Status', 'Time', 'Activity']
    widths = [16, 11, 30, 54, 34, 26, 15, 28]
    if office:
        headings += ['Bins / stock']
        widths += [48]
    sheet.append(headings)
    row_number = 1
    for i, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
        header = sheet.cell(1, i)
        header.font = Font(bold=True, color='FFFFFF')
        header.fill = PatternFill('solid', fgColor='173650')
    sheet.row_dimensions[1].height = 24
    events = data.get('calendar_events', {})
    if office:
        from binflow_calendar_bins import add_stop_bins
        add_stop_bins(conn, [item for group in events.values() for event in group
                             for item in event['day']['calendar_stops'] if item.get('kind') != 'baling'])

    def row(state, driver, site, ref, status, time, activity, bins=''):
        nonlocal row_number
        row_number += 1
        values = [day, state, driver or 'Unassigned', site, ref, status, time, activity]
        if office:
            values.append(bins)
        for col, value in enumerate(values,1):
            cell = sheet.cell(row_number,col)
            if isinstance(value,str):
                cell.value = ILLEGAL_CHARACTERS_RE.sub('',value)
                cell.data_type = 's'
            else:
                cell.value = value
            if cell.column == 1:
                cell.number_format = 'dd mmm yyyy'
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            if cell.row % 2 == 0:
                cell.fill = PatternFill('solid', fgColor='EAF4F6')

    for offset in range((last-first).days+1):
        day = first + timedelta(days=offset)
        key = day.isoformat()
        for entry in (days or {}).get(key, {}).get('entries', []):
            row(entry['state'], entry['driver_name'], entry['site'], '', entry['status'].replace('_',' ').title(), '', 'Collection')
        for event in events.get(key, []):
            group, run = event['group'], event['day']
            for item in run['calendar_stops']:
                bins = '\n'.join(b['label']+' '+b['detail'] for b in item.get('bin_lines', []))
                row(group['state'], item.get('driver_name'), item.get('calendar_label') or item.get('title') or item.get('name') or item.get('code'),
                    item.get('calendar_reference') or item.get('code'),
                    (item.get('calendar_outcome') or run.get('saved_status') or 'Planned').capitalize(), item.get('time'),
                    'Bin roll out' if item.get('bin_rollout') else (item.get('kind') or 'Collection').capitalize(), bins)
            if run['baling'] and not any(i.get('kind')=='baling' for i in run['calendar_stops']):
                row(group['state'], group.get('driver_name'), 'Warehouse', '', 'Planned', '', 'Baling')
            for issue in run['exceptions']:
                row(group['state'], '', issue['profile'].get('name'), '', 'Needs arrangement', '', 'Collection')
        for event in data.get('events', {}).get(key, []):
            p = event['profile']
            row(p['state'], event.get('driver_name'), event.get('calendar_label') or p['name'],
                event.get('calendar_reference'), event['phase'], '', 'Collection')
        for h in (hours or {}).get(key, []):
            row(h['state'], '—', h['name'], '', h['label'], '', 'Warehouse hours')
        for d in (dropoffs or {}).get(key, []):
            count = d['received_packages'] if 'received_packages' in d.keys() else 0
            status = 'Approved' if not count else f"Approved · {count} {'package' if count == 1 else 'packages'} received"
            row(d['state'], '—', 'Customer drop-off', '', status, d['arrival'], 'Drop-off', d['stock'])
    sheet.auto_filter.ref = sheet.dimensions
    sheet.print_title_rows = '1:1'
    sheet.page_setup.orientation = 'landscape'
    output = BytesIO()
    book.save(output)
    output.seek(0)
    response = send_file(output, as_attachment=True,
        download_name=f"BinFlow-Collections-{data.get('selected') or 'National'}-{first}-{last}.xlsx",
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response.cache_control.no_store = True
    return response
