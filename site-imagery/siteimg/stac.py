"""STAC search on free catalogues: Element 84 Earth Search (AWS open data) first, Microsoft Planetary Computer second.

No account is used anywhere. Planetary Computer assets need a short-lived anonymous SAS token, fetched from its public
token endpoint and never written to any record.
"""
import datetime as dt

EARTH_SEARCH = 'https://earth-search.aws.element84.com/v1'
PLANETARY = 'https://planetarycomputer.microsoft.com/api/stac/v1'
PC_TOKEN = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/'
S2_SOURCES = (
    (EARTH_SEARCH, 'sentinel-2-c1-l2a'),
    (EARTH_SEARCH, 'sentinel-2-l2a'),
    (PLANETARY, 'sentinel-2-l2a'),
)
ASSET_KEYS = {
    'red': ('red', 'B04', 'b04'), 'green': ('green', 'B03', 'b03'), 'blue': ('blue', 'B02', 'b02'),
    'nir': ('nir', 'B08', 'b08'), 'scl': ('scl', 'SCL'), 'visual': ('visual', 'TCI', 'tci'),
    'vv': ('vv', 'VV'), 'vh': ('vh', 'VH'),
}


def search(client, endpoint, collection, intersects, start, end, limit=100, max_items=300, query=None):
    """Items newest first. Follows 'next' links up to max_items."""
    body = {'collections': [collection], 'intersects': intersects,
            'datetime': '%s/%s' % (start, end), 'limit': limit,
            'sortby': [{'field': 'properties.datetime', 'direction': 'desc'}]}
    if query:
        body['query'] = query
    url, method, items, pages = endpoint + '/search', 'POST', [], 0
    while url and len(items) < max_items and pages < 10:
        pages += 1
        try:
            page = client.post_json(url, body) if method == 'POST' else client.get_json(url)
        except Exception as e:
            # a catalogue that refuses an extension (sortby, query) gets one plain retry; items are sorted here anyway
            if pages > 1 or method != 'POST' or not ('sortby' in body or 'query' in body) or ' 4' not in ' ' + str(e).split('->')[-1]:
                raise
            body = {k: v for k, v in body.items() if k not in ('sortby', 'query')}
            page = client.post_json(url, body)
        items.extend(page.get('features', []))
        nxt = [l for l in page.get('links', []) if l.get('rel') == 'next']
        if not nxt or not page.get('features'):
            break
        link = nxt[0]
        url, method = link.get('href'), link.get('method', 'GET').upper()
        if method == 'POST' and link.get('body'):
            body = dict(body, **link['body']) if link.get('merge') else link['body']
    for it in items:
        it.setdefault('collection', collection)
        it['_endpoint'] = endpoint
    items.sort(key=lambda f: f['properties'].get('datetime', ''), reverse=True)
    return items[:max_items]


def asset_key(item, kind):
    for k in ASSET_KEYS[kind]:
        if k in item.get('assets', {}):
            return k
    return None


def asset_href(item, kind):
    k = asset_key(item, kind)
    return item['assets'][k]['href'] if k else None


def pc_signed(client, href, collection, cache):
    """Append an anonymous Planetary Computer SAS token to a blob URL. The token is not recorded anywhere."""
    if not href.startswith('https://'):
        return href             # a local file (the offline fixture) needs no token
    if collection not in cache:
        cache[collection] = client.get_json(PC_TOKEN + collection)['token']
    return href + ('&' if '?' in href else '?') + cache[collection]


def reflectance_scale(item, kind):
    """(scale, offset) turning stored integers into surface reflectance.

    The asset's own raster:bands metadata wins. Otherwise: scale 1e-4, and offset -0.1 for processing baseline 04.00
    and later unless the catalogue says the offset is already applied.
    """
    k = asset_key(item, kind)
    bands = (item['assets'][k].get('raster:bands') or [{}]) if k else [{}]
    scale, offset = bands[0].get('scale'), bands[0].get('offset')
    if scale is not None:
        return float(scale), float(offset or 0.0)
    p = item.get('properties', {})
    base = str(p.get('s2:processing_baseline') or '0')
    applied = p.get('earthsearch:boa_offset_applied')
    try:
        late = float(base) >= 4.0
    except ValueError:
        late = False
    return 1e-4, (-0.1 if late and not applied else 0.0)


def footprint_cover(item, box_polygon_lonlat):
    """Share of the box inside the item's footprint (0..1), with shapely."""
    from shapely.geometry import Polygon, shape
    box = Polygon(box_polygon_lonlat)
    try:
        return shape(item['geometry']).intersection(box).area / box.area
    except Exception:
        return 0.0


def dedupe(items):
    """One item per acquisition and tile: Earth Search collection 1 first, then the older collection, then PC."""
    order = {('sentinel-2-c1-l2a', EARTH_SEARCH): 0, ('sentinel-2-l2a', EARTH_SEARCH): 1}
    best = {}
    for it in items:
        p = it['properties']
        key = (p.get('datetime', '')[:16], str(p.get('s2:mgrs_tile') or p.get('grid:code') or p.get('mgrs:grid_square') or it['id'][4:10]))
        rank = order.get((it.get('collection'), it.get('_endpoint')), 2)
        if key not in best or rank < best[key][0]:
            best[key] = (rank, it)
    out = [v[1] for v in best.values()]
    out.sort(key=lambda f: f['properties'].get('datetime', ''), reverse=True)
    return out


def iso_day(s):
    return s[:10]


def days_between(a, b):
    return (dt.date.fromisoformat(a[:10]) - dt.date.fromisoformat(b[:10])).days
