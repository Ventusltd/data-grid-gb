"""Esri World Imagery Wayback: which archived versions changed inside the box, and when each picture was captured.

A Wayback release date is a PUBLISH date. The capture date comes from that release's metadata service. No Esri tile
is downloaded or stored (Esri's terms); the manifest keeps addresses, dates and providers only, so a viewer can show a
version with Esri's own attribution. The live basemap's capture dates come from World Imagery `identify`, the call
September's survey used (gridatlas run 34587056128).
"""
import datetime as dt
import json
import re

CONFIG_URL = 'https://s3-us-west-2.amazonaws.com/config.maptiles.arcgis.com/waybackconfig.json'
TILEMAP = 'https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tilemap/{r}/{z}/{y}/{x}'
WORLD_IMAGERY = 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer'
ATTRIBUTION = 'Esri World Imagery Wayback: Esri, Maxar, Earthstar Geographics, and the GIS User Community (provider per capture below)'
WALK_ZOOM = 16
SCALE_Z0 = 591657527.591555


def parse_date(v):
    """An ISO date from Esri's date shapes (epoch ms, YYYYMMDD number or text, ISO text); None when unknown."""
    if v is None or v == '':
        return None
    try:
        if isinstance(v, (int, float)):
            if v > 1e11 or v < -1e11:
                return dt.datetime.fromtimestamp(v / 1000.0, dt.timezone.utc).date().isoformat()
            if 19000101 <= v <= 21001231:
                s = '%08d' % int(v)
                return dt.date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
            return None
        s = str(v).strip()
        if re.fullmatch(r'\d{8}', s):
            return dt.date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
        if re.match(r'\d{4}-\d{2}-\d{2}', s):
            return dt.date.fromisoformat(s[:10]).isoformat()
        if re.fullmatch(r'-?\d{11,}', s):
            return parse_date(int(s))
    except (ValueError, OverflowError, OSError):
        return None
    return None


def releases(config):
    """Releases newest first: release number, publish date (from the title), tile template, metadata service."""
    out = []
    for k, v in config.items():
        m = re.search(r'(\d{4}-\d{2}-\d{2})', v.get('itemTitle', ''))
        out.append({'release': int(k), 'publish_date': m.group(1) if m else None, 'title': v.get('itemTitle'),
                    'tile_url': (v.get('itemURL') or '').replace('{level}', '{z}').replace('{row}', '{y}').replace('{col}', '{x}'),
                    'metadata_url': v.get('metadataLayerUrl')})
    out.sort(key=lambda r: (r['publish_date'] or '', r['release']), reverse=True)
    return out


def walk(get_tilemap, release_numbers, z, x, y):
    """Distinct-imagery releases for one tile, newest first. get_tilemap(r, z, x, y) -> tilemap JSON or None.

    tilemap answers 'data' (does a tile exist) and 'select' (the release that actually holds this tile's picture).
    The next release asked is the one just older than 'select', so the walk costs one request per distinct picture.
    """
    found, i, n = [], 0, len(release_numbers)
    while i < n:
        r = release_numbers[i]
        tm = get_tilemap(r, z, x, y)
        if not tm or not tm.get('data') or not tm['data'][0]:
            break
        sel = (tm.get('select') or [r])[0]
        if sel not in found:
            found.append(sel)
        i = release_numbers.index(sel) + 1 if sel in release_numbers else i + 1
    return found


def distinct_captures(rows):
    """One entry per distinct picture: rows (newest release first) grouped by the capture dates found in the box.

    Esri re-renders tiles and renames providers (DigitalGlobe to Maxar to Vantor) between releases, so tilemap reports
    a "local change" for the same picture. Releases whose capture dates at the box's sample points are the same are
    one picture; the newest release stands for it and the others are listed with it. Unknown dates are never merged.
    """
    out, index = [], {}
    for r in rows:
        dates = tuple(r.get('capture_dates') or ([r['capture_date']] if r.get('capture_date') else []))
        key = dates if dates else ('unknown', r['release'])
        if key in index:
            index[key]['same_capture_releases'].append({'release': r['release'], 'publish_date': r.get('publish_date'),
                                                        'provider': r.get('provider')})
        else:
            first = dict(r, same_capture_releases=[])
            index[key] = first
            out.append(first)
    return out


