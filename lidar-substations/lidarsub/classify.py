"""Point cloud -> 1 m grids -> per-cell classes. Pure numpy; no network.

Classes (uint8): 0 no data, 1 ground, 2 structure, 3 vegetation. They are estimates, not survey classes:
- The file's ASPRS classes are honoured where present (2 ground; 3, 4, 5 vegetation; 6 building; 7 and 18 noise).
- Otherwise ground is a windowed-minimum surface and above-ground cells are split by the share of multiple
  returns (canopy lets pulses through; roofs and steel mostly do not) and by height roughness.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

NODATA, GROUND, STRUCTURE, VEGETATION = 0, 1, 2, 3
NOISE_CLASSES = (7, 18)
VEG_CLASSES = (3, 4, 5)
BUILDING_CLASSES = (6,)


@dataclass
class Grid:
    x0: float          # west edge (BNG metres)
    y1: float          # north edge (BNG metres); row 0 is the northern row
    cell: float
    width: int
    height: int

    def index(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        col = np.floor((x - self.x0) / self.cell).astype(np.int64)
        row = np.floor((self.y1 - y) / self.cell).astype(np.int64)
        ok = (col >= 0) & (col < self.width) & (row >= 0) & (row < self.height)
        return row, col, ok


@dataclass
class Result:
    grid: Grid
    dsm: np.ndarray            # float32, NaN = no data
    dtm: np.ndarray            # float32, NaN = no data
    dtm_interpolated: np.ndarray  # bool: ground under a structure, filled from neighbours
    classes: np.ndarray        # uint8
    stats: dict = field(default_factory=dict)


def _windowed(a: np.ndarray, r: int, fn) -> np.ndarray:
    """Moving min/max over a (2r+1)^2 window, NaN-aware, by separable passes."""
    out = a.copy()
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        p = np.pad(out, pad, constant_values=np.nan)
        stack = np.stack([np.take(p, range(k, k + out.shape[axis]), axis=axis) for k in range(2 * r + 1)])
        with np.errstate(all="ignore"):
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                out = fn(stack, axis=0)
    return out


def _fill_nearest(a: np.ndarray, max_iter: int) -> tuple[np.ndarray, np.ndarray]:
    """Fill NaN cells from the mean of known 8-neighbours, ring by ring, up to max_iter rings."""
    a = a.copy()
    filled = np.zeros(a.shape, dtype=bool)
    for _ in range(max_iter):
        miss = np.isnan(a)
        if not miss.any():
            break
        p = np.pad(a, 1, constant_values=np.nan)
        neigh = np.stack([p[1 + dy:1 + dy + a.shape[0], 1 + dx:1 + dx + a.shape[1]]
                          for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx])
        cnt = np.sum(~np.isnan(neigh), axis=0)
        s = np.nansum(neigh, axis=0)
        take = miss & (cnt > 0)
        if not take.any():
            break
        a[take] = s[take] / cnt[take]
        filled |= take
    return a, filled


def _cell_reduce(row, col, val, shape, how: str) -> np.ndarray:
    flat = row * shape[1] + col
    out = np.full(shape[0] * shape[1], np.nan, dtype=np.float64)
    if how == "max":
        np.fmax.at(out, flat, val)
    elif how == "min":
        np.fmin.at(out, flat, val)
    else:  # mean
        s = np.bincount(flat, weights=val, minlength=out.size)
        c = np.bincount(flat, minlength=out.size)
        with np.errstate(invalid="ignore", divide="ignore"):
            out = np.where(c > 0, s / c, np.nan)
    return out.reshape(shape)


def _cell_count(row, col, shape, weights=None) -> np.ndarray:
    return np.bincount(row * shape[1] + col, weights=weights, minlength=shape[0] * shape[1]).reshape(shape)


def classify_points(x, y, z, grid: Grid, cls=None, ret=None, nret=None, *, above_m: float = 1.0,
                    ground_window_m: float = 45.0, veg_multi_share: float = 0.3,
                    veg_roughness_m: float = 1.5) -> Result:
    x, y, z = (np.asarray(v, dtype=np.float64) for v in (x, y, z))
    n_in = len(x)
    cls = None if cls is None else np.asarray(cls)
    keep = np.ones(n_in, dtype=bool)
    if cls is not None:
        keep &= ~np.isin(cls, NOISE_CLASSES)
    n_noise = int(n_in - keep.sum())
    row, col, ok = grid.index(x, y)
    n_outside = int((~ok).sum())
    keep &= ok
    row, col, x, y, z = row[keep], col[keep], x[keep], y[keep], z[keep]
    cls = None if cls is None else cls[keep]
    ret = None if ret is None else np.asarray(ret)[keep]
    nret = None if nret is None else np.asarray(nret)[keep]
    shape = (grid.height, grid.width)
    stats = {"points_in_clip": int(n_in), "points_used": int(keep.sum()),
             "noise_dropped": n_noise, "outside_grid": n_outside}

    # Ground: the file's class 2 if it is used at all, else a windowed-minimum surface.
    file_ground = cls is not None and np.count_nonzero(cls == 2) > 0.02 * max(len(cls), 1)
    if file_ground:
        gmask = cls == 2
        stats["ground_method"] = "file classes (ASPRS 2)"
    else:
        zmin = _cell_reduce(row, col, z, shape, "min")
        r = max(1, int(round(ground_window_m / grid.cell / 2)))
        surface = _windowed(zmin, r, np.nanmin)
        surface, _ = _fill_nearest(surface, 8)
        gmask = (z - surface[row, col]) < 0.5
        stats["ground_method"] = f"windowed minimum ({2 * r + 1} cells) + 0.5 m tolerance"
    dtm = _cell_reduce(row[gmask], col[gmask], z[gmask], shape, "mean")
    dsm = _cell_reduce(row, col, z, shape, "max")
    count = _cell_count(row, col, shape)
    stats["cells_with_points"] = int(np.count_nonzero(count))
    stats["cells_total"] = int(count.size)

    # Small holes in the surface (sparse returns at ~1 point per square metre) are filled from neighbours, at most
    # 2 rings; larger gaps stay no data. Ground under structures is interpolated and flagged.
    covered = _windowed(np.where(count > 0, 1.0, np.nan), 2, np.nanmax) == 1.0
    dsm_f, dsm_filled = _fill_nearest(dsm, 2)
    dsm_f[~covered] = np.nan
    dtm_f, dtm_interp = _fill_nearest(dtm, max(shape))
    dtm_f[~covered] = np.nan
    dtm_interp &= covered
    dsm_f = np.where(np.isnan(dsm_f), np.nan, np.fmax(dsm_f, dtm_f))
    stats["dsm_cells_filled_from_neighbours"] = int((dsm_filled & covered).sum())
    stats["dtm_cells_interpolated"] = int(dtm_interp.sum())

    ndsm = dsm_f - dtm_f
    classes = np.full(shape, NODATA, dtype=np.uint8)
    known = ~np.isnan(ndsm)
    classes[known] = GROUND
    above = known & (ndsm >= above_m)

    # Per-cell evidence from the above-ground points.
    hag = z - dtm_f[row, col]
    up = hag >= above_m
    ru, cu = row[up], col[up]
    n_up = _cell_count(ru, cu, shape)
    veg_votes = np.zeros(shape)
    bld_votes = np.zeros(shape)
    if cls is not None:
        veg_votes = _cell_count(ru, cu, shape, np.isin(cls[up], VEG_CLASSES).astype(float))
        bld_votes = _cell_count(ru, cu, shape, np.isin(cls[up], BUILDING_CLASSES).astype(float))
    multi = np.zeros(shape)
    if ret is not None and nret is not None:
        multi = _cell_count(ru, cu, shape, (np.asarray(nret[up]) > 1).astype(float))

    def box3(a):
        p = np.pad(a, 1)
        return sum(p[1 + dy:1 + dy + shape[0], 1 + dx:1 + dx + shape[1]] for dy in (-1, 0, 1) for dx in (-1, 0, 1))

    n3, veg3, bld3, multi3 = box3(n_up), box3(veg_votes), box3(bld_votes), box3(multi)
    with np.errstate(invalid="ignore", divide="ignore"):
        share_multi = np.where(n3 > 0, multi3 / n3, 0.0)
        share_veg = np.where(n3 > 0, veg3 / n3, 0.0)
        share_bld = np.where(n3 > 0, bld3 / n3, 0.0)
    # Roughness: spread of nDSM in the 3x3 window.
    nd = np.where(above, ndsm, np.nan)
    hi, lo = _windowed(nd, 1, np.nanmax), _windowed(nd, 1, np.nanmin)
    rough = np.nan_to_num(hi - lo, nan=0.0)

    is_veg = np.where(share_veg + share_bld > 0.5, share_veg > share_bld,
                      (share_multi >= veg_multi_share) | ((rough >= veg_roughness_m) & (share_multi > 0.1)))
    classes[above & is_veg] = VEGETATION
    classes[above & ~is_veg] = STRUCTURE
    stats["veg_method"] = ("file classes where present, else " if cls is not None else "") + \
        f"multiple-return share >= {veg_multi_share} or roughness >= {veg_roughness_m} m"
    stats["above_ground_threshold_m"] = above_m
    for name, k in (("ground", GROUND), ("structure", STRUCTURE), ("vegetation", VEGETATION), ("nodata", NODATA)):
        stats[f"cells_{name}"] = int(np.count_nonzero(classes == k))
    area_m2 = grid.width * grid.height * grid.cell ** 2
    stats["point_density_per_m2"] = round(stats["points_used"] / max(stats["cells_with_points"] * grid.cell ** 2, 1e-9), 3)
    stats["area_m2"] = area_m2
    return Result(grid, dsm_f.astype(np.float32), dtm_f.astype(np.float32), dtm_interp, classes, stats)


def classify_rasters(dsm: np.ndarray, dtm: np.ndarray, grid: Grid, *, above_m: float = 1.0,
                     veg_roughness_m: float = 1.5) -> Result:
    """Fallback when only DSM + DTM rasters exist: no returns, so vegetation is told apart by roughness alone."""
    dsm = np.where(np.isfinite(dsm), dsm, np.nan).astype(np.float64)
    dtm = np.where(np.isfinite(dtm), dtm, np.nan).astype(np.float64)
    ndsm = dsm - dtm
    shape = dsm.shape
    classes = np.full(shape, NODATA, dtype=np.uint8)
    known = ~np.isnan(ndsm)
    classes[known] = GROUND
    above = known & (ndsm >= above_m)
    nd = np.where(above, ndsm, np.nan)
    rough = np.nan_to_num(_windowed(nd, 1, np.nanmax) - _windowed(nd, 1, np.nanmin), nan=0.0)
    classes[above & (rough >= veg_roughness_m)] = VEGETATION
    classes[above & (rough < veg_roughness_m)] = STRUCTURE
    stats = {"ground_method": "DTM raster", "veg_method": f"roughness >= {veg_roughness_m} m (rasters only; weak)",
             "above_ground_threshold_m": above_m, "point_density_per_m2": None,
             "area_m2": grid.width * grid.height * grid.cell ** 2}
    for name, k in (("ground", GROUND), ("structure", STRUCTURE), ("vegetation", VEGETATION), ("nodata", NODATA)):
        stats[f"cells_{name}"] = int(np.count_nonzero(classes == k))
    return Result(grid, dsm.astype(np.float32), dtm.astype(np.float32), np.zeros(shape, bool), classes, stats)
