"""End-to-end test of fetch-build with a fake network: Overpass, the EA catalogue (404), WCS capabilities and
coverages, and the survey index are all served from memory. Nothing leaves the machine.

It exists because the first two real runs failed on integration faults that unit tests did not reach.
"""
from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lidarsub import cli, geo, sources  # noqa: E402
from lidarsub.towers import parse_overpass_network, sample_tower, osm_cross_check  # noqa: E402

LON, LAT = -1.0894264, 53.5755438            # Thorpe Marsh point (GridAtlas)
E, N, _ = geo.wgs84_to_bng(LON, LAT)
TOWERS_BNG = [(E - 400.0, N + 120.0, 47.0), (E - 900.0, N - 300.0, 0.0), (E - 1200.0, N - 900.0, 52.0),
              (E + 700.0, N - 300.0, 50.0)]  # h 0 = unseen; the last is outside the site's R5 tile
BUILDING = (E - 60.0, N - 20.0, E - 20.0, N + 10.0, 11.0)   # x0, y0, x1, y1, height


def bng_ring_to_wgs(ring):
    return [list(geo.bng_to_wgs84(x, y)) for x, y in ring]


def footprint_doc():
    ring = [[E - 150, N - 100], [E + 150, N - 100], [E + 150, N + 100], [E - 150, N + 100], [E - 150, N - 100]]
    return {"elements": [{"type": "way", "id": 1001, "version": 7, "timestamp": "2024-01-01T00:00:00Z",
                          "tags": {"power": "substation", "name": "Thorpe Marsh", "voltage": "400000"},
                          "geometry": [{"lon": x, "lat": y} for x, y in bng_ring_to_wgs(ring)]}]}


