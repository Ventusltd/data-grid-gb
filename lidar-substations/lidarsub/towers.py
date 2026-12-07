"""Pylon heights from LiDAR at mapped OSM towers, and a cross-check of LiDAR blocks against mapped OSM buildings.

Positions stay the mapped points: LiDAR sets only a height, and only where it saw something. Pure numpy.

Heights from a last-return DSM (the EA Composite DSM used by the raster path) are lower bounds: lattice steel is
thin, and last returns often pass through it to the ground. The engine keeps its procedural height when that is
taller (school/LIDAR-1-PROCEDURAL-SPEC.md).
"""
from __future__ import annotations

import numpy as np

from .classify import STRUCTURE
from .geo import points_in_polygon

TOWER_RADIUS_M = 5.0
BASE_RING_M = (10.0, 15.0)
BOUNDS_M = {"tower": (15.0, 200.0), "pole": (6.0, 30.0)}   # river-crossing towers reach about 190 m
TOWER_SCHEMA = "data-grid-gb.lidar-towers.v1"


def parse_overpass_network(doc: dict) -> dict:
    """Overpass JSON (ways with node ids, nodes with coordinates) -> towers with their lines' voltages, plus
    building and power-equipment outlines. Coordinates stay WGS84 here."""
    nodes = {el["id"]: el for el in doc.get("elements", []) if el.get("type") == "node"}
    volts: dict[int, set] = {}
    buildings, equipment = [], []
    for el in doc.get("elements", []):
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        if tags.get("power") in ("line", "minor_line", "cable"):
            kv = set()
            for v in str(tags.get("voltage", "")).split(";"):
                v = v.strip()
                if v.isdigit() and int(v) >= 1000:
                    kv.add(int(v) // 1000)
            for nid in el.get("nodes", []):
                volts.setdefault(nid, set()).update(kv)
        geom = el.get("geometry")
        ring = [[p["lon"], p["lat"]] for p in geom] if geom else None
        if ring and len(ring) >= 4 and ring[0] == ring[-1]:
            if "building" in tags:
                buildings.append({"osm_id": el["id"], "ring": ring, "building": tags.get("building")})
            elif tags.get("power") in ("transformer", "portal", "switch", "compensator", "converter", "generator"):
                equipment.append({"osm_id": el["id"], "ring": ring, "power": tags.get("power")})
    towers = []
    for nid, n in nodes.items():
        tags = n.get("tags") or {}
        kind = tags.get("power")
        if kind in ("tower", "pole") and nid in volts:
            towers.append({"osm_id": nid, "lon": n["lon"], "lat": n["lat"], "kind": kind,
                           "line_voltages_kv": sorted(volts[nid]) or None,
                           "design": tags.get("design"), "ref": tags.get("ref"),
                           "mapped_height": tags.get("height")})
        elif kind in ("transformer", "portal", "switch") and "lat" in n:
            equipment.append({"osm_id": nid, "point": [n["lon"], n["lat"]], "power": kind})
    towers.sort(key=lambda t: t["osm_id"])
    return {"towers": towers, "buildings": buildings, "equipment": equipment}


def sample_tower(e: float, n: float, dsm: np.ndarray, dtm: np.ndarray, x0: float, y1: float, cell: float,
                 kind: str = "tower", last_return: bool = True) -> dict:
    """Height at one mapped tower: top = highest surface within 5 m; base = median ground 10-15 m out."""
    rmax = int(np.ceil(BASE_RING_M[1] / cell)) + 1
    col = int(np.floor((e - x0) / cell))
    row = int(np.floor((y1 - n) / cell))
    h, w = dsm.shape
    if not (0 <= row < h and 0 <= col < w):
        return {"status": "outside_tiles", "h_m": None}
    r0, r1, c0, c1 = max(0, row - rmax), min(h, row + rmax + 1), max(0, col - rmax), min(w, col + rmax + 1)
    rr, cc = np.mgrid[r0:r1, c0:c1]
    cx = x0 + (cc + 0.5) * cell
    cy = y1 - (rr + 0.5) * cell
    d = np.hypot(cx - e, cy - n)
    s = dsm[r0:r1, c0:c1]
    g = dtm[r0:r1, c0:c1]
    disc = d <= TOWER_RADIUS_M
    ring = (d >= BASE_RING_M[0]) & (d <= BASE_RING_M[1])
    top_vals = s[disc]
    base_vals = g[ring]
    if not np.isfinite(top_vals).any() or not np.isfinite(base_vals).any():
        return {"status": "no_data", "h_m": None}
    k = int(np.nanargmax(np.where(disc, s, -np.inf)))
    top = float(s.flat[k])
    base = float(np.nanmedian(base_vals))
    hgt = top - base
    above = int(np.count_nonzero((s - g)[disc] > 10.0))
    lo, hi = BOUNDS_M.get(kind, BOUNDS_M["tower"])
    out = {"top_m": round(top, 2), "base_m": round(base, 2), "h_raw_m": round(hgt, 2),
           "cells_above_10m": above, "peak_offset_m": round(float(d.flat[k]), 2)}
    if hgt < lo:
        out.update(status="no_signal", h_m=None,
                   label="LiDAR shows no tower top here" + (" (last-return surface sees through lattice steel)"
                                                             if last_return else "") + "; procedural height kept")
    elif hgt > hi:
        out.update(status="implausible", h_m=None,
                   label=f"surface {hgt:.1f} m above ground here is outside {lo:.0f}-{hi:.0f} m for a {kind}; "
                         "procedural height kept")
    elif last_return:
        out.update(status="lidar_lower_bound", h_m=round(hgt, 1),
                   label="LiDAR-derived lower bound (last-return surface); the engine keeps its procedural height "
                         "if that is taller")
    else:
        out.update(status="lidar_derived", h_m=round(hgt, 1),
                   label="LiDAR-derived height (first-return surface; a thin tower top can read low)")
    return out


def osm_cross_check(classes: np.ndarray, x0: float, y1: float, cell: float, inside: np.ndarray,
                    buildings_bng: list, equipment_bng: list) -> dict:
    """How the LiDAR blocks agree with what OSM mappers drew, mostly from aerial imagery. Indirect: OSM may be
    incomplete, and outdoor equipment is rarely mapped as buildings."""
    h, w = classes.shape
    rr, cc = np.mgrid[0:h, 0:w]
    cx = (x0 + (cc + 0.5) * cell).ravel()
    cy = (y1 - (rr + 0.5) * cell).ravel()
    struct = (classes == STRUCTURE).ravel()
    in_any = np.zeros(h * w, bool)
    seen = 0
    per = []
    for b in buildings_bng:
        m = points_in_polygon(cx, cy, [b["ring"]])
        if not m.any():
            continue
        in_any |= m
        frac = float(struct[m].mean())
        seen += frac >= 0.5
        per.append({"osm_id": b["osm_id"], "cells": int(m.sum()), "structure_share": round(frac, 3)})
    eq_seen, eq_total = 0, 0
    for q in equipment_bng:
        if "ring" in q:
            m = points_in_polygon(cx, cy, [q["ring"]])
        else:
            m = np.hypot(cx - q["point"][0], cy - q["point"][1]) <= 3.0
        if not m.any():
            continue
        eq_total += 1
        eq_seen += bool(struct[m].any())
    fp = inside.ravel()
    s_in = struct & fp
    return {
        "method": "LiDAR structure cells against OSM building outlines and mapped power equipment (indirect check; "
                  "OSM outlines are mostly traced from aerial imagery and may be incomplete)",
        "osm_buildings": len(per),
        "osm_buildings_seen": int(seen),
        "structure_cells_in_footprint": int(s_in.sum()),
        "structure_cells_inside_osm_buildings": int((s_in & in_any).sum()),
        "osm_equipment": eq_total,
        "osm_equipment_with_structure": eq_seen,
        "buildings": per[:200],
        "imagery_check": "not done here: needs a person or lane with satellite imagery (this machine shows "
                         "'Imagery offline')",
    }
