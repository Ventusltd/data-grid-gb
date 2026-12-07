"""Fetching, by the estate's site-tile rule R5 (ventus-grid-engine docs/site-tile.md): only where a site is,
one request at a time, at least 40 s apart per host, a per-run cap, back-off on refusal, no bulk mirror.

Runs on GitHub Actions. The agent shell that wrote this could not reach these hosts (proxy refusal), so the
endpoints below are exercised for the first time by the workflow; every request and response is recorded so a
wrong endpoint shows up as evidence, not as an empty model.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

UA = "data-grid-gb-lidarsub/0.1 (GitHub Actions; public open-data acquisition)"

# One card per source. Licence and attribution are copied into every manifest that uses the source.
SOURCES = {
    "ea": {
        "publisher": "Environment Agency",
        "nation": "England",
        "products": {
            "point_cloud": "National LIDAR Programme point cloud (LAZ), via the EA survey catalogue",
            "dsm": "LIDAR Composite First Return DSM 1 m, WCS",
            "dsm_last": "LIDAR Composite DSM (last return) 1 m, WCS",
            "dtm": "LIDAR Composite DTM 1 m, WCS",
        },
        "catalogue": "https://environment.data.gov.uk/backend/catalog/api/tiles/collections/survey/search",
        "wcs": {
            "dtm": "https://environment.data.gov.uk/spatialdata/lidar-composite-digital-terrain-model-dtm-1m/wcs",
            "dsm": "https://environment.data.gov.uk/spatialdata/lidar-composite-digital-surface-model-first-return-dsm-1m/wcs",
            "dsm_last": "https://environment.data.gov.uk/spatialdata/lidar-composite-digital-surface-model-last-return-dsm-1m/wcs",
        },
        "survey_index": "https://environment.data.gov.uk/spatialdata/survey-index-files/ogc/features/v1",
        # Coverage ids and envelopes from the services' GetCapabilities, as recorded in Grid Explorer's
        # mod/lidar-stream/r5.mjs (globalgrid2050@dafbee5a; DSM checked 27 Sept 2026). With an id known, no
        # GetCapabilities request is spent; a refused id falls back to asking the service.
        "wcs_coverage_hint": {"dtm": "13787b9a-26a4-4775-8523-806d13af58fc__Lidar_Composite_Elevation_DTM_1m",
                              "dsm": "df4e3ec3-315e-48aa-aaaf-b5ae74d7b2bb__Lidar_Composite_Elevation_FZ_DSM_1m"},
        "wcs_envelope": {"dtm": (80000, 4000, 656000, 665000), "dsm": (133000, 11000, 656000, 657601)},
        # The same EA composite products as cloud-optimised GeoTIFFs on Source Cooperative (rebalance-earth/ea-dem,
        # OGL v3 redistribution), one file per OS 5 km tile; cosmic's lidar-tr06 workflow read the DTM from here on
        # 7 Dec 2026 (run 47726047913). Not the EA's own service, so a refusal there does not touch this host.
        "sourcecoop": {"base": "https://data.source.coop/rebalance-earth/ea-dem/",
                       "dtm": "DTM/DEFLATE/{tile}_DTM_1m.tif", "dsm": "FZ_DSM/DEFLATE/{tile}_FZ_DSM_1m.tif"},
        "licence": "OGL-3.0",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains Environment Agency information (c) Environment Agency and/or database right",
        "nominal": {"resolution_m": 1.0, "points_per_m2": "about 1 (published 1 m product; measured per site)",
                    "vertical_rmse_m": 0.15},
        "automated": True,
    },
    "nrw": {
        "publisher": "Welsh Government / Natural Resources Wales",
        "nation": "Wales",
        "products": {"dsm": "Welsh Government LiDAR DSM 1 m (2020-2023 capture)", "dtm": "Welsh Government LiDAR DTM 1 m (2020-2023 capture)"},
        "portal": "https://datamap.gov.wales/layers/geonode:welsh_government_lidar_tile_catalogue_2020_2023",
        # tile catalogue with download links, one WFS request per site (EPSG:27700); earlier captures:
        # geonode:nrw_lidar_tile_catalogue_archive
        "catalogue_wfs": "https://datamap.gov.wales/geoserver/ows?service=WFS&version=1.0.0&request=GetFeature"
                         "&typename=geonode%3Awelsh_government_lidar_tile_catalogue_2020_2023&outputFormat=json"
                         "&srs=EPSG%3A27700&srsName=EPSG%3A27700",
        "licence": "OGL-3.0",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains Welsh Government and Natural Resources Wales information licensed under the Open "
                       "Government Licence v3.0",
        "automated": False,
        "why_not": "the Welsh Government tile catalogue (WFS above, DTM/DSM 1 m, OGL v3) gives download links per tile, "
                   "but its link fields and file format are not yet read by this pipeline; a tile URL found there can "
                   "be passed through manual_urls",
    },
    "srsp": {
        "publisher": "Scottish Government, Scottish Remote Sensing Portal",
        "nation": "Scotland",
        "products": {"dsm": "LiDAR for Scotland DSM (GeoTIFF/COG), by phase, where flown",
                     "dtm": "LiDAR for Scotland DTM (GeoTIFF/COG), by phase, where flown"},
        "portal": "https://remotesensingdata.gov.scot/data#/list",
        # AWS Registry of Open Data: s3://srsp-open-data (eu-west-2), anonymous listing
        "listing": "https://srsp-open-data.s3.eu-west-2.amazonaws.com/?list-type=2&prefix=lidar/&delimiter=/",
        "licence": "OGL-3.0, except the phase 2 LAZ point clouds (non-commercial government licence: never used here)",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains public sector information licensed under the Open Government Licence v3.0 "
                       "(Scottish Remote Sensing Portal)",
        "automated": False,
        "why_not": "coverage is by phase and patchy and the bucket layout is not yet read by this pipeline; the phase 2 "
                   "LAZ files are not open (non-commercial) and must not be used",
    },
}
OSM = {"publisher": "OpenStreetMap contributors", "licence": "ODbL-1.0",
       "licence_url": "https://opendatacommons.org/licenses/odbl/1-0/",
       "attribution": "(c) OpenStreetMap contributors", "overpass": "https://overpass-api.de/api/interpreter",
       # public Overpass instances listed on the OSM wiki, tried in order when one cannot be reached or refuses (run
       # 47738562099: overpass-api.de answered "Network is unreachable" to all three requests)
       "overpass_mirrors": ["https://overpass-api.de/api/interpreter",
                            "https://overpass.private.coffee/api/interpreter",
                            "https://overpass.kumi.systems/api/interpreter"]}
QUICK_HOSTS = ("overpass-api.de", "overpass.private.coffee", "overpass.kumi.systems")


class Refused(RuntimeError):
    pass


class Polite:
    """One request at a time; >= min_interval s between requests to the same host; at most `cap` requests per
    host per run; on 403/429 wait 5 min, doubling to 1 h, then stop that host for the rest of the run (rule R5: a
    person restarts it). Hosts in `quick` (OpenStreetMap's Overpass, not a LiDAR service) wait 30 s then 60 s on a
    refusal and are then given up for the run, so one busy mirror cannot hold the whole run for hours."""

    def __init__(self, min_interval: float = 40.0, cap: int = 16, sleep=time.sleep, clock=time.monotonic,
                 opener=None, quick: tuple = QUICK_HOSTS):
        self.min_interval, self.cap, self.quick = min_interval, cap, quick
        self.stopped: dict[str, str] = {}
        self.sleep, self.clock = sleep, clock
        self.last: dict[str, float] = {}
        self.count: dict[str, int] = {}
        self.log: list[dict] = []
        self.opener = opener or urllib.request.urlopen

    def request(self, url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 600,
                stream_to: Path | None = None) -> dict:
        host = urllib.parse.urlparse(url).netloc
        quick = any(host.endswith(q) for q in self.quick)
        backoff, backoff_max = (30.0, 60.0) if quick else (300.0, 3600.0)
        transient = 0
        while True:
            if host in self.stopped:
                raise Refused(f"{host} stopped for this run: {self.stopped[host]}")
            if self.count.get(host, 0) >= self.cap:
                raise Refused(f"per-run cap of {self.cap} requests to {host} reached; remaining work is listed, "
                              "not guessed")
            wait = self.last.get(host, -1e18) + self.min_interval - self.clock()
            if wait > 0:
                self.sleep(wait)
            self.count[host] = self.count.get(host, 0) + 1
            self.last[host] = self.clock()
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})},
                                         method="POST" if data is not None else "GET")
            rec = {"url": url, "method": req.get_method(), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            try:
                h = hashlib.sha256()
                n = 0
                body = io.BytesIO()
                with self.opener(req, timeout=timeout) as r:
                    rec["status"] = getattr(r, "status", 200)
                    sink = open(stream_to, "wb") if stream_to else body
                    try:
                        while True:
                            b = r.read(1 << 20)
                            if not b:
                                break
                            sink.write(b)
                            h.update(b)
                            n += len(b)
                    finally:
                        if stream_to:
                            sink.close()
                rec.update(bytes=n, sha256=h.hexdigest())
                self.log.append(rec)
                return {"record": rec, "body": None if stream_to else body.getvalue()}
            except urllib.error.HTTPError as e:
                rec["status"] = e.code
                self.log.append(rec)
                if e.code in (500, 502, 503, 504) and transient < 2:
                    transient += 1
                    self.sleep(60.0 * transient)
                    continue
                if e.code in (403, 429):
                    if backoff > backoff_max:
                        why = f"HTTP {e.code} after a {int(backoff_max)} s pause"
                        self.stopped[host] = why
                        raise Refused(f"{host} refused ({why}); stopped for this run, a person must restart") from e
                    self.sleep(backoff)
                    backoff *= 2
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                rec.update(status=None, error=f"{type(e).__name__}: {e}")
                self.log.append(rec)                 # counted against the host like any other request
                raise


# ------------------------------------------------------------------ OSM footprints
def overpass_post(http: Polite, query: str, timeout: int = 180) -> dict:
    """POST one Overpass query to the public instances in turn until one answers. Each attempt is a request to that
    instance's host (counted, paced and backed off by Polite). Returns {'record', 'body', 'tried'}."""
    tried, last = [], None
    for url in OSM["overpass_mirrors"]:
        try:
            res = http.request(url, data=urllib.parse.urlencode({"data": query}).encode(),
                               headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=timeout)
            res["tried"] = tried + [url]
            return res
        except Exception as e:  # noqa: BLE001 - the next instance is tried; the reasons are kept
            tried.append(url)
            last = e
    raise RuntimeError(f"no Overpass instance answered ({', '.join(tried)}): {type(last).__name__}: {last}")


def overpass_footprint(http: Polite, lon: float, lat: float, radius_m: int = 600) -> dict | None:
    """The mapped power=substation polygon containing the point, else the largest within radius. WGS84 rings."""
    q = (f'[out:json][timeout:60];(way["power"="substation"](around:{radius_m},{lat},{lon});'
         f'relation["power"="substation"](around:{radius_m},{lat},{lon}););out geom meta;')
    res = overpass_post(http, q, timeout=120)
    return pick_footprint(json.loads(res["body"]), lon, lat, res["record"])


def pick_footprint(doc: dict, lon: float, lat: float, record: dict | None = None) -> dict | None:
    from .geo import points_in_polygon, ring_area
    cands = []
    for el in doc.get("elements", []):
        rings = []
        if el.get("type") == "way" and el.get("geometry"):
            rings = [[[p["lon"], p["lat"]] for p in el["geometry"]]]
        elif el.get("type") == "relation":
            rings = [[[p["lon"], p["lat"]] for p in m.get("geometry", [])]
                     for m in el.get("members", []) if m.get("role") == "outer" and m.get("geometry")]
        rings = [r for r in rings if len(r) >= 4]
        if not rings:
            continue
        inside = bool(points_in_polygon(np.array([lon]), np.array([lat]), rings)[0])
        area = sum(ring_area(r) for r in rings)
        cands.append((inside, area, el, rings))
    if not cands:
        return None
    cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
    inside, _, el, rings = cands[0]
    return {"rings_wgs84": rings, "source": "OpenStreetMap", "osm_type": el["type"], "osm_id": el["id"],
            "osm_version": el.get("version"), "osm_timestamp": el.get("timestamp"),
            "tags": {k: v for k, v in (el.get("tags") or {}).items() if k in ("name", "voltage", "operator", "power")},
            "contains_site_point": inside, "request": record, "licence": OSM["licence"],
            "attribution": OSM["attribution"]}


# ------------------------------------------------------------------ EA
def ea_catalogue(http: Polite, rings_wgs84: list) -> dict:
    """Ask the EA survey catalogue which tiles and products cover a polygon. Raw response kept as evidence."""
    body = json.dumps({"type": "Polygon", "coordinates": rings_wgs84}).encode()
    res = http.request(SOURCES["ea"]["catalogue"], data=body, headers={"Content-Type": "application/geo+json"},
                       timeout=120)
    return {"record": res["record"], "json": json.loads(res["body"])}


def ea_point_cloud_choices(catalogue_json) -> list[dict]:
    """Point-cloud products from a catalogue answer, newest first. Tolerant of shape; empty if none recognised."""
    out = []
    for r in (catalogue_json.get("results") if isinstance(catalogue_json, dict) else catalogue_json) or []:
        prod = json.dumps(r.get("product", r)).lower()
        uri = r.get("uri") or r.get("url") or ""
        if "point" in prod and "cloud" in prod and uri:
            year = r.get("year", {})
            year = year.get("label") or year.get("id") if isinstance(year, dict) else year
            tile = r.get("tile", {})
            tile = tile.get("id") or tile.get("label") if isinstance(tile, dict) else tile
            pid = r.get("product", {}).get("id") if isinstance(r.get("product"), dict) else str(r.get("product"))
            out.append({"uri": uri, "year": str(year) if year is not None else None, "tile": tile, "product": pid})
    out.sort(key=lambda d: (("national_lidar_programme" in (d["product"] or "")), d["year"] or ""), reverse=True)
    return out


def extract_laz(path: Path, dest: Path) -> list[Path]:
    """A download may be a .laz or a .zip of them. Only .laz/.las members are written, by base name only."""
    if not zipfile.is_zipfile(path):
        return [path]
    out = []
    with zipfile.ZipFile(path) as z:
        for m in z.infolist():
            name = Path(m.filename).name
            if m.is_dir() or not re.fullmatch(r"[A-Za-z0-9_.\-]+\.(laz|las)", name, re.I):
                continue
            target = dest / name
            with z.open(m) as src, open(target, "wb") as dst:
                while True:
                    b = src.read(1 << 20)
                    if not b:
                        break
                    dst.write(b)
            out.append(target)
    return out


_COVERAGE_CACHE: dict = {}


def wcs_coverage_id(http: Polite, base: str, want: str, hint: str | None = None) -> str:
    """CoverageId from GetCapabilities, asked once per base per run (rule R5: no repeated requests)."""
    key = (base, want)
    if key not in _COVERAGE_CACHE:
        _COVERAGE_CACHE[key] = _wcs_coverage_id(http, base, want, hint)
    return _COVERAGE_CACHE[key]


def _wcs_coverage_id(http: Polite, base: str, want: str, hint: str | None = None) -> str:
    res = http.request(f"{base}?service=WCS&version=2.0.1&request=GetCapabilities", timeout=120)
    ids = re.findall(r"<wcs:CoverageId>([^<]+)</wcs:CoverageId>", res["body"].decode("utf-8", "replace"))
    for i in ids:
        if want.lower() in i.lower():
            return i
    if hint and hint in ids:
        return hint
    raise RuntimeError(f"no coverage matching {want!r} at {base} (found {ids[:5]})")


def wcs_box(http: Polite, base: str, coverage: str, bb: tuple[float, float, float, float], dest: Path) -> dict:
    url = (f"{base}?service=WCS&version=2.0.1&request=GetCoverage&CoverageId={coverage}&format=image/tiff"
           f"&subset=E({bb[0]:.0f},{bb[2]:.0f})&subset=N({bb[1]:.0f},{bb[3]:.0f})")
    return http.request(url, stream_to=dest)["record"]


ZERO_RUN = 16


def measured_mask(a: np.ndarray, nodata: float | None) -> np.ndarray:
    """R5 rule 10, as Grid Explorer's r5.mjs measuredMask: non-finite, the nodata value, < -1e30 or > 1e5 is not
    ground; without a nodata tag, a run of 16 or more exact zeros along a row is not ground either. Never 0 m."""
    good = np.isfinite(a) & (a >= -1e30) & (a <= 1e5)
    if nodata is not None:
        good &= a != nodata
    else:
        z = a == 0
        for r in np.flatnonzero(z.any(axis=1)):
            row = z[r]
            edges = np.flatnonzero(np.diff(np.concatenate(([0], row.astype(np.int8), [0]))))
            for s0, s1 in zip(edges[::2], edges[1::2]):
                if s1 - s0 >= ZERO_RUN:
                    good[r, s0:s1] = False
    return good


def read_tiff_heights(path: Path, expect_shape: tuple[int, int], with_receipt: bool = False):
    """Heights from a WCS GeoTIFF: cells that are not measured ground become NaN (never 0). With with_receipt, also
    the receipt hash of the decoded cells exactly as r5.mjs cellSha256 takes it: Float32, little-endian, rows north to
    south, before any masking, so a browser and this pipeline agree on one tile."""
    import tifffile
    with tifffile.TiffFile(path) as t:
        page = t.pages[0]
        raw = page.asarray()
        tag = page.tags.get(42113)
        nod = None
        if tag is not None:
            try:
                nod = float(str(tag.value).strip("\x00 "))
            except ValueError:
                nod = None
    if raw.shape != expect_shape:
        raise ValueError(f"WCS returned {raw.shape}, expected {expect_shape}; refusing to guess the georeference")
    raw32 = np.ascontiguousarray(raw, dtype="<f4")
    a = raw32.astype(np.float64)
    out = np.where(measured_mask(a, nod), a, np.nan)
    if with_receipt:
        return out, hashlib.sha256(raw32.tobytes()).hexdigest()
    return out


def decoded_sha256(*arrays: np.ndarray) -> str:
    """SHA-256 over decoded values (rule R5): a change of file encoding is not a change of source."""
    h = hashlib.sha256()
    for a in arrays:
        h.update(np.ascontiguousarray(a).tobytes())
    return h.hexdigest()


_SURVEY_COLLECTIONS: dict = {}


def ea_survey_years(http: Polite, bb_wgs84: tuple[float, float, float, float]) -> dict:
    """Best effort: survey years under a box from the EA survey index (OGC API Features). Never fatal.
    Returns {'years': [...], 'evidence': {...}}; years stay empty (unknown) when nothing can be read."""
    base = SOURCES["ea"]["survey_index"]
    ev: dict = {"base": base}
    try:
        if "ids" not in _SURVEY_COLLECTIONS:
            res = http.request(f"{base}/collections?f=json", headers={"Accept": "application/json"}, timeout=120)
            cols = json.loads(res["body"]).get("collections", [])
            _SURVEY_COLLECTIONS["ids"] = [c.get("id") for c in cols if c.get("id")]
            _SURVEY_COLLECTIONS["record"] = res["record"]
        ids = _SURVEY_COLLECTIONS["ids"]
        ev["collections"] = ids[:40]
        pick = [i for i in ids if re.search(r"lidar", i, re.I) and re.search(r"composite|dsm|national", i, re.I)]
        pick = pick or [i for i in ids if re.search(r"lidar", i, re.I)]
        if not pick:
            ev["why"] = "no LiDAR collection in the survey index"
            return {"years": [], "evidence": ev}
        cid = pick[0]
        bbs = ",".join(f"{v:.6f}" for v in bb_wgs84)
        res = http.request(f"{base}/collections/{urllib.parse.quote(cid)}/items?f=json&limit=50&bbox={bbs}",
                           headers={"Accept": "application/geo+json"}, timeout=120)
        feats = json.loads(res["body"]).get("features", [])
        years = set()
        props_seen = []
        for f in feats:
            pr = f.get("properties", {}) or {}
            props_seen.append({k: pr[k] for k in list(pr)[:12]})
            for k, v in pr.items():
                if re.search(r"year|date|flown|survey", k, re.I):
                    m = re.search(r"(19|20)\d\d", str(v))
                    if m:
                        years.add(int(m.group(0)))
        ev.update(collection=cid, request=res["record"], features=len(feats), sample_properties=props_seen[:3])
        return {"years": sorted(years), "evidence": ev}
    except Exception as e:  # noqa: BLE001 - recorded; unknown stays unknown
        ev["error"] = f"{type(e).__name__}: {e}"
        return {"years": [], "evidence": ev}


def read_geotiff_window(path: Path, box: tuple[float, float, float, float]):
    """Cells of a north-up 1 m GeoTIFF inside box (e0, n0, e1, n1), placed on a box-sized grid (NaN outside the file
    and where not measured ground). The georeference is read from the file's own tags (ModelPixelScale 33550,
    ModelTiepoint 33922), never assumed. Returns (array, receipt hash of the file's decoded cells, file box)."""
    import tifffile
    with tifffile.TiffFile(path) as t:
        page = t.pages[0]
        scale = page.tags.get(33550)
        tie = page.tags.get(33922)
        if scale is None or tie is None:
            raise ValueError(f"{path.name}: no GeoTIFF georeference tags; refusing to guess where it lies")
        sx, sy = float(scale.value[0]), float(scale.value[1])
        if abs(sx - 1.0) > 1e-6 or abs(sy - 1.0) > 1e-6:
            raise ValueError(f"{path.name}: cell size {sx} x {sy} m, expected 1 m")
        i, j, _, x, y, _ = (float(v) for v in tie.value[:6])
        x0, y1 = x - i * sx, y + j * sy
        raw = page.asarray()
        tag = page.tags.get(42113)
        nod = None
        if tag is not None:
            try:
                nod = float(str(tag.value).strip("\x00 "))
            except ValueError:
                nod = None
    raw32 = np.ascontiguousarray(raw, dtype="<f4")
    receipt = hashlib.sha256(raw32.tobytes()).hexdigest()
    h, w = raw32.shape
    fbox = (x0, y1 - h, x0 + w, y1)
    e0, n0, e1, n1 = box
    out = np.full((int(round(n1 - n0)), int(round(e1 - e0))), np.nan, dtype=np.float64)
    c0, c1 = max(0, int(round(e0 - x0))), min(w, int(round(e1 - x0)))
    r0, r1 = max(0, int(round(y1 - n1))), min(h, int(round(y1 - n0)))
    if c1 > c0 and r1 > r0:
        part = raw32[r0:r1, c0:c1].astype(np.float64)
        part = np.where(measured_mask(part, nod), part, np.nan)
        oc, orow = int(round(x0 + c0 - e0)), int(round(n1 - (y1 - r0)))
        out[orow:orow + (r1 - r0), oc:oc + (c1 - c0)] = part
    return out, receipt, fbox
