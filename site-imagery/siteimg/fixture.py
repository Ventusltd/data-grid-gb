"""An offline fixture: synthetic scenes on disk and a fake client that answers like the real services.

It exercises the whole build (box, scene choice by box cloud, true colour, tiles, change, radar, Wayback walk and
metadata, basemap dates, flood zones and snapshot, manifest, verify) with no network. Pictures are synthetic: a
vegetated box, with a cleared rectangle in the newer scene and a radar-dark pond.
"""
import datetime as dt
import os

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin

from . import flood, pipeline, stac, wayback

NOW = dt.datetime(2026, 12, 7, 1, 0, 0, tzinfo=dt.timezone.utc)
UTM = 'EPSG:32630'
SITE = {
    'id': 'fixture-site', 'repd_ref': '999999', 'related_repd_refs': [], 'name': 'Fixture solar site', 'technology': 'solar',
    'capacity_mw': 50.0, 'status': 'Under Construction', 'planning_ref': 'FIXTURE', 'source': 'synthetic fixture',
    'anchors': [{'role': 'REPD 999999', 'easting': 492300.0, 'northing': 409800.0},
                {'role': 'boundary corner', 'easting': 494300.0, 'northing': 409800.0}],
}
SCENES = [  # id, date, scene cloud %, box cloud pattern, cleared rectangle?
    ('S2X_FIXTURE_20261201', '2026-12-01T11:10:00Z', 20.0, 'cloudy', True),
    ('S2X_FIXTURE_20261120', '2026-11-20T11:10:00Z', 55.0, 'clear', True),
    ('S2X_FIXTURE_20260815', '2026-08-15T11:10:00Z', 10.0, 'clear', False),
    ('S2X_FIXTURE_20251118', '2025-11-18T11:10:00Z', 5.0, 'clear', False),
]
RELEASES = {'30': '2026-11-20', '20': '2025-06-12', '10': '2023-03-01'}
CAPTURE = {'20': 1743638400000, '10': 1660521600000}       # 2025-04-03 and 2022-08-15 in epoch ms


def _extent_utm(box, pad=1000):
    t = Transformer.from_crs('EPSG:27700', UTM, always_xy=True)
    b = box['bounds_bng']
    xs, ys = zip(*[t.transform(x, y) for x in (b[0], b[2]) for y in (b[1], b[3])])
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def _write(path, arr, res, ext, dtype, nodata):
    h, w = arr.shape
    with rasterio.open(path, 'w', driver='GTiff', width=w, height=h, count=1, dtype=dtype, crs=UTM,
                       transform=from_origin(ext[0], ext[3], res, res), nodata=nodata, tiled=True, compress='deflate') as d:
        d.write(arr.astype(dtype), 1)
    return path


