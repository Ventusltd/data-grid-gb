"""Writers: Terrarium height PNG, class PNG, shaded preview PNG and a binary glTF (.glb) massing mesh.

Standard library (zlib, struct, json) plus numpy. Output bytes are deterministic for the same input.
"""
from __future__ import annotations

import json
import struct
import zlib

import numpy as np

from . import LABEL
from .classify import GROUND, STRUCTURE, VEGETATION

CLASS_RGB = {0: (0, 0, 0), GROUND: (150, 140, 120), STRUCTURE: (200, 205, 215), VEGETATION: (70, 130, 60)}


# ---------------------------------------------------------------- PNG
def _png(width: int, height: int, color_type: int, rows: bytes, bit_depth: int = 8) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def _rows(a: np.ndarray) -> bytes:
    """Prefix each row with filter type 0. a: (h, w, c) uint8."""
    h = a.shape[0]
    flat = a.reshape(h, -1)
    return np.concatenate([np.zeros((h, 1), np.uint8), flat], axis=1).tobytes()


def terrarium_png(heights: np.ndarray, vstep: float = 0.01) -> bytes:
    """Heights (m, NaN = no data) -> Terrarium RGBA PNG. Alpha 0 means no data: a missing height is never 0 m.
    Decode: h = R*256 + G + B/256 - 32768 (the encoding pilot-lidar.js already reads)."""
    h = np.asarray(heights, dtype=np.float64)
    nodata = ~np.isfinite(h)
    q = np.where(nodata, 0.0, np.round(np.nan_to_num(h) / vstep) * vstep) + 32768.0
    r = np.floor(q / 256.0)
    g = np.floor(q - r * 256.0)
    b = np.round((q - r * 256.0 - g) * 256.0)
    carry = b >= 256
    g, b = g + carry, np.where(carry, 0, b)
    rgba = np.stack([r, g, b, np.where(nodata, 0, 255)], axis=-1)
    rgba[nodata] = 0
    return _png(h.shape[1], h.shape[0], 6, _rows(np.clip(rgba, 0, 255).astype(np.uint8)))


def terrarium_decode(rgba: np.ndarray) -> np.ndarray:
    v = rgba[..., 0].astype(np.float64) * 256 + rgba[..., 1] + rgba[..., 2] / 256.0 - 32768
    return np.where(rgba[..., 3] == 0, np.nan, v)


def class_png(classes: np.ndarray) -> bytes:
    """uint8 grey PNG: 0 no data, 1 ground, 2 structure, 3 vegetation."""
    return _png(classes.shape[1], classes.shape[0], 0, _rows(classes.astype(np.uint8)[..., None]))


def preview_png(dsm: np.ndarray, classes: np.ndarray, cell: float) -> bytes:
    """Top-down drawing: class colours under a hillshade (sun from the north-west, 45 degrees)."""
    z = np.nan_to_num(dsm, nan=np.nanmin(dsm) if np.isfinite(dsm).any() else 0.0)
    gy, gx = np.gradient(z, cell)
    slope = np.pi / 2 - np.arctan(np.hypot(gx, gy))
    aspect = np.arctan2(-gx, gy)
    az, alt = np.radians(315.0), np.radians(45.0)
    shade = np.sin(alt) * np.sin(slope) + np.cos(alt) * np.cos(slope) * np.cos(az - aspect)
    shade = np.clip(0.35 + 0.65 * shade, 0, 1)
    rgb = np.zeros(classes.shape + (3,), np.float64)
    for k, c in CLASS_RGB.items():
        rgb[classes == k] = c
    rgb = rgb * shade[..., None]
    rgb[classes == 0] = (24, 24, 24)  # no data is drawn dark, never as ground
    return _png(classes.shape[1], classes.shape[0], 2, _rows(np.clip(rgb, 0, 255).astype(np.uint8)))


