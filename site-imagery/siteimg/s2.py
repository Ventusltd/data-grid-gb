"""Sentinel-2 L2A: choose scenes by cloud INSIDE the box, true colour, and a simple NDVI change picture.

The rules are the estate's own (globalgrid2050@7731836d solar-design-studio site-world imagery/index.json): the scene
classification layer (SCL) classes 3, 8, 9 and 10 are cloud or its shadow, 0 and 1 are no data; true colour is
B04, B03, B02 over 0..0.25 reflectance with gamma 1/1.6. September's survey chose by whole-scene cloud and so offered
cloudy pictures of Little Crow (gridatlas run 34607304357); here only the box counts.
"""
import numpy as np
from rasterio.enums import Resampling

from . import raster, stac

SCL_CLOUD = (3, 8, 9, 10)
SCL_NODATA = (0, 1)
RES_M = 10
SCL_RES_M = 20
CHANGE_MIN = 0.1        # |dNDVI| below this is drawn transparent ("no notable change")
CHANGE_STRONG = 0.2     # counted as a strong change in the statistics


def box_cloud(scl, valid):
    """(cloud share of the box's valid cells, no-data share of the whole box) from an SCL array on the box grid."""
    scl = np.where(valid, scl, 0)
    nod = np.isin(scl, SCL_NODATA) | ~valid
    total = scl.size
    good = total - int(nod.sum())
    cloud = int(np.isin(scl, SCL_CLOUD).sum())
    return (cloud / good if good else 1.0), int(nod.sum()) / total


def select(candidates, measure, max_cloud=0.10, max_nodata=0.02, max_checks=12):
    """Walk candidates newest first; measure(item) -> (cloud, nodata). Returns (chosen or None, checks)."""
    checks = []
    for it in candidates[:max_checks]:
        try:
            cloud, nod = measure(it)
            row = {'id': it['id'], 'datetime': it['properties'].get('datetime'), 'collection': it.get('collection'),
                   'scene_cloud_pct': it['properties'].get('eo:cloud_cover'), 'box_cloud': round(cloud, 4),
                   'box_nodata': round(nod, 4)}
        except Exception as e:      # one unreadable scene is recorded and passed over
            checks.append({'id': it['id'], 'datetime': it['properties'].get('datetime'), 'error': str(e)[:200]})
            continue
        row['clear'] = cloud <= max_cloud and nod <= max_nodata
        checks.append(row)
        if row['clear']:
            return it, checks
    return None, checks


def reflectance(item, kind, box, href_of):
    arr, valid = raster.read_to_grid(href_of(item, kind), box, RES_M, Resampling.bilinear, bands=[1])
    scale, offset = stac.reflectance_scale(item, kind)
    return arr[0] * scale + offset, valid


def scl_on_grid(item, box, href_of, res=SCL_RES_M):
    arr, valid = raster.read_to_grid(href_of(item, 'scl'), box, res, Resampling.nearest, bands=[1])
    return np.nan_to_num(arr[0], nan=0).astype('uint8'), valid


def true_colour(r, g, b, valid):
    """RGBA uint8: reflectance 0..0.25 to 0..255 with gamma 1/1.6; alpha 0 where there is no data."""
    rgb = np.stack([r, g, b])
    rgb = np.clip(np.nan_to_num(rgb, nan=0.0) / 0.25, 0, 1) ** (1 / 1.6)
    out = np.zeros((4,) + r.shape, dtype='uint8')
    out[:3] = np.round(rgb * 255).astype('uint8')
    ok = valid & np.isfinite(r) & np.isfinite(g) & np.isfinite(b)
    out[3] = np.where(ok, 255, 0)
    out[:3][:, ~ok] = 0
    return out


def ndvi(red, nir):
    with np.errstate(invalid='ignore', divide='ignore'):
        v = (nir - red) / (nir + red)
    return np.where(np.isfinite(v) & ((nir + red) > 0), np.clip(v, -1, 1), np.nan)


def change(ndvi_new, ndvi_old, clear):
    """A simple NDVI difference picture and its statistics. Not a classification.

    Orange: vegetation index fell (cleared ground, new hard surfaces or panels, harvest); green: it rose. Cells that are
    cloudy or missing in either scene are transparent, as are changes smaller than CHANGE_MIN.
    """
    d = ndvi_new - ndvi_old
    ok = clear & np.isfinite(d)
    out = np.zeros((4,) + d.shape, dtype='uint8')
    loss, gain = ok & (d <= -CHANGE_MIN), ok & (d >= CHANGE_MIN)
    mag = np.clip((np.abs(np.nan_to_num(d)) - CHANGE_MIN) / 0.4, 0, 1)
    for mask, rgb in ((loss, (230, 97, 1)), (gain, (26, 152, 80))):
        for i in range(3):
            out[i][mask] = rgb[i]
        out[3][mask] = (110 + 145 * mag[mask]).astype('uint8')
    n = int(ok.sum())
    stats = {
        'valid_cells': n, 'cell_m': RES_M,
        'share_valid_of_box': round(n / d.size, 4),
        'share_fell_strongly': round(int((ok & (d <= -CHANGE_STRONG)).sum()) / n, 4) if n else None,
        'share_rose_strongly': round(int((ok & (d >= CHANGE_STRONG)).sum()) / n, 4) if n else None,
        'median_dndvi': round(float(np.nanmedian(np.where(ok, d, np.nan))), 4) if n else None,
        'rule': 'dNDVI = NDVI(newer) - NDVI(earlier); |dNDVI| < %.1f transparent; strong = |dNDVI| >= %.1f' % (CHANGE_MIN, CHANGE_STRONG),
    }
    return out, stats


def clear_mask(scl20, valid20, shape10):
    """SCL at 20 m to a 'clear' mask at 10 m (each SCL cell covers 2 x 2 cells)."""
    ok = valid20 & ~np.isin(scl20, SCL_CLOUD + SCL_NODATA)
    up = np.repeat(np.repeat(ok, 2, axis=0), 2, axis=1)
    return up[:shape10[0], :shape10[1]]
