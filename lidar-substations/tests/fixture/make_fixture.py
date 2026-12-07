"""Make the synthetic fixture tile: a made-up substation laid out at Thorpe Marsh's National Grid position.

Nothing here is measured. It exists so the pipeline can be tested offline. 160 m x 140 m, about 2 points per
square metre, deterministic (seeded). Contents and their truth (BNG metres, relative to the south-west corner):
- ground: z = 5.0 + 0.01 * dx (gentle slope), class 2 in the classified copy
- building: x 20-50, y 80-100, roof 9.0 m above ground
- transformer block: x 70-78, y 40-46, 4.5 m
- gantry: two 1 m posts at x 100 and 120, y 60-61, 12 m tall, beam x 100-121 at 12 m
- trees: disc of radius 9 m at (130, 115), canopy 6-11 m, multiple returns
- hole: x 0-20, y 0-20 has no points (outside coverage; must stay no data, never 0 m)
- noise: 5 points at 300 m, class 7
Run:  python make_fixture.py <out_dir>   writes fixture_unclassified.laz, fixture_classified.laz, footprint.geojson
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import laspy
import numpy as np

E0, N0 = 460320.0, 409090.0          # south-west corner, near Thorpe Marsh 400 kV (GridAtlas point)
W, H = 160.0, 140.0
TRUTH = {"building": (20, 80, 50, 100, 9.0), "transformer": (70, 40, 78, 46, 4.5),
         "trees": (130, 115, 9.0), "hole": (0, 0, 20, 20), "ground": (5.0, 0.01)}


def ground_z(dx):
    return 5.0 + 0.01 * dx


def make(seed: int = 20261207):
    rng = np.random.default_rng(seed)
    n = int(W * H * 2)
    dx, dy = rng.uniform(0, W, n), rng.uniform(0, H, n)
    keep = ~((dx < 20) & (dy < 20))
    dx, dy = dx[keep], dy[keep]
    z = ground_z(dx) + rng.normal(0, 0.05, dx.size)
    cls = np.full(dx.size, 2, np.uint8)
    ret = np.ones(dx.size, np.uint8)
    nret = np.ones(dx.size, np.uint8)

    def box(x0, y0, x1, y1, h):
        m = (dx >= x0) & (dx < x1) & (dy >= y0) & (dy < y1)
        z[m] = ground_z(dx[m]) + h + rng.normal(0, 0.05, m.sum())
        cls[m] = 6
    box(20, 80, 50, 100, 9.0)
    box(70, 40, 78, 46, 4.5)
    box(100, 60, 101, 61, 12.0)
    box(120, 60, 121, 61, 12.0)
    box(100, 60, 121, 61, 12.0)
    # trees: canopy first returns plus ground second returns under them
    tx, ty, tr = 130, 115, 9.0
    m = (dx - tx) ** 2 + (dy - ty) ** 2 < tr ** 2
    k = np.flatnonzero(m)
    canopy = k[rng.random(k.size) < 0.7]
    z[canopy] = ground_z(dx[canopy]) + rng.uniform(6, 11, canopy.size)
    cls[canopy] = 5
    nret[k] = 2
    ret[canopy] = 1
    ret[np.setdiff1d(k, canopy)] = 2
    # noise
    nx = rng.uniform(40, 120, 5)
    ny = rng.uniform(40, 120, 5)
    dx, dy = np.concatenate([dx, nx]), np.concatenate([dy, ny])
    z = np.concatenate([z, np.full(5, 300.0)])
    cls = np.concatenate([cls, np.full(5, 7, np.uint8)])
    ret = np.concatenate([ret, np.ones(5, np.uint8)])
    nret = np.concatenate([nret, np.ones(5, np.uint8)])
    order = np.lexsort((dx, dy))
    return E0 + dx[order], N0 + dy[order], z[order], cls[order], ret[order], nret[order]


def write(path: Path, x, y, z, cls, ret, nret):
    hdr = laspy.LasHeader(point_format=1, version="1.4")
    hdr.scales = np.array([0.01, 0.01, 0.01])
    hdr.offsets = np.array([E0, N0, 0.0])
    hdr.creation_date = dt.date(2022, 3, 1)
    hdr.system_identifier = "SYNTHETIC FIXTURE"
    hdr.generating_software = "data-grid-gb make_fixture"
    las = laspy.LasData(hdr)
    las.x, las.y, las.z = x, y, z
    las.classification = cls
    las.return_number, las.number_of_returns = ret, nret
    las.write(str(path))


def main(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    x, y, z, cls, ret, nret = make()
    write(out / "fixture_classified.laz", x, y, z, cls, ret, nret)
    write(out / "fixture_unclassified.laz", x, y, z, np.where(cls == 7, 7, 1).astype(np.uint8), ret, nret)
    ring = [[E0 + 10, N0 + 10], [E0 + 150, N0 + 10], [E0 + 150, N0 + 130], [E0 + 10, N0 + 130], [E0 + 10, N0 + 10]]
    (out / "footprint.geojson").write_text(json.dumps({
        "type": "Feature", "properties": {"crs": "EPSG:27700", "source": "synthetic fixture", "estimated": False},
        "geometry": {"type": "Polygon", "coordinates": [ring]}}, indent=1) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent))
