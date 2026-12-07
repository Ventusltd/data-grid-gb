"""Views in ENGINE-1's catalogue shape, the per-site manifest with SHA-256 for every file, and a fail-closed verifier.

A view entry carries what Drone View's grid-engine.mjs catalogue() lists (id, title, state, how) plus its date, the kind
of date, source, licence and credit. Every view is additive and none is live.
"""
import datetime as dt
import hashlib
import json
import os
import re

from . import LABEL, SCHEMA

COPERNICUS_RE = re.compile(r'^Contains modified Copernicus Sentinel data \d{4}(-\d{4})?$')
VIEW_KEYS = ('id', 'title', 'state', 'how', 'kind', 'date', 'date_kind', 'source', 'licence', 'credit', 'live')
STATES = ('available', 'not found', 'failed', 'not built')
SENTINEL_KINDS = ('optical', 'change', 'radar', 'radar-water')


def copernicus_credit(*dates):
    years = sorted({d[:4] for d in dates if d})
    if not years:
        return None
    y = years[0] if len(years) == 1 else '%s-%s' % (years[0], years[-1])
    return 'Contains modified Copernicus Sentinel data %s' % y


def human_date(d):
    if not d:
        return 'date unknown'
    x = dt.date.fromisoformat(d[:10])
    return '%d %s %d' % (x.day, x.strftime('%b'), x.year)


def view(vid, kind, title, *, state='available', how='', date=None, date_kind='capture', source=None, licence=None,
         credit=None, files=(), newer_than_basemap=None, notes=(), extra=None):
    v = {'id': vid, 'title': title, 'state': state, 'how': how, 'kind': kind, 'date': date, 'date_kind': date_kind,
         'source': source, 'licence': licence, 'credit': credit, 'live': False, 'files': list(files),
         'newer_than_basemap': newer_than_basemap, 'notes': list(notes)}
    if extra:
        v.update(extra)
    return v


def newer_than(date, basemap_newest):
    """True or False only when both dates are known; None means it is never claimed either way."""
    if not date or not basemap_newest:
        return None
    return date[:10] > basemap_newest[:10]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def list_files(site_dir):
    out = []
    for root, _, files in os.walk(site_dir):
        for n in files:
            rel = os.path.relpath(os.path.join(root, n), site_dir).replace(os.sep, '/')
            if rel != 'manifest.json':
                out.append(rel)
    return sorted(out)


def write(site_dir, man):
    man['files'] = {rel: {'sha256': sha256_file(os.path.join(site_dir, rel)), 'bytes': os.path.getsize(os.path.join(site_dir, rel))}
                    for rel in list_files(site_dir)}
    p = os.path.join(site_dir, 'manifest.json')
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(man, f, indent=1, sort_keys=True, ensure_ascii=False)
        f.write('\n')
    return p


def verify(site_dir):
    """Problems found (an empty list means the site passes). Fails closed: a missing piece is a problem, never a skip."""
    p = os.path.join(site_dir, 'manifest.json')
    if not os.path.exists(p):
        return ['no manifest.json']
    try:
        with open(p, encoding='utf-8') as f:
            man = json.load(f)
    except ValueError as e:
        return ['manifest.json does not parse: %s' % e]
    probs = []
    if man.get('schema') != SCHEMA:
        probs.append('schema is %r, expected %r' % (man.get('schema'), SCHEMA))
    if man.get('not_live') is not True or 'not live' not in (man.get('label') or ''):
        probs.append('the manifest must say not_live: true and carry the label %r' % LABEL)
    files = man.get('files') or {}
    on_disk = set(list_files(site_dir))
    for rel in sorted(on_disk - set(files)):
        probs.append('file not in the manifest: %s' % rel)
    for rel, meta in sorted(files.items()):
        fp = os.path.join(site_dir, rel)
        if not os.path.exists(fp):
            probs.append('listed file missing: %s' % rel)
        elif sha256_file(fp) != meta.get('sha256') or os.path.getsize(fp) != meta.get('bytes'):
            probs.append('SHA-256 or size mismatch: %s' % rel)
        if rel.startswith('wayback/'):
            probs.append('Esri bytes must not be stored: %s' % rel)
    gen = (man.get('generated_utc') or '')[:10]
    newest = (man.get('basemap') or {}).get('newest_capture')
    views = man.get('views') or []
    if not views:
        probs.append('no views')
    seen = set()
    for v in views:
        for k in VIEW_KEYS:
            if k not in v:
                probs.append('view %s lacks %s' % (v.get('id'), k))
        if v.get('id') in seen:
            probs.append('duplicate view id %s' % v.get('id'))
        seen.add(v.get('id'))
        if v.get('live') is not False:
            probs.append('view %s is not marked live: false' % v.get('id'))
        if v.get('state') not in STATES:
            probs.append('view %s has state %r' % (v.get('id'), v.get('state')))
        if v.get('state') == 'available':
            if v.get('kind') in SENTINEL_KINDS and not COPERNICUS_RE.match(v.get('credit') or ''):
                probs.append('view %s lacks the line "Contains modified Copernicus Sentinel data <year>"' % v.get('id'))
            if v.get('date') and gen and v['date'][:10] > gen:
                probs.append('view %s is dated after the run' % v.get('id'))
            for rel in v.get('files') or []:
                if rel not in files:
                    probs.append('view %s names a file not in the manifest: %s' % (v.get('id'), rel))
        if v.get('newer_than_basemap') is True and not (newest and v.get('date') and v['date'][:10] > newest[:10]):
            probs.append('view %s claims newer than the basemap without a later capture date' % v.get('id'))
        if 'newer than the basemap' in (v.get('title') or '') and v.get('newer_than_basemap') is not True:
            probs.append('view %s says newer than the basemap in its title only' % v.get('id'))
    return probs
