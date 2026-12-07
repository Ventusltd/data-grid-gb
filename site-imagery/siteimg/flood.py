"""Environment Agency flood context for the box: flood zones (planning context) and an "as of" snapshot of warnings
and river levels.

Flood zones describe likelihood for planning; they are not an event. Warnings and levels change every 15 minutes or
so: the pipeline's copy is a snapshot with its own time and is never shown as live. A viewer that wants them live
reads the same public API in the browser and shows each reading's own time (live_sources below).
"""
import math

ZONES = 'https://environment.data.gov.uk/spatialdata/flood-map-for-planning-flood-zones/ogc/features/v1'
MONITOR = 'https://environment.data.gov.uk/flood-monitoring'
MAX_PAGES = 30
MAX_STATIONS = 12


def _licence(meta):
    if meta.get('license'):
        return str(meta['license'])
    for l in meta.get('links', []):
        if l.get('rel') == 'license':
            return l.get('title') or l.get('href')
    return None


def zones(client, bbox_wgs84, box_polygon_lonlat):
    """Flood-zone polygons clipped to the box, as GeoJSON in WGS84, with what the service says about itself."""
    from shapely.geometry import Polygon, mapping, shape
    box = Polygon(box_polygon_lonlat)
    cols = client.get_json(ZONES + '/collections', {'f': 'json'}).get('collections', [])
    feats, meta = [], {'collections': [], 'licence': None, 'pages': 0, 'truncated': False}
    for c in cols:
        cid = c.get('id')
        meta['collections'].append({'id': cid, 'title': c.get('title')})
        meta['licence'] = meta['licence'] or _licence(c)
        url = ZONES + '/collections/%s/items' % cid
        params = {'f': 'json', 'limit': 100, 'bbox': ','.join('%.6f' % v for v in bbox_wgs84)}
        pages = 0
        while url and pages < MAX_PAGES:
            pages += 1
            page = client.get_json(url, params)
            for f in page.get('features', []):
                try:
                    g = shape(f['geometry']).intersection(box)
                except Exception:
                    continue
                if g.is_empty:
                    continue
                g = g.simplify(0.00005, preserve_topology=True)
                props = {k: v for k, v in (f.get('properties') or {}).items() if isinstance(v, (str, int, float)) and len(str(v)) < 120}
                props['collection'] = cid
                feats.append({'type': 'Feature', 'properties': props, 'geometry': mapping(g)})
            nxt = [l for l in page.get('links', []) if l.get('rel') == 'next']
            url, params = (nxt[0]['href'], None) if nxt and page.get('features') else (None, None)
        meta['pages'] += pages
        meta['truncated'] = meta['truncated'] or bool(url)
    return {'type': 'FeatureCollection', 'features': feats}, meta


def _dist_km(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = 0.5 - math.cos((lat2 - lat1) * p) / 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * (1 - math.cos((lon2 - lon1) * p)) / 2
    return 12742 * math.asin(math.sqrt(a))


def snapshot(client, lat, lon, dist_km, now_utc):
    """Flood warnings in force and the latest river or tide levels near the box, as of now_utc. Not live."""
    q = {'lat': round(lat, 5), 'long': round(lon, 5), 'dist': dist_km}
    warns = client.get_json(MONITOR + '/id/floods', q).get('items', [])
    stations = client.get_json(MONITOR + '/id/stations', q).get('items', [])
    for s in stations:
        try:
            s['_km'] = _dist_km(lat, lon, float(s.get('lat')), float(s.get('long')))
        except (TypeError, ValueError):
            s['_km'] = None
    stations.sort(key=lambda s: (s['_km'] is None, s['_km'] or 0))
    out_st = []
    for s in stations[:MAX_STATIONS]:
        ref = s.get('stationReference') or s.get('notation')
        latest = []
        if ref:
            try:
                for r in client.get_json(MONITOR + '/id/stations/%s/readings' % ref, {'latest': ''}).get('items', []):
                    latest.append({'measure': str(r.get('measure', ''))[-80:], 'value': r.get('value'), 'time': r.get('dateTime')})
            except Exception as e:
                latest.append({'error': str(e)[:160]})
        out_st.append({'station': ref, 'label': s.get('label'), 'river': s.get('riverName'), 'lat': s.get('lat'),
                       'lon': s.get('long'), 'km_from_box_centre': round(s['_km'], 2) if s['_km'] is not None else None,
                       'latest': latest})
    return {
        'retrieved_utc': now_utc, 'live': False,
        'label': 'Environment Agency flood warnings and levels as of %s; not live' % now_utc,
        'warnings_in_force': [{'area': w.get('eaAreaName'), 'description': w.get('description'), 'severity': w.get('severity'),
                               'severity_level': w.get('severityLevel'), 'time_raised': w.get('timeRaised'),
                               'time_changed': w.get('timeMessageChanged'), 'flood_area_id': w.get('floodAreaID')} for w in warns],
        'stations': out_st,
        'live_sources': {
            'warnings': MONITOR + '/id/floods?lat={lat}&long={lon}&dist={km}',
            'stations': MONITOR + '/id/stations?lat={lat}&long={lon}&dist={km}',
            'latest_readings': MONITOR + '/id/stations/{station}/readings?latest',
            'rule': 'live only when read in the browser at view time, each value shown with its own dateTime',
        },
        'licence': 'Open Government Licence v3.0 (Environment Agency real-time flood-monitoring API)',
        'credit': 'Environment Agency flood and river level data from the real-time data API (Beta)',
    }
