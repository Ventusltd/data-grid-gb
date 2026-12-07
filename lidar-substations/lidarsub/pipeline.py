"""One site: footprint + LiDAR -> clip -> classify -> height raster, class raster, preview, mesh, manifest."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import numpy as np

from . import LABEL, SCHEMA, VERSION
from .classify import Grid, classify_points, classify_rasters
from .geo import bbox, points_in_polygon, snap_bbox
from .outputs import build_mesh, class_png, glb, preview_png, terrarium_png

FILES = ("height.png", "ground.png", "classes.png", "preview.png", "mesh.glb")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_points(paths: list[Path], bb: tuple[float, float, float, float], chunk: int = 2_000_000) -> dict:
    """Stream LAS/LAZ files and keep only points inside the bounding box. Records each file's header facts."""
    import laspy
    xs, ys, zs, cs, rs, ns, files = [], [], [], [], [], [], []
    for p in paths:
        with laspy.open(p) as f:
            hd = f.header
            date = hd.creation_date.isoformat() if hd.creation_date else None
            files.append({"file": Path(p).name, "sha256": sha256_file(Path(p)), "bytes": Path(p).stat().st_size,
                          "points": int(hd.point_count), "point_format": int(hd.point_format.id),
                          "las_version": f"{hd.version.major}.{hd.version.minor}",
                          "header_creation_date": date,
                          "header_bounds": [float(hd.mins[0]), float(hd.mins[1]), float(hd.maxs[0]), float(hd.maxs[1])]})
            for pts in f.chunk_iterator(chunk):
                x, y = np.asarray(pts.x), np.asarray(pts.y)
                m = (x >= bb[0]) & (x < bb[2]) & (y >= bb[1]) & (y < bb[3])
                if not m.any():
                    continue
                xs.append(x[m]); ys.append(y[m]); zs.append(np.asarray(pts.z)[m])
                cs.append(np.asarray(pts.classification)[m])
                rs.append(np.asarray(pts.return_number)[m]); ns.append(np.asarray(pts.number_of_returns)[m])
    cat = (lambda a, t: np.concatenate(a) if a else np.zeros(0, t))
    return {"x": cat(xs, float), "y": cat(ys, float), "z": cat(zs, float), "cls": cat(cs, np.uint8),
            "ret": cat(rs, np.uint8), "nret": cat(ns, np.uint8), "files": files}


def _georef(grid: Grid) -> dict:
    return {"crs": "EPSG:27700", "west": grid.x0, "north": grid.y1, "cell_m": grid.cell,
            "width": grid.width, "height": grid.height,
            "east": grid.x0 + grid.width * grid.cell, "south": grid.y1 - grid.height * grid.cell,
            "row0": "north", "pixel_is": "area"}