def network_doc():
    els = [{"type": "way", "id": 2001, "tags": {"power": "line", "voltage": "400000"},
            "nodes": [3001, 3002, 3003, 3004]}]
    for k, (e, n, _) in enumerate(TOWERS_BNG):
        lon, lat = geo.bng_to_wgs84(e, n)
        els.append({"type": "node", "id": 3001 + k, "lon": lon, "lat": lat, "tags": {"power": "tower"}})
    x0, y0, x1, y1, _ = BUILDING
    ring = [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
    els.append({"type": "way", "id": 4001, "tags": {"building": "industrial"},
                "geometry": [{"lon": x, "lat": y} for x, y in bng_ring_to_wgs(ring)]})
    els.append({"type": "way", "id": 4002, "tags": {"building": "yes"},       # mapped but not in the LiDAR
                "geometry": [{"lon": x, "lat": y} for x, y in bng_ring_to_wgs(
                    [[E + 60, N + 40], [E + 80, N + 40], [E + 80, N + 60], [E + 60, N + 60], [E + 60, N + 40]])]})
    return {"elements": els}


def tile_arrays(e0, n0, e1, n1):
    h, w = int(n1 - n0), int(e1 - e0)
    rr, cc = np.mgrid[0:h, 0:w]
    x = e0 + cc + 0.5
    y = n1 - rr - 0.5
    dtm = 5.0 + 0.001 * (x - E)
    dsm = dtm.copy()
    bx0, by0, bx1, by1, bh = BUILDING
    m = (x >= bx0) & (x < bx1) & (y >= by0) & (y < by1)
    dsm[m] += bh
    for (te, tn, th) in TOWERS_BNG:
        if th:
            d = np.hypot(x - te, y - tn)
            dsm[d < 1.5] = dtm[d < 1.5] + th
    return dsm.astype(np.float32), dtm.astype(np.float32)


def tiff_bytes(a):
    import tifffile
    b = io.BytesIO()
    tifffile.imwrite(b, a)
    return b.getvalue()


class FakeHttp:
    def __init__(self):
        self.log = []
        self.calls = []

    def request(self, url, data=None, headers=None, timeout=600, stream_to=None):
        self.calls.append(url)
        host = urllib.parse.urlparse(url).netloc
        rec = {"url": url, "status": 200}
        if "overpass" in host:
            q = urllib.parse.parse_qs(data.decode())["data"][0]
            body = json.dumps(footprint_doc() if '"substation"' in q else network_doc()).encode()
        elif "catalog" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        elif "GetCapabilities" in url:
            prod = "DSM" if "surface" in url else "DTM"
            body = (f"<x><wcs:CoverageId>abc__Lidar_Composite_Elevation_{prod}_1m</wcs:CoverageId></x>").encode()
        elif "GetCoverage" in url:
            e0, e1 = map(float, re.search(r"subset=E\(([\d.]+),([\d.]+)\)", url).groups())
            n0, n1 = map(float, re.search(r"subset=N\(([\d.]+),([\d.]+)\)", url).groups())
            dsm, dtm = tile_arrays(e0, n0, e1, n1)
            body = tiff_bytes(dsm if "DSM" in url else dtm)
        elif url.endswith("/collections?f=json"):
            body = json.dumps({"collections": [{"id": "lidar-composite-index"}]}).encode()
        elif "/items?" in url:
            body = json.dumps({"features": [{"properties": {"survey_year": "2019"}}]}).encode()
        else:
            raise AssertionError(f"unexpected request {url}")
        rec["bytes"] = len(body)
        self.log.append(rec)
        if stream_to:
            Path(stream_to).write_bytes(body)
            return {"record": rec, "body": None}
        return {"record": rec, "body": body}


class TestFetchBuildOffline(unittest.TestCase):
    def test_end_to_end(self):
        fake = FakeHttp()
        orig = sources.Polite
        sources.Polite = lambda **kw: fake
        try:
            with tempfile.TemporaryDirectory() as td:
                td = Path(td)
                sites = {"sites": [
                    {"id": "thorpe-marsh", "name": "Thorpe Marsh", "nation": "England", "lidar_source": "ea",
                     "lon": LON, "lat": LAT, "voltages_kv": [400], "site_commissioned_year": None},
                    {"id": "pembroke", "name": "Pembroke", "nation": "Wales", "lidar_source": "nrw",
                     "lon": -4.9894788, "lat": 51.6821618}]}
                (td / "sites.json").write_text(json.dumps(sites))
                (td / "work").mkdir()
                rc = cli.main(["fetch-build", "--sites", str(td / "sites.json"), "--out", str(td / "out"),
                               "--work", str(td / "work"), "--no-proj-network", "--strict", "--source", "ea-wcs"])
                self.assertEqual(rc, 0)
                rep = json.loads((td / "out" / "run-report.json").read_text())
                tm = rep["sites"]["thorpe-marsh"]
                self.assertEqual(tm["status"], "built", tm)
                self.assertEqual(rep["sites"]["pembroke"]["status"], "no_source_automated")
                m = json.loads((td / "out" / "thorpe-marsh" / "manifest.json").read_text())
                self.assertEqual(m["input_mode"], "dsm_dtm_rasters")
                self.assertEqual(m["footprint"]["osm_id"], 1001)
                self.assertEqual(m["survey"]["years"], [2019])
                # R5: whole lattice tiles, each product once, receipts with decoded hashes
                tiles = {i["tile_id"] for i in m["inputs"]}
                self.assertTrue(all(t.startswith("bng2048-") for t in tiles))
                self.assertEqual([c for c in fake.calls if "GetCapabilities" in c], [], "known coverage ids need no GetCapabilities")
                cov = [c for c in fake.calls if "GetCoverage" in c]
                self.assertEqual(len(cov), len(set(cov)), "a tile was asked for twice")
                self.assertEqual(len(cov), 2 * len(tiles))
                self.assertTrue(all(len(i["decoded_sha256"]) == 64 for i in m["inputs"]))
                # the building is a block of about 11 m
                self.assertAlmostEqual(m["stats"]["structure_height_m_p50"], 11.0, delta=0.5)
                cc = m["cross_check_osm"]
                self.assertEqual(cc["osm_buildings"], 2)
                self.assertEqual(cc["osm_buildings_seen"], 1)
                # towers: two seen (lower bounds), one with no signal
                tj = json.loads((td / "out" / "thorpe-marsh" / "towers.json").read_text())
                by = {t["osm_id"]: t for t in tj["towers"]}
                self.assertEqual(by[3001]["status"], "lidar_derived")
                self.assertAlmostEqual(by[3001]["h_m"], 47.0, delta=0.6)
                self.assertEqual(by[3002]["status"], "no_signal")
                self.assertIsNone(by[3002]["h_m"])
                self.assertAlmostEqual(by[3003]["h_m"], 52.0, delta=0.6)
                self.assertEqual(by[3004]["status"], "outside_tiles")
                self.assertEqual(by[3001]["line_voltages_kv"], [400])
                self.assertIn("towers.json", m["files"])
                self.assertEqual(cli.main(["verify", str(td / "out")]), 0)
                # request budget: EA host under the R5 cap
                ea = [c for c in fake.calls if "environment.data.gov.uk" in c]
                self.assertLessEqual(len(ea), 16)
        finally:
            sources.Polite = orig


def geotiff_bytes(a, e0, n1):
    """A north-up 1 m GeoTIFF whose top-left corner is (e0, n1) in BNG, as the Source Cooperative COGs are."""
    import tifffile
    b = io.BytesIO()
    tifffile.imwrite(b, a, extratags=[(33550, "d", 3, (1.0, 1.0, 0.0), False),
                                      (33922, "d", 6, (0.0, 0.0, 0.0, float(e0), float(n1), 0.0), False)])
    return b.getvalue()


class FakeSourceCoop(FakeHttp):
    """Serves the 5 km tile names round Thorpe Marsh as small GeoTIFFs covering 1,200 m round the site (cells outside
    them are no data, as at a coast); counts what is asked."""

    def request(self, url, data=None, headers=None, timeout=600, stream_to=None):
        if "data.source.coop" not in url:
            if "environment.data.gov.uk" in url:
                raise AssertionError(f"the EA service must not be contacted on the sourcecoop path: {url}")
            return super().request(url, data, headers, timeout, stream_to)
        self.calls.append(url)
        e0, n1 = E - 600.0, N + 600.0
        dsm, dtm = tile_arrays(e0, n1 - 1200.0, e0 + 1200.0, n1)
        if "FZ_DSM" in url:
            body = geotiff_bytes(dsm, e0, n1)
        elif "/DTM/" in url:
            body = geotiff_bytes(dtm, e0, n1)
        else:
            raise AssertionError(url)
        rec = {"url": url, "status": 200, "bytes": len(body)}
        self.log.append(rec)
        Path(stream_to).write_bytes(body)
        return {"record": rec, "body": None}


class TestSourceCoopPath(unittest.TestCase):
    def test_end_to_end_without_the_ea_service(self):
        fake = FakeSourceCoop()
        orig = sources.Polite
        sources.Polite = lambda **kw: fake
        try:
            with tempfile.TemporaryDirectory() as td:
                td = Path(td)
                sites = {"sites": [{"id": "thorpe-marsh", "name": "Thorpe Marsh", "nation": "England", "lidar_source": "ea",
                                    "lon": LON, "lat": LAT, "voltages_kv": [400], "site_commissioned_year": None}]}
                (td / "sites.json").write_text(json.dumps(sites)); (td / "work").mkdir()
                rc = cli.main(["fetch-build", "--sites", str(td / "sites.json"), "--out", str(td / "out"),
                               "--work", str(td / "work"), "--no-proj-network", "--strict"])
                self.assertEqual(rc, 0)
                rep = json.loads((td / "out" / "run-report.json").read_text())
                self.assertEqual(rep["sites"]["thorpe-marsh"]["status"], "built", rep["sites"]["thorpe-marsh"])
                self.assertNotIn("environment.data.gov.uk", rep["requests_per_host"])
                sc = [c for c in fake.calls if "data.source.coop" in c]
                self.assertEqual(len(sc), len(set(sc)), "a 5 km file was downloaded twice")
                self.assertTrue(any("SE60nw_DTM_1m.tif" in c for c in sc) and any("SE60nw_FZ_DSM_1m.tif" in c for c in sc), sc)
                m = json.loads((td / "out" / "thorpe-marsh" / "manifest.json").read_text())
                self.assertAlmostEqual(m["stats"]["structure_height_m_p50"], 11.0, delta=0.5)
                self.assertEqual(m["survey"]["years"], [])
                self.assertTrue(all(len(f["decoded_sha256"]) == 64 for i in m["inputs"] for f in i["files"] if "decoded_sha256" in f))
                self.assertEqual(cli.main(["verify", str(td / "out")]), 0)
                self.assertFalse(any(p.name.endswith(".tif") for p in (td / "work").rglob("*")), "5 km source files kept")
        finally:
            sources.Polite = orig

    def test_quadrant_names(self):
        self.assertEqual(cli._sc_quadrants((460000.0, 409000.0, 461000.0, 410000.0)), ["SE60nw"])
        self.assertEqual(cli._sc_quadrants((604200.0, 163900.0, 605000.0, 164100.0)), ["TR06sw"])
        self.assertEqual(cli._sc_quadrants((604900.0, 164900.0, 605100.0, 165100.0)), ["TR06ne", "TR06nw", "TR06se", "TR06sw"])


class TestR5Agreement(unittest.TestCase):
    """The pipeline and Grid Explorer's browser module (r5.mjs) must agree on one tile."""

    def test_measured_mask_and_receipt(self):
        a = np.full((4, 40), 7.5, np.float32)
        a[0, 2:20] = 0.0                     # 18 exact zeros in a row: not ground
        a[1, 2:10] = 0.0                     # 8 zeros: kept (a real 0 m cell run is short)
        a[2, 5] = -3.4028235e38              # EA nodata without a tag
        a[3, 7] = np.nan
        with tempfile.TemporaryDirectory() as td:
            import tifffile
            f = Path(td) / "t.tif"
            tifffile.imwrite(f, a)
            h, sha = sources.read_tiff_heights(f, (4, 40), with_receipt=True)
        self.assertTrue(np.isnan(h[0, 2:20]).all() and not np.isnan(h[0, 20:]).any())
        self.assertTrue((h[1, 2:10] == 0).all())
        self.assertTrue(np.isnan(h[2, 5]) and np.isnan(h[3, 7]))
        import hashlib
        self.assertEqual(sha, hashlib.sha256(np.ascontiguousarray(a, "<f4").tobytes()).hexdigest())

    def test_quick_host_gives_up_and_lidar_host_stops(self):
        t = {"now": 0.0}
        sleeps = []
        def sleep(x):
            sleeps.append(x); t["now"] += x
        err = lambda: urllib.error.HTTPError("u", 429, "busy", {}, None)
        responses = [err() for _ in range(10)]
        def opener(req, timeout):
            raise responses.pop(0)
        http = sources.Polite(40.0, 16, sleep=sleep, clock=lambda: t["now"], opener=opener)
        with self.assertRaises(sources.Refused):
            http.request("https://overpass-api.de/api/interpreter")
        self.assertEqual([x for x in sleeps if x >= 30], [30.0, 60.0])
        with self.assertRaises(sources.Refused):          # stopped for the run: no further request is made
            http.request("https://overpass-api.de/api/interpreter")
        self.assertEqual(len(http.log), 3)


class TestTowerPieces(unittest.TestCase):
    def test_r5_tiles(self):
        self.assertEqual(geo.r5_tiles((100.0, 100.0, 200.0, 200.0)), [(0, 0)])
        self.assertEqual(len(geo.r5_tiles((2000.0, 100.0, 2100.0, 200.0))), 2)
        self.assertEqual(len(geo.r5_tiles((2000.0, 2000.0, 2100.0, 2100.0))), 4)
        self.assertEqual(geo.r5_tiles((0.0, 0.0, 2048.0, 2048.0)), [(0, 0)])

    def test_sample_tower_bounds(self):
        dtm = np.full((60, 60), 10.0)
        dsm = dtm.copy()
        dsm[30, 30] = 10.0 + 250.0
        r = sample_tower(30.5, 29.5, dsm, dtm, 0.0, 60.0, 1.0)
        self.assertEqual(r["status"], "implausible")
        dsm[30, 30] = 10.0 + 120.0      # a river-crossing tower is tall but real
        self.assertEqual(sample_tower(30.5, 29.5, dsm, dtm, 0.0, 60.0, 1.0, last_return=False)["status"], "lidar_derived")
        dsm[30, 30] = 10.0 + 12.0
        self.assertEqual(sample_tower(30.5, 29.5, dsm, dtm, 0.0, 60.0, 1.0, kind="pole")["status"], "lidar_lower_bound")
        self.assertEqual(sample_tower(30.5, 29.5, dsm, dtm, 0.0, 60.0, 1.0)["status"], "no_signal")
        self.assertEqual(sample_tower(500.0, 500.0, dsm, dtm, 0.0, 60.0, 1.0)["status"], "outside_tiles")
        nan = np.full((60, 60), np.nan)
        self.assertEqual(sample_tower(30.5, 29.5, nan, dtm, 0.0, 60.0, 1.0)["status"], "no_data")

    def test_parse_network_only_towers_on_lines(self):
        doc = {"elements": [
            {"type": "way", "id": 1, "tags": {"power": "line", "voltage": "275000;132000"}, "nodes": [10, 11]},
            {"type": "node", "id": 10, "lon": 0, "lat": 0, "tags": {"power": "tower"}},
            {"type": "node", "id": 11, "lon": 0, "lat": 0, "tags": {"power": "pole"}},
            {"type": "node", "id": 12, "lon": 0, "lat": 0, "tags": {"power": "tower"}}]}
        net = parse_overpass_network(doc)
        self.assertEqual([t["osm_id"] for t in net["towers"]], [10, 11])
        self.assertEqual(net["towers"][0]["line_voltages_kv"], [132, 275])

    def test_cross_check_counts(self):
        cls = np.ones((20, 20), np.uint8)
        cls[2:6, 2:6] = 2
        inside = np.ones((20, 20), bool)
        b = [{"osm_id": 1, "ring": [[2, 14], [6, 14], [6, 18], [2, 18], [2, 14]]},
             {"osm_id": 2, "ring": [[10, 2], [14, 2], [14, 6], [10, 6], [10, 2]]}]
        r = osm_cross_check(cls, 0.0, 20.0, 1.0, inside, b, [{"osm_id": 3, "point": [4.0, 16.0]}])
        self.assertEqual((r["osm_buildings"], r["osm_buildings_seen"]), (2, 1))
        self.assertEqual(r["osm_equipment_with_structure"], 1)
        self.assertEqual(r["structure_cells_inside_osm_buildings"], 16)


if __name__ == "__main__":
    unittest.main()