def make_scenes(folder, box):
    os.makedirs(folder, exist_ok=True)
    ext = _extent_utm(box)
    w10, h10 = int((ext[2] - ext[0]) / 10), int((ext[3] - ext[1]) / 10)
    yy, xx = np.mgrid[0:h10, 0:w10]
    cleared = (abs(xx - w10 / 2) < 60) & (abs(yy - h10 / 2) < 40)
    items = []
    for sid, when, scene_cloud, pattern, cut in SCENES:
        refl = {'red': np.full((h10, w10), 0.04), 'green': np.full((h10, w10), 0.07), 'blue': np.full((h10, w10), 0.03),
                'nir': np.full((h10, w10), 0.35)}
        if cut:
            refl['red'][cleared], refl['green'][cleared], refl['blue'][cleared], refl['nir'][cleared] = 0.18, 0.16, 0.14, 0.22
        assets = {}
        for k, v in refl.items():
            dn = np.round((v + 0.1) / 1e-4)
            assets[k] = {'href': _write(os.path.join(folder, '%s_%s.tif' % (sid, k)), dn, 10, ext, 'uint16', 0),
                         'raster:bands': [{'scale': 0.0001, 'offset': -0.1}]}
        scl = np.full((h10 // 2, w10 // 2), 4, dtype='uint8')      # 4 = vegetation
        if pattern == 'cloudy':
            scl[:, : int(w10 // 2 * 0.8)] = 9
        assets['scl'] = {'href': _write(os.path.join(folder, '%s_scl.tif' % sid), scl, 20, ext, 'uint8', 0)}
        items.append({'type': 'Feature', 'id': sid, 'collection': 'sentinel-2-c1-l2a',
                      'geometry': {'type': 'Polygon', 'coordinates': [_poly_lonlat(ext)]},
                      'properties': {'datetime': when, 'eo:cloud_cover': scene_cloud, 's2:mgrs_tile': '30UXE'}, 'assets': assets})
    vv = np.full((h10, w10), 0.05, dtype='float32')
    vv[(abs(xx - w10 / 3) < 25) & (abs(yy - h10 / 3) < 25)] = 0.004
    s1 = {'type': 'Feature', 'id': 'S1X_FIXTURE_20261203_rtc', 'collection': 'sentinel-1-rtc',
          'geometry': {'type': 'Polygon', 'coordinates': [_poly_lonlat(ext)]},
          'properties': {'datetime': '2026-12-03T06:13:52Z', 'sat:orbit_state': 'descending', 'sat:relative_orbit': 81, 'platform': 'sentinel-1d'},
          'assets': {'vv': {'href': _write(os.path.join(folder, 's1_vv.tif'), vv, 10, ext, 'float32', None)}}}
    return items, s1


def _poly_lonlat(ext):
    t = Transformer.from_crs(UTM, 'EPSG:4326', always_xy=True)
    pts = [t.transform(x, y) for x, y in ((ext[0], ext[1]), (ext[2], ext[1]), (ext[2], ext[3]), (ext[0], ext[3]))]
    return [list(p) for p in pts] + [list(pts[0])]


class FakeClient:
    """Answers the URLs the pipeline uses, from the fixture. Anything else is an error, as an unknown host would be."""
    def __init__(self, s2_items, s1_item, box):
        self.s2, self.s1, self.box, self.requests = s2_items, s1_item, box, []

    def _log(self, url):
        host = url.split('/')[2] if '://' in url else 'local'
        self.requests.append({'host': host, 'path': url[:120], 'status': 200, 'bytes': 0, 'attempt': 1, 't': '', 'method': 'GET'})

    def post_json(self, url, body):
        self._log(url)
        coll = body['collections'][0]
        start, end = body['datetime'].split('/')
        if url.startswith(stac.EARTH_SEARCH) and coll == 'sentinel-2-c1-l2a':
            feats = [dict(i) for i in self.s2 if start <= i['properties']['datetime'] <= end]
        elif url.startswith(stac.PLANETARY) and coll == 'sentinel-1-rtc':
            feats = [dict(self.s1)] if start <= self.s1['properties']['datetime'] <= end else []
        else:
            feats = []
        return {'type': 'FeatureCollection', 'features': feats, 'links': []}

    def get_json(self, url, params=None):
        self._log(url)
        if url == wayback.CONFIG_URL:
            return {r: {'itemTitle': 'World Imagery (Wayback %s)' % d, 'itemURL': 'https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/WMTS/1.0.0/default028mm/MapServer/tile/%s/{level}/{row}/{col}' % r,
                        'metadataLayerUrl': 'https://metadata.maptiles.arcgis.com/arcgis/rest/services/World_Imagery_Metadata_%s/MapServer' % r} for r, d in RELEASES.items()}
        if '/tilemap/' in url:
            r = url.split('/tilemap/')[1].split('/')[0]
            return {'data': [1], 'select': [20]} if r == '30' else {'data': [1]}
        if 'World_Imagery_Metadata_' in url:
            rel = url.split('World_Imagery_Metadata_')[1].split('/')[0]
            if url.endswith('/MapServer'):
                return {'layers': [{'id': 0, 'name': 'Metadata z16-17', 'minScale': 20000, 'maxScale': 4000},
                                   {'id': 1, 'name': 'Metadata z10-15', 'minScale': 600000, 'maxScale': 20000}]}
            return {'features': [{'attributes': {'SRC_DATE2': CAPTURE.get(rel, CAPTURE['20']), 'NICE_DESC': 'Maxar', 'SRC_DESC': 'WV02', 'SAMP_RES': 0.5, 'SRC_ACC': 5.0}}]}
        if url.startswith(wayback.WORLD_IMAGERY):
            return {'results': [{'layerName': 'Citations', 'attributes': {'SRC_DATE': '20250403', 'NICE_DESC': 'Maxar', 'SRC_RES': 0.5, 'SRC_ACC': 5}}]}
        if url == stac.PLANETARY + '/collections/sentinel-1-rtc':
            return {'id': 'sentinel-1-rtc', 'license': 'CC-BY-4.0'}
        if url.startswith(stac.PC_TOKEN):
            return {'token': 'st=fixture'}
        if url == flood.ZONES + '/collections':
            return {'collections': [{'id': 'flood_zones', 'title': 'Flood Zones', 'license': 'OGL-UK-3.0'}]}
        if url.startswith(flood.ZONES + '/collections/'):
            b = self.box['bounds_wgs84']
            ring = [[b[0] - 0.01, b[1] - 0.01], [(b[0] + b[2]) / 2, b[1] - 0.01], [(b[0] + b[2]) / 2, b[3] + 0.01], [b[0] - 0.01, b[3] + 0.01], [b[0] - 0.01, b[1] - 0.01]]
            return {'features': [{'type': 'Feature', 'properties': {'flood_zone': 'FZ3'}, 'geometry': {'type': 'Polygon', 'coordinates': [ring]}}], 'links': []}
        if url == flood.MONITOR + '/id/floods':
            return {'items': [{'eaAreaName': 'Fixture area', 'description': 'River Fixture', 'severity': 'Flood alert', 'severityLevel': 3,
                               'timeRaised': '2026-12-06T22:00:00', 'timeMessageChanged': '2026-12-06T22:00:00', 'floodAreaID': 'FIX01'}]}
        if url == flood.MONITOR + '/id/stations':
            return {'items': [{'stationReference': 'F0001', 'label': 'Fixture gauge', 'riverName': 'River Fixture',
                               'lat': self.box['centre_lat'] + 0.01, 'long': self.box['centre_lon']}]}
        if url.startswith(flood.MONITOR + '/id/stations/'):
            return {'items': [{'measure': 'F0001-level-stage-i-15_min-mASD', 'value': 1.234, 'dateTime': '2026-12-07T00:45:00Z'}]}
        raise RuntimeError('fixture has no answer for %s' % url)


def build(out_root, data_dir=None):
    box = pipeline.geo.site_box(SITE)
    s2_items, s1_item = make_scenes(data_dir or os.path.join(out_root, '_fixture-data'), box)
    for it in s2_items:
        it['_endpoint'] = stac.EARTH_SEARCH
    s1_item['_endpoint'] = stac.PLANETARY
    client = FakeClient(s2_items, s1_item, box)
    return pipeline.Site(SITE, out_root, client, pipeline.Options(zooms=(12, 13, 14)), now=NOW).build()