def capture_phrase(dates):
    """'captured 13 Jun 2025', or 'captured 13 May 2021 to 13 Jun 2025 (a mosaic)' when the box holds several."""
    from .manifest import human_date
    if not dates:
        return 'capture date not stated'
    if len(dates) == 1:
        return 'captured %s' % human_date(dates[0])
    return 'captured %s to %s (a mosaic)' % (human_date(dates[0]), human_date(dates[-1]))


def pick_attrs(a):
    keys = ('SRC_DATE2', 'SRC_DATE', 'NICE_DESC', 'SRC_DESC', 'NICE_NAME', 'SAMP_RES', 'SRC_RES', 'SRC_ACC', 'MinMapLevel', 'MaxMapLevel')
    return {k: a[k] for k in keys if k in a}


def capture_from_attrs(a):
    date = parse_date(a.get('SRC_DATE2')) or parse_date(a.get('SRC_DATE'))
    res = a.get('SAMP_RES', a.get('SRC_RES'))
    return {'capture_date': date, 'provider': a.get('NICE_DESC') or a.get('NICE_NAME'), 'source': a.get('SRC_DESC'),
            'resolution_m': res if isinstance(res, (int, float)) else None,
            'accuracy_m': a.get('SRC_ACC') if isinstance(a.get('SRC_ACC'), (int, float)) else None}


def metadata(client, metadata_url, lon, lat, z=WALK_ZOOM, layers_cache=None):
    """Capture date, provider and resolution at a point for one release (None fields when the service has none)."""
    cache = layers_cache if layers_cache is not None else {}
    if metadata_url not in cache:
        cache[metadata_url] = client.get_json(metadata_url, {'f': 'json'}).get('layers', [])
    layers = cache[metadata_url]
    scale = SCALE_Z0 / (2 ** z)

    def fits(L):
        lo, hi = L.get('maxScale') or 0, L.get('minScale') or 0
        return (hi == 0 or scale <= hi) and (lo == 0 or scale >= lo)
    order = [L for L in layers if fits(L)] + [L for L in layers if not fits(L)]
    geom = json.dumps({'x': lon, 'y': lat, 'spatialReference': {'wkid': 4326}})
    for L in order[:4]:
        q = client.get_json('%s/%d/query' % (metadata_url, L['id']),
                            {'f': 'json', 'where': '1=1', 'outFields': '*', 'geometry': geom, 'geometryType': 'esriGeometryPoint',
                             'inSR': 4326, 'spatialRel': 'esriSpatialRelIntersects', 'returnGeometry': 'false'})
        feats = q.get('features') or []
        if feats:
            a = feats[0].get('attributes', {})
            out = capture_from_attrs(a)
            out.update({'layer': L.get('name'), 'attributes': pick_attrs(a)})
            return out
    return {'capture_date': None, 'provider': None, 'source': None, 'resolution_m': None, 'accuracy_m': None,
            'layer': None, 'attributes': {}}


def identify_current(client, lon, lat, extent):
    """The live World Imagery basemap's capture records at a point (what Drone View's ground shows today)."""
    r = client.get_json(WORLD_IMAGERY + '/identify', {
        'f': 'json', 'geometry': '%s,%s' % (lon, lat), 'geometryType': 'esriGeometryPoint', 'sr': 4326,
        'mapExtent': ','.join(str(v) for v in extent), 'imageDisplay': '1200,1000,96', 'tolerance': 2,
        'returnGeometry': 'false', 'layers': 'all'})
    out = []
    for res in r.get('results') or []:
        a = res.get('attributes') or {}
        cap = capture_from_attrs(a)
        if cap['capture_date'] or cap['provider']:
            cap.update({'layer': res.get('layerName'), 'attributes': pick_attrs(a)})
            out.append(cap)
    return out
