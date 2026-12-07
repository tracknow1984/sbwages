"""Read-only bin quantities for the office calendar and day forecast."""
import json
from collections import Counter, defaultdict


def stop_counts(conn, items):
    """Read booked work by docket and unallocated visits by site in a fixed number of queries."""
    items = list(items)
    job_ids = {i['job_id'] for i in items if i.get('job_id')}
    site_ids = {i['site_id'] for i in items if not i.get('job_id') and i.get('site_id')}
    jobs = defaultdict(lambda: {'deliver': Counter(), 'collect': Counter()})
    visits = defaultdict(Counter)
    cancelled = set()
    if job_ids:
        ids = json.dumps(sorted(job_ids))
        cancelled.update(r['id'] for r in conn.execute("""SELECT id FROM bf_jobs
            WHERE id IN (SELECT value FROM json_each(?)) AND (status='cancelled' OR approval_status='rejected')""", (ids,)))
        # Once scanned, a rollout slot points to its serial entry. Only unlinked slots
        # need adding to the serials, including on a partially scanned delivery.
        for r in conn.execute("""SELECT job_id,direction,size_name,COUNT(*) AS n FROM bf_job_bins
                WHERE job_id IN (SELECT value FROM json_each(?))
                AND (active=1 OR delivered_at IS NOT NULL OR picked_up_at IS NOT NULL)
                GROUP BY job_id,direction,size_name
            UNION ALL
            SELECT s.job_id,'deliver',z.name,COUNT(*) FROM bf_rollout_slots s
                JOIN bf_sizes z ON z.id=s.size_id JOIN bf_jobs j ON j.id=s.job_id
                WHERE s.job_id IN (SELECT value FROM json_each(?)) AND j.status='scheduled'
                AND s.item_id IS NULL GROUP BY s.job_id,z.name""", (ids,ids)):
            jobs[r['job_id']][r['direction']][r['size_name']] += r['n']
    if site_ids:
        for r in conn.execute("""SELECT r.location_id,z.name,r.quantity FROM bf_site_requirements r
                JOIN bf_sizes z ON z.id=r.size_id WHERE r.quantity>0
                AND r.location_id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(site_ids)),)):
            visits[r['location_id']][r['name']] += r['quantity']
    for item in items:
        jid = item.get('job_id')
        if jid in cancelled or item.get('status') == 'cancelled' or item.get('kind') == 'baling':
            yield item, None
        elif jid:
            yield item, jobs[jid]
        else:
            yield item, {'visit': visits[item.get('site_id')]}


def bin_lines(counts):
    lines = []
    for kind, label in (('deliver', 'Drop off'), ('collect', 'Collect'), ('visit', 'Estimated')):
        sizes = counts.get(kind)
        if not sizes:
            continue
        total = sum(sizes.values())
        detail = ' · '.join(f'{n} × {size}' for size,n in sorted(sizes.items(), key=lambda pair:(len(pair[0]),pair[0])))
        lines.append(dict(kind=kind, label=label, total=total, detail=detail))
    return lines


def add_stop_bins(conn, items):
    for item, counts in stop_counts(conn, items):
        if counts is not None:
            lines = bin_lines(counts)
            # Empty lists mask the original visit details in the expanded day.
            if lines:
                item['bin_lines'] = lines
