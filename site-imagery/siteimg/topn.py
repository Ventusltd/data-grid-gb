"""From Pipeline News to a sites file: the top 2000 REPD ids, one box per development.

"Top 2000" (SAT-1 study): Pipeline News V9.56's research-priority ranking (prospecting/priority.csv, 1,000 rows) then
its Solar-1000 (solar1000/manifest.json `ids`: the first 1,000 solar REPD ids by number, a selection, not a ranking).
Measured on V9.56: 2,000 ids, no overlap; 1,977 with a valid REPD point; 1,795 developments.

REPD rows of one development (Pipeline News `gg_development_id`, for example solar and its battery) share one box. An
id with no valid point gets no box and is listed under `unplaced` with the reason; it is never placed at 0,0.
Offshore wind is listed but skipped: a 5 x 5 km box of sea shows no construction at 10 m.
"""
import csv
import json
import os

SKIP_TECH = {'wind_offshore': 'offshore: a 5 x 5 km box of sea shows no construction at 10 m'}


def load_order(priority_csv, solar_manifest, limit=2000):
    with open(priority_csv, encoding='utf-8') as f:
        pri = [(r['project_id'].replace('REPD-', ''), 'research-priority rank %s' % r['rank']) for r in csv.DictReader(f)]
    with open(solar_manifest, encoding='utf-8') as f:
        sol = [(str(i), 'solar-1000 #%d (ascending REPD id)' % (n + 1)) for n, i in enumerate(json.load(f)['ids'])]
    seen, out = set(), []
    for rid, why in pri + sol:
        if rid not in seen:
            seen.add(rid)
            out.append((rid, why))
    return out[:limit]


def load_projects(partitions_dir):
    proj = {}
    for f in sorted(os.listdir(partitions_dir)):
        if f.endswith('.json'):
            with open(os.path.join(partitions_dir, f), encoding='utf-8') as fh:
                for p in json.load(fh)['projects']:
                    proj[str(p['repd_ref'])] = p
    return proj


def _point(p):
    if p and p.get('geometry_status') == 'valid' and p.get('easting') and p.get('northing'):
        return {'easting': float(p['easting']), 'northing': float(p['northing']), 'lat': p.get('latitude'), 'lon': p.get('longitude')}
    return None


def build(priority_csv, solar_manifest, partitions_dir, source_note, limit=2000):
    order, proj = load_order(priority_csv, solar_manifest, limit), load_projects(partitions_dir)
    sites, unplaced, skipped, by_dev = [], [], [], {}
    for rid, why in order:
        p = proj.get(rid)
        if p is None:
            unplaced.append({'repd_ref': rid, 'why_listed': why, 'reason': 'not in the Pipeline News partitions'})
            continue
        if p.get('technology') in SKIP_TECH:
            skipped.append({'repd_ref': rid, 'why_listed': why, 'reason': SKIP_TECH[p['technology']]})
            continue
        dev = p.get('gg_development_id') or ('repd-' + rid)
        if dev in by_dev:                       # a sibling already placed this development's box
            by_dev[dev]['also_listed'].append({'repd_ref': rid, 'why_listed': why})
            continue
        refs = [rid] + [str(r) for r in (p.get('development_repd_refs') or []) if str(r) != rid]
        anchors = []
        for r in refs:
            pt = _point(proj.get(r))
            if pt:
                anchors.append(dict(pt, role='REPD %s%s' % (r, ', primary point' if r == rid else ', same development')))
        if not anchors or anchors[0]['role'].split(',')[0] != 'REPD %s' % rid:
            unplaced.append({'repd_ref': rid, 'why_listed': why, 'reason': 'no valid REPD point (%s)' % p.get('geometry_status')})
            continue
        site = {'id': 'repd-' + rid, 'repd_ref': rid, 'related_repd_refs': refs[1:], 'name': p.get('name'),
                'technology': p.get('technology'), 'capacity_mw': p.get('capacity_mw') if p.get('capacity_known') else None,
                'status': '%s (%s)' % (p.get('status'), p.get('lifecycle')), 'planning_ref': p.get('planning_application_reference'),
                'country': p.get('country'), 'why_listed': why, 'source': source_note, 'anchors': anchors, 'also_listed': []}
        by_dev[dev] = site
        sites.append(site)
    return {'schema': 'data-grid-gb.site-imagery-sites.v1', 'source': source_note,
            'counts': {'ids': len(order), 'sites': len(sites), 'unplaced': len(unplaced), 'skipped': len(skipped),
                       'merged_into_a_development_box': sum(len(s['also_listed']) for s in sites)},
            'sites': sites, 'unplaced': unplaced, 'skipped': skipped}