def build_site(site: dict, footprint: dict, out: Path, *, points: dict | None = None,
               rasters: dict | None = None, inputs: list[dict], survey: dict, cell: float = 1.0,
               margin_m: float = 25.0, transform: str | None = None, osm_features: dict | None = None,
               fence_built: bool = True) -> dict:
    """footprint: {'rings_bng': [...], 'source': ..., 'estimated': bool, ...}. Exactly one of points / rasters.
    survey: {'dates': [...], 'site_commissioned_year': int|None}. Returns the manifest (also written)."""
    out.mkdir(parents=True, exist_ok=True)
    rings = footprint["rings_bng"]
    bb = snap_bbox(bbox(rings, margin_m), cell)
    grid = Grid(bb[0], bb[3], cell, int(round((bb[2] - bb[0]) / cell)), int(round((bb[3] - bb[1]) / cell)))
    if points is not None:
        res = classify_points(points["x"], points["y"], points["z"], grid, points.get("cls"),
                              points.get("ret"), points.get("nret"))
        decoded = hashlib.sha256(np.round(np.stack([points["x"], points["y"], points["z"]]), 3).astype("<f8").tobytes()).hexdigest()
        mode = "point_cloud"
    elif rasters is not None:
        for k in ("dsm", "dtm"):
            if rasters[k].shape != (grid.height, grid.width):
                raise ValueError(f"{k} raster is {rasters[k].shape}, site grid is {(grid.height, grid.width)}")
        res = classify_rasters(rasters["dsm"], rasters["dtm"], grid)
        decoded = hashlib.sha256(np.nan_to_num(rasters["dsm"], nan=-1e9).astype("<f8").tobytes()
                                 + np.nan_to_num(rasters["dtm"], nan=-1e9).astype("<f8").tobytes()).hexdigest()
        mode = "dsm_dtm_rasters"
    else:
        raise ValueError("no LiDAR input: nothing is drawn, and nothing is shown as 0 m")

    # Footprint mask (cells whose centre is inside), for per-footprint statistics.
    rr, cc = np.mgrid[0:grid.height, 0:grid.width]
    cx, cy = grid.x0 + (cc + 0.5) * cell, grid.y1 - (rr + 0.5) * cell
    inside = points_in_polygon(cx.ravel(), cy.ravel(), rings).reshape(cx.shape)
    fence_reassigned = 0
    if fence_built and not footprint.get("estimated"):
        # Inside a mapped substation fence, above-ground cells are drawn as built forms: lattice gantries are rough and,
        # without return counts (rasters), would otherwise be called trees. Estimated; outside the fence unchanged.
        veg_in = (res.classes == 3) & inside
        fence_reassigned = int(veg_in.sum())
        res.classes[veg_in] = 2
        res.stats["cells_structure"] = int((res.classes == 2).sum())
        res.stats["cells_vegetation"] = int((res.classes == 3).sum())

    gfin = res.dtm[np.isfinite(res.dtm) & inside]
    z0 = round(float(np.median(gfin)), 2) if gfin.size else None
    e0, n0 = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
    origin = (e0, n0, z0 if z0 is not None else 0.0)
    parts = build_mesh(res, origin)

    blobs = {
        "height.png": terrarium_png(res.dsm),
        "ground.png": terrarium_png(res.dtm),
        "classes.png": class_png(res.classes),
        "preview.png": preview_png(res.dsm, res.classes, cell),
    }
    extras = {"site_id": site["id"], "origin_bng": [e0, n0], "origin_height_m": z0,
              "height_datum": "ODN (Newlyn), metres", "axes": "x east, y up, z south; metres",
              "licence": sorted({i.get("licence") for i in inputs if i.get("licence")})}
    blobs["mesh.glb"] = glb(parts, extras)
    for name, data in blobs.items():
        (out / name).write_bytes(data)

    ndsm = res.dsm - res.dtm
    struct_in = (res.classes == 2) & inside
    tall = ndsm[struct_in]
    dates = [d for d in survey.get("dates", []) if d]
    built = survey.get("site_commissioned_year")
    years = sorted({int(str(d)[:4]) for d in dates if str(d)[:4].isdigit()})
    if built is None or not years:
        as_built = ("unknown: survey year or construction year not established; the current equipment geometry "
                    "has not been verified and the model may show pre-construction ground")
    elif min(years) >= built:
        as_built = "survey postdates the commissioning year"
    else:
        as_built = ("pre-construction ground: a survey predates the commissioning year; not read as the asset, "
                    "and the current equipment geometry has not been verified")
    manifest = {
        "schema": SCHEMA, "pipeline_version": VERSION, "label": LABEL,
        "not": "Not an engineering survey. Equipment thinner than the point spacing (busbars, conductors, insulators) "
               "is not modelled. Classes are estimates.",
        "built_utc": survey.get("built_utc") or dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "site": {k: site.get(k) for k in ("id", "name", "voltages_kv", "operator", "nation", "lon", "lat",
                                          "source", "source_feature")},
        "footprint": {k: v for k, v in footprint.items() if k != "rings_bng"} | {
            "rings_bng": [[[round(x, 2), round(y, 2)] for x, y in r] for r in rings],
            "label": "estimated footprint (no mapped polygon)" if footprint.get("estimated") else "mapped footprint"},
        "geometry_provenance": {
            "measured": "surface and ground heights at LiDAR returns (height.png where a cell holds a return)",
            "derived": "ground under structures (interpolated, counted in stats.dtm_cells_interpolated); surface gaps "
                       "of up to 2 cells filled from neighbours (stats.dsm_cells_filled_from_neighbours); the mesh, "
                       "which merges 1 m columns into boxes",
            "estimated": "the ground / built form / tree classes (inside a mapped fence every above-ground cell is drawn "
                         "as a built form; stats.vegetation_cells_in_fence_drawn_as_built counts them); the footprint "
                         "if footprint.estimated is true",
            "unavailable": "equipment thinner than the point spacing (busbars, conductors, insulators, bushings); "
                           "anything built after the survey; cells marked no data. Nothing is invented to fill them: "
                           "no procedural transformers, gantries or pylons are added",
        },
        "licences": {
            "lidar": sorted({i.get("licence") for i in inputs if i.get("licence")}),
            "footprint": footprint.get("licence"),
            "note": "LiDAR heights (OGL) and OSM footprints (ODbL 1.0) are kept apart: the rasters and mesh hold only "
                    "LiDAR-derived values; the footprint rings, from OSM, sit only in this manifest's footprint field",
        },
        "crs": "EPSG:27700", "transform_wgs84_to_bng": transform,
        "input_mode": mode, "inputs": inputs, "decoded_input_sha256": decoded,
        "survey": {"dates": dates, "years": years, "site_commissioned_year": built, "as_built_check": as_built},
        "raster": _georef(grid) | {"encoding": "Terrarium RGBA PNG; h = R*256 + G + B/256 - 32768; alpha 0 = no data",
                                   "vstep_m": 0.01, "height_png": "surface (DSM, max of returns)",
                                   "ground_png": "ground (DTM; under structures interpolated)",
                                   "classes_png": "0 no data, 1 ground, 2 structure, 3 vegetation"},
        "mesh": {"file": "mesh.glb", "format": "glTF 2.0 binary", "origin_bng": [e0, n0], "origin_height_m": z0,
                 "axes": "x east, y up, z south; metres", "primitives": {
                     k: {"vertices": int(len(v[0])), "triangles": int(len(v[1]) // 3)} for k, v in parts.items()},
                 "simplification": "ground: 5 m grid; structure: 1 m columns merged by 0.5 m height steps; "
                                   "vegetation: merged by 1 m steps"},
        "stats": res.stats | {
            "footprint_cells": int(inside.sum()),
            "vegetation_cells_in_fence_drawn_as_built": fence_reassigned,
            "structure_cells_in_footprint": int(struct_in.sum()),
            "structure_height_m_p50": round(float(np.nanpercentile(tall, 50)), 2) if tall.size else None,
            "structure_height_m_p95": round(float(np.nanpercentile(tall, 95)), 2) if tall.size else None,
            "structure_height_m_max": round(float(np.nanmax(tall)), 2) if tall.size else None,
        },
        "files": {name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in blobs.items()},
    }
    if osm_features is not None:
        from .towers import osm_cross_check
        manifest["cross_check_osm"] = osm_cross_check(res.classes, grid.x0, grid.y1, cell, inside,
                                                      osm_features.get("buildings", []),
                                                      osm_features.get("equipment", []))
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True, default=_jsonable) + "\n")
    return manifest


def _jsonable(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return None if not np.isfinite(o) else float(o)
    raise TypeError(type(o))


def verify_site(d: Path) -> list[str]:
    """Fail-closed checks on one site folder. Returns a list of problems; empty means it passes."""
    problems = []
    try:
        m = json.loads((d / "manifest.json").read_text())
    except Exception as e:  # noqa: BLE001
        return [f"{d}: no readable manifest ({e})"]
    if m.get("label") != LABEL:
        problems.append(f"{d}: label missing or changed")
    if m.get("schema") != SCHEMA:
        problems.append(f"{d}: schema {m.get('schema')!r}")
    names = list(FILES) + sorted(set(m.get("files", {})) - set(FILES))
    for name in names:
        rec = m.get("files", {}).get(name)
        p = d / name
        if not rec or not p.exists():
            problems.append(f"{d}: {name} missing")
            continue
        if sha256_file(p) != rec["sha256"]:
            problems.append(f"{d}: {name} sha256 differs from manifest")
    for i in m.get("inputs", []):
        if not i.get("licence") or not i.get("attribution"):
            problems.append(f"{d}: an input has no licence/attribution")
    if not m.get("inputs"):
        problems.append(f"{d}: no inputs recorded")
    if m.get("footprint", {}).get("estimated") and "estimated" not in m["footprint"].get("label", ""):
        problems.append(f"{d}: estimated footprint not labelled")
    return problems
