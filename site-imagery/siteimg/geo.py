"""Boxes in British National Grid, conversions to WGS84, and web-mercator tile arithmetic."""
import math

from pyproj.transformer import TransformerGroup

BNG = 'EPSG:27700'
WGS84 = 'EPSG:4326'
WEB = 'EPSG:3857'
R_EARTH = 6378137.0
MARGIN_M = 250          # keep anchors this far inside the box edge

_to_wgs = None
_to_bng = None


_note = None


def _tf():
    """The best available operation each way (OSTN15 when its grid is present, e.g. with PROJ_NETWORK=ON; else Helmert)."""
    global _to_wgs, _to_bng, _note
    if _to_wgs is None:
        g1 = TransformerGroup(BNG, WGS84, always_xy=True)
        g2 = TransformerGroup(WGS84, BNG, always_xy=True)
        # the first operation whose test point comes out finite (a grid that cannot be fetched gives inf)
        _to_wgs = next(t for t in g1.transformers if all(math.isfinite(v) for v in t.transform(530000.0, 180000.0)))
        _to_bng = next(t for t in g2.transformers if all(math.isfinite(v) for v in t.transform(-0.1, 51.5)))
        _note = {'operation': _to_wgs.description,
                 'grid_operations_unavailable': [op.name for op in g1.unavailable_operations][:3]}
    return _to_wgs, _to_bng


def finite_transformer(src, dst, test_xy):
    """The best operation from src to dst whose test point comes out finite (an unfetchable grid gives inf)."""
    return next(t for t in TransformerGroup(src, dst, always_xy=True).transformers
                if all(math.isfinite(v) for v in t.transform(*test_xy)))


def transform_note():
    """Which BNG to WGS84 operation was used, and which better ones were unavailable."""
    _tf()
    return dict(_note)


def to_wgs84(e, n):
    t, _ = _tf()
    lon, lat = t.transform(e, n)
    return lon, lat


def to_bng(lon, lat):
    _, t = _tf()
    e, n = t.transform(lon, lat)
    return e, n


def site_box(site, size_m=5000):
    """The box: size_m square in BNG, aligned to 10 m.

    Centre rule (SAT-1 study, section 2): the REPD point is not the site. When the development's anchors (its REPD
    points and any supplied boundary corners) fit inside the box with MARGIN_M to spare, centre on their extent;
    otherwise centre on the primary REPD point and say so.
    """
    anchors = [dict(a) for a in site['anchors']]
    if not anchors:
        raise ValueError('site %s has no anchors' % site.get('id'))
    es = [a['easting'] for a in anchors]
    ns = [a['northing'] for a in anchors]
    span_e, span_n = max(es) - min(es), max(ns) - min(ns)
    if span_e <= size_m - 2 * MARGIN_M and span_n <= size_m - 2 * MARGIN_M:
        ce, cn = (max(es) + min(es)) / 2.0, (max(ns) + min(ns)) / 2.0
        rule = 'centre of the extent of the development anchors (REPD points and any supplied boundary)'
    else:
        p = anchors[0]
        ce, cn = p['easting'], p['northing']
        rule = 'primary REPD point: the development is wider than the box, so part of it is outside'
    ce, cn = round(ce / 10.0) * 10.0, round(cn / 10.0) * 10.0
    h = size_m / 2.0
    b = [ce - h, cn - h, ce + h, cn + h]
    corners = [to_wgs84(x, y) for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3]))]
    lons, lats = [c[0] for c in corners], [c[1] for c in corners]
    clon, clat = to_wgs84(ce, cn)
    for a in anchors:
        a['inside_box'] = b[0] <= a['easting'] <= b[2] and b[1] <= a['northing'] <= b[3]
    return {
        'crs': BNG, 'size_m': size_m, 'centre_e': ce, 'centre_n': cn,
        'centre_lon': round(clon, 7), 'centre_lat': round(clat, 7),
        'bounds_bng': b, 'bounds_wgs84': [min(lons), min(lats), max(lons), max(lats)],
        'polygon_wgs84': [[round(x, 7), round(y, 7)] for x, y in corners] + [[round(corners[0][0], 7), round(corners[0][1], 7)]],
        'centre_rule': rule, 'anchors': anchors, 'transform': transform_note(),
    }


def sample_points(box, inset=0.25):
    """Five points for local checks: the centre and the four quadrant centres, as (lon, lat)."""
    b = box['bounds_bng']
    w, h = b[2] - b[0], b[3] - b[1]
    pts = [(box['centre_e'], box['centre_n'])]
    for fx in (inset, 1 - inset):
        for fy in (inset, 1 - inset):
            pts.append((b[0] + fx * w, b[1] + fy * h))
    return [to_wgs84(e, n) for e, n in pts]


def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(max(min(lat, 85.0511), -85.0511))
    y = int((1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def tile_bounds_3857(x, y, z):
    """(minx, miny, maxx, maxy) of an XYZ tile in web-mercator metres."""
    span = 2 * math.pi * R_EARTH / (2 ** z)
    o = math.pi * R_EARTH
    return (x * span - o, o - (y + 1) * span, (x + 1) * span - o, o - y * span)


def tiles_for_bounds(bounds_wgs84, z):
    x0, y0 = lonlat_to_tile(bounds_wgs84[0], bounds_wgs84[3], z)
    x1, y1 = lonlat_to_tile(bounds_wgs84[2], bounds_wgs84[1], z)
    return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
