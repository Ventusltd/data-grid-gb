"""python -m siteimg build | verify | index | fixture | deeplink"""
import argparse
import json
import os
import re
import sys

from . import manifest, pipeline


def load_sites(path, ids=None):
    doc = json.load(open(path, encoding='utf-8'))
    sites = doc['sites']
    if ids:
        want = [s for s in ids.split(',') if s]
        sites = [s for s in sites if s['id'] in want]
        missing = set(want) - {s['id'] for s in sites}
        if missing:
            raise SystemExit('unknown site ids: %s' % ', '.join(sorted(missing)))
    return sites


def cmd_build(a):
    from .net import Client
    os.environ.setdefault('PROJ_NETWORK', 'ON')
    zooms = () if a.zooms == 'none' else tuple(int(z) for z in a.zooms.split(','))
    opts = pipeline.Options(lookback_days=a.lookback_days, max_box_cloud=a.max_box_cloud, extra_scenes=a.extra_scenes, zooms=zooms)
    report = {'sites': {}}
    for s in load_sites(a.sites, a.ids):
        client = Client(interval_s=a.interval)
        man = pipeline.Site(s, a.out, client, opts).build()
        report['sites'][s['id']] = {'views': [(v['kind'], v['state'], v.get('date')) for v in man['views']],
                                    'errors': man['errors'], 'requests': man['requests']}
        print('%s: %s' % (s['id'], ', '.join('%s %s' % (v['kind'], v['state']) for v in man['views'])), flush=True)
    with open(os.path.join(a.out, 'run-report.json'), 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=1, sort_keys=True)
    pipeline.build_index(a.out)
    return 0


def site_dirs(root):
    return sorted(os.path.join(root, d) for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, 'manifest.json')))


def cmd_verify(a):
    dirs = site_dirs(a.out)
    if not dirs:
        print('verify: no site folders with a manifest under %s' % a.out)
        return 1
    bad = 0
    for d in dirs:
        probs = manifest.verify(d)
        bad += bool(probs)
        print('%s: %s' % (os.path.basename(d), 'ok' if not probs else '%d problems' % len(probs)))
        for p in probs:
            print('  - ' + p)
    print('verify: %d of %d sites pass' % (len(dirs) - bad, len(dirs)))
    return 1 if bad else 0


def cmd_index(a):
    idx = pipeline.build_index(a.out)
    print('index: %d sites' % len(idx['sites']))
    return 0


def cmd_fixture(a):
    from . import fixture
    man = fixture.build(a.out)
    print('fixture: %s' % ', '.join('%s %s' % (v['kind'], v['state']) for v in man['views']))
    pipeline.build_index(a.out)
    return 0


def cmd_deeplink(a):
    for s in load_sites(a.sites, a.ids):
        print('%s %s' % (s['id'], pipeline.deep_link(s)))
    return 0


def cmd_sites_from_pn(a):
    from . import topn
    doc = topn.build(a.priority, a.solar, a.partitions, a.source, a.limit)
    with open(a.out, 'w', encoding='utf-8') as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
        f.write('\n')
    print('sites-from-pn: %s' % json.dumps(doc['counts']))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog='siteimg')
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('build')
    b.add_argument('--sites', required=True)
    b.add_argument('--ids', default='')
    b.add_argument('--out', required=True)
    b.add_argument('--lookback-days', type=int, default=120)
    b.add_argument('--max-box-cloud', type=float, default=0.10)
    b.add_argument('--extra-scenes', type=int, default=2)
    b.add_argument('--interval', type=float, default=0.5)
    b.add_argument('--zooms', default='11,12,13,14', help="XYZ tile zooms, or 'none' (the box image alone, for national runs)")
    for n in ('verify', 'index', 'fixture'):
        sub.add_parser(n).add_argument('out')
    d = sub.add_parser('deeplink')
    d.add_argument('--sites', required=True)
    d.add_argument('--ids', default='')
    t = sub.add_parser('sites-from-pn', help='top REPD ids from Pipeline News files to a sites file')
    t.add_argument('--priority', required=True, help='prospecting/priority.csv')
    t.add_argument('--solar', required=True, help='solar1000/manifest.json')
    t.add_argument('--partitions', required=True, help='data/v9.1/projects folder')
    t.add_argument('--source', default='Pipeline News (globalgrid2050 uk_renewables_pipeline)')
    t.add_argument('--limit', type=int, default=2000)
    t.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    if a.cmd == 'build':
        if not re.fullmatch(r'none|(1[0-5],)*1[0-5]', a.zooms):
            raise SystemExit("zooms: 'none' or comma-separated levels 10-15")
        if a.ids and not re.fullmatch(r'[a-z0-9,-]+', a.ids):
            raise SystemExit('ids: lower-case ids and commas only')
        if not 0 < a.max_box_cloud <= 0.5 or not 7 <= a.lookback_days <= 365 or not 0 <= a.extra_scenes <= 4 or a.interval < 0.2:
            raise SystemExit('inputs out of range: max-box-cloud 0-0.5, lookback-days 7-365, extra-scenes 0-4, interval >= 0.2')
    return {'build': cmd_build, 'verify': cmd_verify, 'index': cmd_index, 'fixture': cmd_fixture, 'deeplink': cmd_deeplink, 'sites-from-pn': cmd_sites_from_pn}[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
