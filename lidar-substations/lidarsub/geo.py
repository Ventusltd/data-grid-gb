"""Coordinates and footprints. British National Grid (EPSG:27700) metres throughout; WGS84 only at the edges."""
from __future__ import annotations

import math

import numpy as np

_TRANSFORMERS: dict = {}


def _transformer(src: int, dst: int, network: bool):
    key = (src, dst, network)
    if key not in _TRANSFORMERS:
        import pyproj
        pyproj.network.set_network_enabled(network)
        _TRANSFORMERS[key] = pyproj.Transformer.from_crs(src, dst, always_xy=True)
    return _TRANSFORMERS[key]


def wgs84_to_bng(lon: float, lat: float, network: bool = False) -> tuple[float, float, str]:
    """(lon, lat) -> (easting, northing, description of the operation actually used).

    With network=True PROJ may fetch the OSTN15 grid (about 0.1 m); without it PROJ falls back to a Helmert
    step (about 2 m). The description is recorded in the manifest so the accuracy is never assumed.
    """
    t = _transformer(4326, 27700, network)
    e, n = t.transform(lon, lat)
    if not (math.isfinite(e) and math.isfinite(n)):
        raise ValueError(f"no BNG transform for {lon},{lat}")
    return float(e), float(n), str(t.description)


def bng_to_wgs84(e: float, n: float, network: bool = False) -> tuple[float, float]:
    lon, lat = _transformer(27700, 4326, network).transform(e, n)
    return float(lon), float(lat)


def ring_area(ring: list[list[float]]) -> float:
    a = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        a += x0 * y1 - x1 * y0
    return abs(a) / 2.0


def points_in_polygon(x: np.ndarray, y: np.ndarray, rings: list[list[list[float]]]) -> np.ndarray:
    """Even-odd rule over all rings (outer and holes), vectorised over points."""
    inside = np.zeros(x.shape, dtype=bool)
    for ring in rings:
        r = np.asarray(ring, dtype=float)
        if len(r) and np.allclose(r[0], r[-1]):
            r = r[:-1]
        xj, yj = np.roll(r[:, 0], 1), np.roll(r[:, 1], 1)
        for (xi, yi, xk, yk) in zip(r[:, 0], r[:, 1], xj, yj):
            cond = (yi > y) != (yk > y)
            with np.errstate(divide="ignore", invalid="ignore"):
                xint = (xk - xi) * (y - yi) / (yk - yi) + xi
            inside ^= cond & (x < xint)
    return inside


def square_footprint(e: float, n: float, half: float = 150.0) -> list[list[list[float]]]:
    """Fallback footprint when no mapped polygon exists. Always labelled 'estimated footprint' by the caller."""
    return [[[e - half, n - half], [e + half, n - half], [e + half, n + half], [e - half, n + half], [e - half, n - half]]]


def bbox(rings: list[list[list[float]]], margin: float = 0.0) -> tuple[float, float, float, float]:
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin


def snap_bbox(b: tuple[float, float, float, float], cell: float) -> tuple[float, float, float, float]:
    """Snap outwards to whole cells so a cell corner is always a multiple of the cell size (rule R5 lattice)."""
    return (math.floor(b[0] / cell) * cell, math.floor(b[1] / cell) * cell,
            math.ceil(b[2] / cell) * cell, math.ceil(b[3] / cell) * cell)


def os_tile_5km(e: float, n: float) -> str:
    """OS grid reference of the 5 km tile holding (e, n), e.g. 'SE60NW' (the EA point-cloud naming)."""
    letters = "ABCDEFGHJKLMNOPQRSTUVWXYZ"
    e100, n100 = int(e // 100000), int(n // 100000)
    l1 = (19 - n100) - (19 - n100) % 5 + (e100 + 10) // 5
    l2 = (19 - n100) * 5 % 25 + e100 % 5
    if not (0 <= l1 < 25 and 0 <= l2 < 25):
        raise ValueError("outside the OS grid")
    sq = letters[l1] + letters[l2] + f"{int(e % 100000 // 10000)}{int(n % 100000 // 10000)}"
    q = ("S" if n % 10000 < 5000 else "N") + ("W" if e % 10000 < 5000 else "E")
    return sq + q


R5_TILE_M = 2048


def r5_tiles(b: tuple[float, float, float, float], size: int = R5_TILE_M) -> list[tuple[int, int]]:
    """South-west corners of the fixed 2,048 m BNG lattice tiles a box touches (rule R5: a site takes the tiles
    it touches; the same ground is never asked for in smaller pieces)."""
    e0, n0 = int(math.floor(b[0] / size)) * size, int(math.floor(b[1] / size)) * size
    e1, n1 = int(math.ceil(b[2] / size)) * size, int(math.ceil(b[3] / size)) * size
    return [(e, n) for n in range(n0, max(n1, n0 + size), size) for e in range(e0, max(e1, e0 + size), size)]


def r5_tile_id(e0: int, n0: int) -> str:
    return f"bng2048-{e0}-{n0}"
