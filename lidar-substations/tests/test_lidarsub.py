"""Offline tests for lidarsub. No network: every test runs on the synthetic fixture or on in-memory data.

Run from lidar-substations/:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
import tempfile
import unittest
import urllib.error
import zipfile
import zlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIX = ROOT / "tests" / "fixture"
sys.path.insert(0, str(FIX))

from lidarsub import LABEL, SCHEMA  # noqa: E402
from lidarsub import cli, geo, sources  # noqa: E402
from lidarsub.classify import GROUND, NODATA, STRUCTURE, VEGETATION, Grid, classify_rasters  # noqa: E402
from lidarsub.outputs import greedy_rectangles, read_glb, terrarium_decode, terrarium_png  # noqa: E402
from lidarsub.pipeline import FILES, verify_site  # noqa: E402
import make_fixture  # noqa: E402

FIXTURE_SHA256 = {
    "fixture_classified.laz": "56ae868bccdcdb232cab26a02a6d8902cb76a1171b2593792f711abca7346785",
    "fixture_unclassified.laz": "96caf9fabf78d3c6bb6485e2048c1a299f1e13308643a5fd1c2b6de5c1a4ca49",
}


def read_png(data: bytes) -> np.ndarray:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    i, idat = 8, b""
    while i < len(data):
        n, = struct.unpack(">I", data[i:i + 4])
        tag = data[i + 4:i + 8]
        if tag == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", data[i + 8:i + 18])
        elif tag == b"IDAT":
            idat += data[i + 8:i + 8 + n]
        i += 12 + n
    ch = {0: 1, 2: 3, 6: 4}[ctype]
    raw = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, w * ch + 1)
    assert (raw[:, 0] == 0).all()
    return raw[:, 1:].reshape(h, w, ch)


class Built:
    """Build the fixture once for all tests."""
    tmp = None

    @classmethod
    def get(cls) -> Path:
        if cls.tmp is None:
            cls.tmp = tempfile.TemporaryDirectory()
            rc = cli.main(["fixture", "--out", cls.tmp.name])
            assert rc == 0
        return Path(cls.tmp.name)


def truth_masks(m):
    r = m["raster"]
    h, w, cell = r["height"], r["width"], r["cell_m"]
    rr, cc = np.mgrid[0:h, 0:w]
    dx = r["west"] + (cc + 0.5) * cell - make_fixture.E0
    dy = r["north"] - (rr + 0.5) * cell - make_fixture.N0
    def box(x0, y0, x1, y1):
        return (dx >= x0) & (dx < x1) & (dy >= y0) & (dy < y1)
    struct_t = box(20, 80, 50, 100) | box(70, 40, 78, 46) | box(100, 60, 121, 61) | box(100, 60, 101, 61) | box(120, 60, 121, 61)
    veg_t = (dx - 130) ** 2 + (dy - 115) ** 2 < 9.0 ** 2
    hole = box(1, 1, 18, 18)
    inside_data = box(0, 0, 160, 140) & ~box(0, 0, 20, 20)
    return dx, dy, struct_t, veg_t, hole, inside_data


class TestFixture(unittest.TestCase):
    def test_fixture_files_are_pinned_and_reproducible(self):
        with tempfile.TemporaryDirectory() as td:
            make_fixture.main(Path(td))
            for name, want in FIXTURE_SHA256.items():
                self.assertEqual(hashlib.sha256((FIX / name).read_bytes()).hexdigest(), want, name)
                self.assertEqual(hashlib.sha256((Path(td) / name).read_bytes()).hexdigest(), want, name)


class TestClassification(unittest.TestCase):
    def check_variant(self, variant):
        d = Built.get() / f"fixture-{variant}"
        m = json.loads((d / "manifest.json").read_text())
        cls = read_png((d / "classes.png").read_bytes())[..., 0]
        dx, dy, st, vt, hole, inside_data = truth_masks(m)
        iou = lambda a, b: (a & b).sum() / max((a | b).sum(), 1)
        self.assertGreater(iou(cls == STRUCTURE, st), 0.85, f"{variant} structure IoU")
        self.assertGreater(iou(cls == VEGETATION, vt), 0.75, f"{variant} vegetation IoU")
        # Ground height against the known plane, on ground cells away from objects.
        dtm = terrarium_decode(read_png((d / "ground.png").read_bytes()))
        g = (cls == GROUND) & inside_data
        err = dtm[g] - make_fixture.ground_z(dx[g])
        self.assertLess(float(np.sqrt(np.nanmean(err ** 2))), 0.10, f"{variant} ground RMSE")
        # Building roof height above ground.
        self.assertAlmostEqual(m["stats"]["structure_height_m_p50"], 9.0, delta=0.3)
        return m

    def test_classified_file(self):
        m = self.check_variant("classified")
        self.assertEqual(m["stats"]["ground_method"], "file classes (ASPRS 2)")
        self.assertEqual(m["stats"]["noise_dropped"], 5)

    def test_unclassified_file(self):
        m = self.check_variant("unclassified")
        self.assertTrue(m["stats"]["ground_method"].startswith("windowed minimum"))

    def test_no_data_is_never_zero(self):
        d = Built.get() / "fixture-unclassified"
        m = json.loads((d / "manifest.json").read_text())
        _, _, _, _, hole, _ = truth_masks(m)
        cls = read_png((d / "classes.png").read_bytes())[..., 0]
        for name in ("height.png", "ground.png"):
            rgba = read_png((d / name).read_bytes())
            self.assertTrue((rgba[..., 3][hole] == 0).all(), f"{name}: the hole must be no data")
            h = terrarium_decode(rgba)
            self.assertFalse(np.any(h[np.isfinite(h)] == 0.0), f"{name}: a known height of exactly 0 m is suspicious")
        self.assertTrue((cls[hole] == NODATA).all())


class TestOutputs(unittest.TestCase):
    def test_terrarium_round_trip(self):
        h = np.array([[0.004, -3.21, 412.37], [np.nan, 1234.56, -0.5]])
        back = terrarium_decode(read_png(terrarium_png(h)))
        self.assertTrue(np.isnan(back[1, 0]))
        ok = np.isfinite(h)
        self.assertLess(np.max(np.abs(back[ok] - h[ok])), 0.0051)

    def test_glb_is_valid_and_labelled(self):
        d = Built.get() / "fixture-classified"
        m = json.loads((d / "manifest.json").read_text())
        doc, binary = read_glb((d / "mesh.glb").read_bytes())
        self.assertEqual(doc["asset"]["version"], "2.0")
        self.assertEqual(doc["asset"]["extras"]["label"], LABEL)
        self.assertEqual({n["name"] for n in doc["nodes"]}, {"ground", "structure", "vegetation"})
        self.assertEqual(doc["buffers"][0]["byteLength"], len(binary))
        for acc in doc["accessors"]:
            v = doc["bufferViews"][acc["bufferView"]]
            if acc["type"] == "VEC3":
                p = np.frombuffer(binary, "<f4", acc["count"] * 3, v["byteOffset"]).reshape(-1, 3)
                np.testing.assert_allclose(p.min(0), acc["min"], rtol=1e-6)
                np.testing.assert_allclose(p.max(0), acc["max"], rtol=1e-6)
                nverts = acc["count"]
            else:
                dt = "<u2" if acc["componentType"] == 5123 else "<u4"
                idx = np.frombuffer(binary, dt, acc["count"], v["byteOffset"])
                self.assertEqual(acc["count"] % 3, 0)
                self.assertLess(int(idx.max()), nverts)
        top = max(a["max"][1] for a in doc["accessors"] if a["type"] == "VEC3")
        self.assertAlmostEqual(top, 12.0 + 0.6, delta=0.8)   # gantry beam above the median ground (~5.6 m ODN)
        self.assertLess(m["files"]["mesh.glb"]["bytes"], 200_000)

    def test_greedy_rectangles_cover_exactly(self):
        rng = np.random.default_rng(1)
        lab = rng.integers(0, 3, (23, 31))
        cover = np.zeros_like(lab)
        for r, c, h, w, v in greedy_rectangles(lab):
            self.assertTrue((lab[r:r + h, c:c + w] == v).all())
            cover[r:r + h, c:c + w] += 1
        self.assertTrue(((cover == 1) == (lab != 0)).all())


class TestManifest(unittest.TestCase):
    def test_manifest_fields(self):
        d = Built.get() / "fixture-classified"
        m = json.loads((d / "manifest.json").read_text())
        self.assertEqual(m["label"], LABEL)
        self.assertEqual(m["schema"], SCHEMA)
        self.assertEqual(set(m["files"]), set(FILES))
        self.assertTrue(m["inputs"] and all(i["licence"] and i["attribution"] and i["sha256"] for i in m["inputs"]))
        self.assertEqual(m["survey"]["dates"], ["2022-03-01"])
        self.assertTrue(m["survey"]["as_built_check"].startswith("unknown"))
        self.assertGreater(m["stats"]["point_density_per_m2"], 1.5)
        self.assertEqual(m["footprint"]["label"], "mapped footprint")
        self.assertIn("not been verified", m["survey"]["as_built_check"])
        self.assertEqual(set(m["geometry_provenance"]), {"measured", "derived", "estimated", "unavailable"})
        self.assertIn("Nothing is invented", m["geometry_provenance"]["unavailable"])

    def test_verify_passes_then_catches_tampering(self):
        root = Built.get()
        self.assertEqual(cli.main(["verify", str(root)]), 0)
        with tempfile.TemporaryDirectory() as td:
            import shutil
            dst = Path(td) / "x"
            shutil.copytree(root / "fixture-classified", dst)
            b = bytearray((dst / "mesh.glb").read_bytes())
            b[-1] ^= 1
            (dst / "mesh.glb").write_bytes(bytes(b))
            self.assertTrue(any("sha256" in p for p in verify_site(dst)))
            m = json.loads((dst / "manifest.json").read_text())
            m["label"] = "accurate"
            (dst / "manifest.json").write_text(json.dumps(m))
            self.assertTrue(any("label" in p for p in verify_site(dst)))

    def test_as_built_pre_construction(self):
        from lidarsub.pipeline import build_site
        dsm = np.full((40, 40), 10.0); dtm = np.full((40, 40), 10.0); dsm[10:20, 10:20] = 16.0
        with tempfile.TemporaryDirectory() as td:
            ring = [[[5, 5], [35, 5], [35, 35], [5, 35], [5, 5]]]
            m = build_site({"id": "t"}, {"rings_bng": ring, "estimated": True, "source": "test"}, Path(td),
                           rasters={"dsm": dsm[:, :], "dtm": dtm}, inputs=[{"licence": "OGL-3.0", "attribution": "a"}],
                           survey={"dates": ["2017"], "site_commissioned_year": 2021}, margin_m=5.0)
            self.assertTrue(m["survey"]["as_built_check"].startswith("pre-construction"))
            self.assertIn("estimated", m["footprint"]["label"])
            self.assertEqual(m["input_mode"], "dsm_dtm_rasters")
            self.assertIsNone(m["stats"]["point_density_per_m2"])
            with self.assertRaises(ValueError):
                build_site({"id": "t"}, {"rings_bng": ring, "estimated": True}, Path(td), rasters={"dsm": dsm[1:], "dtm": dtm},
                           inputs=[], survey={}, margin_m=5.0)


class TestFenceRule(unittest.TestCase):
    def test_trees_inside_a_mapped_fence_are_drawn_as_built_forms(self):
        from lidarsub.pipeline import build_site
        rng = np.random.default_rng(5)
        dtm = np.full((50, 50), 3.0)                               # grid 0..50 m: the fence 10..40 plus a 10 m margin
        dsm = dtm.copy()
        dsm[20:30, 20:30] = 3 + rng.uniform(2, 9, (10, 10))      # rough, inside the fence (rows 20-30 = y 20-30 m)
        dsm[1:8, 42:49] = 3 + rng.uniform(2, 9, (7, 7))           # rough, outside the fence (y 42-49 m, x 42-49 m): trees
        ring = [[[10, 10], [40, 10], [40, 40], [10, 40], [10, 10]]]
        with tempfile.TemporaryDirectory() as td:
            for built, est in ((True, False), (False, False), (True, True)):
                m = build_site({"id": "t"}, {"rings_bng": ring, "estimated": est, "source": "test"}, Path(td) / f"{built}{est}",
                               rasters={"dsm": dsm, "dtm": dtm}, inputs=[{"licence": "OGL-3.0", "attribution": "a"}],
                               survey={}, margin_m=10.0, fence_built=built)
                cls = read_png((Path(td) / f"{built}{est}" / "classes.png").read_bytes())[..., 0]
                inside_rough = cls[21:29, 21:29]               # rows run north to south
                outside_rough = cls[2:7, 43:48]
                if built and not est:
                    self.assertTrue((inside_rough[inside_rough > 1] == STRUCTURE).all())
                    self.assertGreater(m["stats"]["vegetation_cells_in_fence_drawn_as_built"], 0)
                    self.assertGreater((outside_rough == VEGETATION).mean(), 0.5, "trees outside the fence stay trees")
                else:
                    self.assertEqual(m["stats"]["vegetation_cells_in_fence_drawn_as_built"], 0)
                    self.assertGreater((inside_rough == VEGETATION).mean(), 0.3)
            self.assertIn("inside a mapped fence", m["geometry_provenance"]["estimated"])


class TestRasterFallback(unittest.TestCase):
    def test_rasters(self):
        g = Grid(0, 30, 1.0, 30, 30)
        dtm = np.full((30, 30), 3.0)
        dsm = dtm.copy(); dsm[5:10, 5:15] = 8.0
        rng = np.random.default_rng(3)
        dsm[18:26, 18:26] = 3 + rng.uniform(2, 9, (8, 8))
        dsm[0, 0] = np.nan
        r = classify_rasters(dsm, dtm, g)
        self.assertEqual(r.classes[0, 0], NODATA)
        self.assertGreater((r.classes[6:9, 6:14] == STRUCTURE).mean(), 0.9)
        self.assertGreater((r.classes[19:25, 19:25] == VEGETATION).mean(), 0.6)


class TestGeo(unittest.TestCase):
    def test_bng_transform_and_tile(self):
        e, n, desc = geo.wgs84_to_bng(-1.0894264, 53.5755438)
        self.assertAlmostEqual(e, 460392, delta=5)
        self.assertAlmostEqual(n, 409157, delta=5)
        self.assertTrue(desc)
        self.assertEqual(geo.os_tile_5km(e, n), "SE60NW")
        self.assertEqual(geo.os_tile_5km(604912, 164005), "TR06SW")
        self.assertEqual(geo.os_tile_5km(193432, 202388), "SM90SW")
        self.assertEqual(geo.os_tile_5km(282384, 684566), "NS88SW")

    def test_points_in_polygon_with_hole(self):
        rings = [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]]]
        x = np.array([1, 5, 9, 11]); y = np.array([1, 5, 9, 5])
        self.assertEqual(geo.points_in_polygon(x, y, rings).tolist(), [True, False, True, False])


class FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestSources(unittest.TestCase):
    def make(self, responses, cap=16):
        t = {"now": 0.0}
        sleeps = []
        def sleep(s):
            sleeps.append(s); t["now"] += s
        def opener(req, timeout):
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return FakeResp(r)
        return sources.Polite(40.0, cap, sleep=sleep, clock=lambda: t["now"], opener=opener), sleeps

    def test_pacing_and_cap(self):
        http, sleeps = self.make([b"a", b"b", b"c"], cap=2)
        http.request("https://h.example/1"); http.request("https://h.example/2")
        self.assertEqual(sleeps, [40.0])
        with self.assertRaises(sources.Refused):
            http.request("https://h.example/3")
        self.assertEqual(len(http.log), 2)
        self.assertEqual(http.log[0]["sha256"], hashlib.sha256(b"a").hexdigest())

    def test_backoff_then_stop(self):
        err = lambda: urllib.error.HTTPError("https://h.example", 429, "slow down", {}, None)
        http, sleeps = self.make([err() for _ in range(6)])
        with self.assertRaises(sources.Refused):
            http.request("https://h.example/x")
        backoffs = [s for s in sleeps if s >= 300]
        self.assertEqual(backoffs, [300, 600, 1200, 2400])

    def test_transient_5xx_is_retried_twice(self):
        err = lambda: urllib.error.HTTPError("https://h.example", 502, "bad gateway", {}, None)
        http, sleeps = self.make([err(), err(), b"ok"])
        self.assertEqual(http.request("https://h.example/x")["body"], b"ok")
        http2, _ = self.make([err(), err(), err()])
        with self.assertRaises(urllib.error.HTTPError):
            http2.request("https://h.example/x")

    def test_survey_years_best_effort(self):
        sources._SURVEY_COLLECTIONS.clear()
        cols = json.dumps({"collections": [{"id": "rivers"}, {"id": "lidar-composite-dsm-index"}]}).encode()
        items = json.dumps({"features": [{"properties": {"survey_year": "2019"}},
                                         {"properties": {"flown_date": "2021-04-03"}}]}).encode()
        http, _ = self.make([cols, items])
        r = sources.ea_survey_years(http, (-1.1, 53.5, -1.0, 53.6))
        self.assertEqual(r["years"], [2019, 2021])
        self.assertEqual(r["evidence"]["collection"], "lidar-composite-dsm-index")
        sources._SURVEY_COLLECTIONS.clear()
        http, _ = self.make([b"not json"])
        r = sources.ea_survey_years(http, (0, 0, 1, 1))
        self.assertEqual(r["years"], [])
        self.assertIn("error", r["evidence"])
        sources._SURVEY_COLLECTIONS.clear()

    def test_pick_footprint_prefers_containing_polygon(self):
        doc = {"elements": [
            {"type": "way", "id": 1, "tags": {"power": "substation"},
             "geometry": [{"lon": x, "lat": y} for x, y in [(0, 0), (5, 0), (5, 5), (0, 5), (0, 0)]]},
            {"type": "way", "id": 2, "tags": {"power": "substation", "name": "Big"},
             "geometry": [{"lon": x, "lat": y} for x, y in [(10, 10), (30, 10), (30, 30), (10, 30), (10, 10)]]}]}
        fp = sources.pick_footprint(doc, 1.0, 1.0)
        self.assertEqual(fp["osm_id"], 1)
        self.assertTrue(fp["contains_site_point"])
        self.assertEqual(fp["licence"], "ODbL-1.0")
        self.assertIsNone(sources.pick_footprint({"elements": []}, 0, 0))

    def test_point_cloud_choices(self):
        cat = {"results": [
            {"product": {"id": "lidar_composite_dtm"}, "year": {"id": "2022"}, "tile": {"id": "SE60NW"}, "uri": "u0"},
            {"product": {"id": "national_lidar_programme_point_cloud"}, "year": {"id": "2019"}, "tile": {"id": "SE60NW"}, "uri": "u1"},
            {"product": {"id": "national_lidar_programme_point_cloud"}, "year": {"id": "2022"}, "tile": {"id": "SE60NW"}, "uri": "u2"},
            {"product": {"id": "lidar_point_cloud"}, "year": {"id": "2012"}, "tile": {"id": "SE60NW"}, "uri": "u3"}]}
        ch = sources.ea_point_cloud_choices(cat)
        self.assertEqual([c["uri"] for c in ch], ["u2", "u1", "u3"])
        self.assertEqual(sources.ea_point_cloud_choices({"unexpected": 1}), [])

    def test_extract_laz_ignores_unsafe_names(self):
        with tempfile.TemporaryDirectory() as td:
            z = Path(td) / "a.zip"
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("../evil.laz", b"x")
                f.writestr("dir/SE60NW.laz", b"y")
                f.writestr("readme.txt", b"z")
            out = Path(td) / "o"; out.mkdir()
            got = sources.extract_laz(z, out)
            self.assertEqual(sorted(p.name for p in got), ["SE60NW.laz", "evil.laz"])
            self.assertTrue(all(p.parent == out for p in got))
            self.assertFalse((Path(td).parent / "evil.laz").exists())

    def test_every_source_card_has_a_licence(self):
        for k, c in sources.SOURCES.items():
            self.assertTrue(c["licence"] and c["attribution"] and c["licence_url"], k)
            if not c["automated"]:
                self.assertTrue(c["why_not"], k)

    def test_pilot_sites_file(self):
        doc = json.loads((ROOT / "sites.pilot.json").read_text())
        ids = [s["id"] for s in doc["sites"]]
        self.assertEqual(len(ids), 5)
        self.assertTrue({"thorpe-marsh", "cleve-hill", "bicker-fen"} <= set(ids))
        self.assertTrue({"Wales", "Scotland"} & {s["nation"] for s in doc["sites"]})
        for s in doc["sites"]:
            self.assertIn(s["lidar_source"], sources.SOURCES)
            fp = s["footprint"]
            self.assertEqual(fp["licence"], "ODbL-1.0")
            self.assertTrue(fp["ring_wgs84"][0] == fp["ring_wgs84"][-1] and len(fp["ring_wgs84"]) >= 4)
            r = np.array(fp["ring_wgs84"])
            self.assertTrue(geo.points_in_polygon(np.array([s["lon"]]), np.array([s["lat"]]), [r.tolist()])[0],
                            f"{s['id']}: the footprint does not contain the site point")
            self.assertNotEqual(s.get("site_commissioned_year"), 0, "unknown is null, never 0")


if __name__ == "__main__":
    unittest.main()
