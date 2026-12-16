"""Display names for scheduled stops, including previously saved calendar weeks."""
import re


def _records(conn, query, ids):
    ids = sorted({value for value in ids if value is not None})
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        params = ','.join('?' for _ in batch)
        for row in conn.execute(query + f' IN ({params})', batch):
            yield dict(row)


def _address_suburb(address, state):
    """Accept an Australian locality at the end of the recorded destination."""
    from binflow_route_calendar import geography
    if not address or not state:
        return ''
    address = re.sub(r'[,\s]+Australia\s*$', '', address, flags=re.I).strip(' ,')
    suffix = re.search(r'[,\s]+(?:' + re.escape(state) + r'(?:[,\s]+\d{4})?|\d{4})$', address, re.I)
    if suffix:
        address = address[:suffix.start()].rstrip(' ,')
    words = address.rsplit(',', 1)[-1].split()
    points = geography()['points']
    for i in range(len(words) if suffix else min(1, len(words))):
        name = ' '.join(words[i:])
        if state.upper() + '|' + name.casefold() in points:
            return name.title() if name.isupper() or name.islower() else name
    return ''


def _label(profile, job):
    site = (profile.get('customer_site') or job.get('site_name') or '').strip()
    account = (profile.get('account') or job.get('account') or job.get('client_name') or '').strip()
    group = (profile.get('group_name') or '').strip()
    if group and not re.fullmatch(r'tier\s*\d+', group, re.I) and group.casefold() != account.casefold():
        account = group
    if re.fullmatch(r'tier\s*\d+', account, re.I):
        account = ''
    company = account or site or 'Company not recorded'
    state = profile.get('state') or job.get('state')
    suburb = (profile.get('suburb') or '').strip()
    for address in (profile.get('address'), job.get('site_address'), job.get('location_address')):
        if suburb:
            break
        suburb = _address_suburb(address, state)
    # A tier customer's account can already include its branch, e.g. "Brand - Suburb".
    if suburb:
        company = re.sub(r'\s+[-–—]\s+' + re.escape(suburb) + r'$', '', company, flags=re.I)
    pieces = [company, suburb or 'Suburb not recorded']
    def normalized(value):
        return re.sub(r'[\W_]+', ' ', value.casefold()).strip()
    if site and normalized(site) not in {normalized(p) for p in (*pieces, ' '.join(pieces))}:
        pieces.append(site)
    return ' · '.join(pieces)


def stop_outcome(job):
    """Client work ends at handover. Warehouse processing and POD approval are separate."""
    if job['status']=='cancelled' or job['approval_status']=='rejected':
        return 'cancelled'
    if job['status'] in ('collected','received','complete'):
        return 'completed'
    return ''


def plan_items(plan):
    return (item for day in plan['days'] for item in day['items'])


def add_stop_labels(conn, items):
    """Decorate only the supplied client items. Do not write into scheduling records."""
    items = list(items)
    jobs = {row['id']: row for row in _records(conn, '''
        SELECT j.id,j.site_id,j.status,j.approval_status,j.code,j.client_name,j.site_name,j.site_address,j.state,
               c.name AS account,l.address AS location_address,
               trim(u.first_name||' '||u.last_name) AS driver_name,
               (EXISTS(SELECT 1 FROM bf_rollout_slots s WHERE s.job_id=j.id)
                AND NOT EXISTS(SELECT 1 FROM bf_job_bins i WHERE i.job_id=j.id AND i.direction='collect')) AS bin_rollout
        FROM bf_jobs j LEFT JOIN users u ON u.id=j.driver_id LEFT JOIN bf_locations l ON l.id=j.site_id
        LEFT JOIN bf_clients c ON c.id=l.client_id WHERE j.id''', (i.get('job_id') for i in items))}
    profile_query = '''
        SELECT p.id,p.location_id,p.customer_site,p.group_name,p.suburb,p.address,p.state,c.name AS account
        FROM bf_client_site_profiles p LEFT JOIN bf_locations l ON l.id=p.location_id
        LEFT JOIN bf_clients c ON c.id=l.client_id WHERE '''
    by_profile = {r['id']: r for r in _records(conn, profile_query + 'p.id', (i.get('profile_id') for i in items))}
    site_ids = {j['site_id'] for j in jobs.values()} | {i.get('site_id') for i in items}
    by_site = {r['location_id']: r for r in by_profile.values() if r['location_id']}
    by_site.update((r['location_id'], r) for r in _records(conn, profile_query + 'p.location_id', site_ids - by_site.keys()))
    for item in items:
        job = jobs.get(item.get('job_id'), {})
        profile = by_profile.get(item.get('profile_id')) or by_site.get(job.get('site_id') or item.get('site_id'), {})
        if item.get('kind')=='baling':
            continue
        if job:
            item['driver_name'] = job.get('driver_name') or 'Unassigned'
        else:
            item.setdefault('driver_name','Unassigned')
        if profile or job:
            item['calendar_label'] = _label(profile, job)
            if job:
                # A previously published week still contains the status from publication.
                item['calendar_outcome'] = stop_outcome(job)
                item['bin_rollout'] = bool(job['bin_rollout'])
                item['calendar_reference'] = job['code']
                if (item.get('title') or '').startswith('Empty-bin delivery · '):
                    item['calendar_reference'] = 'Empty-bin delivery · ' + job['code']