# ---------------------------------------------------------------- mesh
def greedy_rectangles(labels: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """Merge equal non-zero labels into maximal rectangles. Returns (row, col, h, w, label)."""
    h, w = labels.shape
    used = np.zeros((h, w), bool)
    out = []
    lab = labels.tolist()
    for r in range(h):
        row = lab[r]
        for c in range(w):
            v = row[c]
            if v == 0 or used[r, c]:
                continue
            cw = 1
            while c + cw < w and row[c + cw] == v and not used[r, c + cw]:
                cw += 1
            rh = 1
            while r + rh < h and all(lab[r + rh][c + k] == v for k in range(cw)) and not used[r + rh, c:c + cw].any():
                rh += 1
            used[r:r + rh, c:c + cw] = True
            out.append((r, c, rh, cw, v))
    return out


class _MeshBuilder:
    def __init__(self):
        self.pos: list[np.ndarray] = []
        self.idx: list[np.ndarray] = []
        self.n = 0

    def add(self, verts: np.ndarray, faces: np.ndarray):
        self.pos.append(verts.astype(np.float32))
        self.idx.append(faces.astype(np.int64) + self.n)
        self.n += len(verts)

    def arrays(self):
        if not self.pos:
            return np.zeros((0, 3), np.float32), np.zeros((0,), np.uint32)
        return np.concatenate(self.pos), np.concatenate(self.idx).ravel()


_BOX_FACES = np.array([[4, 5, 6], [4, 6, 7],                  # top
                       [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5],
                       [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]])


def _boxes(builder: _MeshBuilder, rects, top: np.ndarray, base: np.ndarray, grid, origin, qstep: float):
    """Each rectangle becomes a prism from its lowest ground to its quantised top. glTF axes: x east, y up, z south."""
    e0, n0, z0 = origin
    for (r, c, rh, cw, v) in rects:
        zt = v * qstep - z0
        b = np.nanmin(base[r:r + rh, c:c + cw])
        zb = (b if np.isfinite(b) else v * qstep) - z0
        xw = grid.x0 + c * grid.cell - e0
        xe = xw + cw * grid.cell
        yn = grid.y1 - r * grid.cell - n0
        ys = yn - rh * grid.cell
        # glTF z = -north
        corners = np.array([[xw, zb, -ys], [xe, zb, -ys], [xe, zb, -yn], [xw, zb, -yn],
                            [xw, zt, -ys], [xe, zt, -ys], [xe, zt, -yn], [xw, zt, -yn]])
        builder.add(corners, _BOX_FACES)


def build_mesh(res, origin: tuple[float, float, float], *, ground_step_m: float = 5.0,
               structure_q_m: float = 0.5, vegetation_q_m: float = 1.0, min_cells: int = 2) -> dict:
    """Simplified massing mesh in three primitives: ground (coarse grid), structure and vegetation (merged columns)."""
    g = res.grid
    e0, n0, z0 = origin
    out = {}
    # Ground: decimated DTM grid; a quad is drawn only where all four corners are known.
    s = max(1, int(round(ground_step_m / g.cell)))
    dtm = res.dtm[::s, ::s]
    if dtm.shape[0] > 1 and dtm.shape[1] > 1:
        rr, cc = np.mgrid[0:dtm.shape[0], 0:dtm.shape[1]]
        xs = g.x0 + (cc * s + 0.5) * g.cell - e0
        ys = g.y1 - (rr * s + 0.5) * g.cell - n0
        verts = np.stack([xs, dtm - z0, -ys], axis=-1).reshape(-1, 3)
        ok = np.isfinite(dtm)
        quad = ok[:-1, :-1] & ok[1:, :-1] & ok[:-1, 1:] & ok[1:, 1:]
        q = np.argwhere(quad)
        w = dtm.shape[1]
        i00 = q[:, 0] * w + q[:, 1]
        faces = np.concatenate([np.stack([i00, i00 + w, i00 + 1], 1), np.stack([i00 + 1, i00 + w, i00 + w + 1], 1)])
        used = np.unique(faces)
        remap = np.full(len(verts), -1)
        remap[used] = np.arange(len(used))
        mb = _MeshBuilder()
        mb.add(np.nan_to_num(verts[used]), remap[faces])
        out["ground"] = mb.arrays()
    for name, k, qs in (("structure", STRUCTURE, structure_q_m), ("vegetation", VEGETATION, vegetation_q_m)):
        mask = res.classes == k
        if mask.sum() < min_cells:
            out[name] = (np.zeros((0, 3), np.float32), np.zeros((0,), np.uint32))
            continue
        lab = np.where(mask, np.round(np.nan_to_num(res.dsm) / qs).astype(np.int64), 0)
        lab[mask & (lab == 0)] = 1
        mb = _MeshBuilder()
        _boxes(mb, greedy_rectangles(lab), res.dsm, res.dtm, g, origin, qs)
        out[name] = mb.arrays()
    return out


MATERIALS = {"ground": [0.59, 0.55, 0.47, 1.0], "structure": [0.78, 0.80, 0.84, 1.0], "vegetation": [0.27, 0.51, 0.24, 1.0]}


def glb(parts: dict, extras: dict) -> bytes:
    """Pack named (positions, indices) parts as one glTF 2.0 binary with one mesh/node per part. No normals:
    viewers compute flat normals, which suits massing blocks."""
    bin_chunks, views, accessors, meshes, nodes, materials = [], [], [], [], [], []
    offset = 0

    def push(data: bytes, target: int) -> int:
        nonlocal offset
        pad = (-len(data)) % 4
        bin_chunks.append(data + b"\x00" * pad)
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(data), "target": target})
        offset += len(data) + pad
        return len(views) - 1

    for name in ("ground", "structure", "vegetation"):
        if name not in parts:
            continue
        pos, idx = parts[name]
        if len(pos) == 0 or len(idx) == 0:
            continue
        pos = np.ascontiguousarray(pos, dtype="<f4")
        itype, ifmt = (5123, "<u2") if len(pos) < 65536 else (5125, "<u4")
        idx = np.ascontiguousarray(idx, dtype=ifmt)
        pv = push(pos.tobytes(), 34962)
        accessors.append({"bufferView": pv, "componentType": 5126, "count": int(len(pos)), "type": "VEC3",
                          "min": [float(v) for v in pos.min(0)], "max": [float(v) for v in pos.max(0)]})
        pa = len(accessors) - 1
        iv = push(idx.tobytes(), 34963)
        accessors.append({"bufferView": iv, "componentType": itype, "count": int(len(idx)), "type": "SCALAR"})
        ia = len(accessors) - 1
        materials.append({"name": name, "pbrMetallicRoughness": {"baseColorFactor": MATERIALS[name],
                          "metallicFactor": 0.0, "roughnessFactor": 1.0}})
        meshes.append({"name": name, "primitives": [{"attributes": {"POSITION": pa}, "indices": ia,
                                                    "material": len(materials) - 1, "mode": 4}]})
        nodes.append({"name": name, "mesh": len(meshes) - 1})
    binary = b"".join(bin_chunks)
    doc = {"asset": {"version": "2.0", "generator": "data-grid-gb lidarsub", "extras": {"label": LABEL, **extras}},
           "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}], "nodes": nodes, "meshes": meshes,
           "materials": materials, "accessors": accessors, "bufferViews": views,
           "buffers": [{"byteLength": len(binary)}]}
    js = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()
    js += b" " * ((-len(js)) % 4)
    total = 12 + 8 + len(js) + 8 + len(binary)
    return (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(js), 0x4E4F534A) + js
            + struct.pack("<II", len(binary), 0x004E4942) + binary)


def read_glb(data: bytes) -> tuple[dict, bytes]:
    magic, ver, total = struct.unpack_from("<III", data, 0)
    if magic != 0x46546C67 or ver != 2 or total != len(data):
        raise ValueError("not a glTF 2.0 binary")
    jl, jt = struct.unpack_from("<II", data, 12)
    doc = json.loads(data[20:20 + jl])
    bl, bt = struct.unpack_from("<II", data, 20 + jl)
    if jt != 0x4E4F534A or bt != 0x004E4942:
        raise ValueError("bad chunk types")
    return doc, data[28 + jl:28 + jl + bl]
