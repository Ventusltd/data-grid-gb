"""Read a cloud-optimised GeoTIFF window straight onto the box's BNG grid, write PNGs, and cut XYZ tiles.

Only the blocks that overlap the box are read (GDAL range requests through a WarpedVRT). No data is alpha 0 in every
picture, never black and never 0.
"""
import os

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.transform import from_origin
from rasterio.vrt import WarpedVRT
from rasterio.warp import reproject

from . import geo

GDAL_ENV = dict(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR', CPL_VSIL_CURL_ALLOWED_EXTENSIONS='.tif,.tiff,.TIF',
                GDAL_HTTP_MAX_RETRY='3', GDAL_HTTP_RETRY_DELAY='2', GDAL_HTTP_TIMEOUT='30', VSI_CACHE='TRUE',
                GDAL_HTTP_MULTIRANGE='YES', GDAL_HTTP_MERGE_CONSECUTIVE_RANGES='YES', AWS_NO_SIGN_REQUEST='YES')


def grid(box, res):
    b = box['bounds_bng']
    w, h = int(round((b[2] - b[0]) / res)), int(round((b[3] - b[1]) / res))
    return from_origin(b[0], b[3], res, res), w, h


def read_to_grid(href, box, res, resampling=Resampling.bilinear, bands=None):
    """(array float32 of shape (bands, h, w), valid mask (h, w)) on the box's BNG grid at res metres."""
    transform, w, h = grid(box, res)
    with rasterio.Env(**GDAL_ENV):
        with rasterio.open(href) as src:
            idx = bands or list(range(1, src.count + 1))
            nodata = src.nodata
            with WarpedVRT(src, crs=geo.BNG, transform=transform, width=w, height=h, resampling=resampling,
                           src_nodata=nodata, nodata=nodata if nodata is not None else 0, add_alpha=False) as vrt:
                data = vrt.read(idx, masked=True)
    valid = ~np.ma.getmaskarray(data).any(axis=0)
    return np.ma.filled(data.astype('float32'), np.nan), valid


def save_rgba(path, rgba):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.fromarray(np.ascontiguousarray(rgba.transpose(1, 2, 0)), 'RGBA').save(path, optimize=True)
    return path


def make_tiles(rgba, box, res, out_dir, zooms=(11, 12, 13, 14)):
    """XYZ PNG tiles (EPSG:3857, 256 px) from an RGBA array on the box's BNG grid. Empty tiles are not written."""
    src_transform, w, h = grid(box, res)
    written = []
    for z in zooms:
        for x, y in geo.tiles_for_bounds(box['bounds_wgs84'], z):
            b = geo.tile_bounds_3857(x, y, z)
            dst_t = from_origin(b[0], b[3], (b[2] - b[0]) / 256.0, (b[3] - b[1]) / 256.0)
            out = np.zeros((4, 256, 256), dtype='uint8')
            for i in range(4):
                reproject(rgba[i], out[i], src_transform=src_transform, src_crs=geo.BNG, dst_transform=dst_t,
                          dst_crs=geo.WEB, resampling=Resampling.nearest if i == 3 else Resampling.bilinear,
                          src_nodata=None, dst_nodata=0)
            if not out[3].any():
                continue
            out[:3][:, out[3] == 0] = 0
            written.append(save_rgba(os.path.join(out_dir, str(z), str(x), '%d.png' % y), out))
    return written
