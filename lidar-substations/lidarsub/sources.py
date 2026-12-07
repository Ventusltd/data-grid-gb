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
            "dsm": "LIDAR Composite DSM (last return) 1 m, WCS",
            "dtm": "LIDAR Composite DTM 1 m, WCS",
        },
        "catalogue": "https://environment.data.gov.uk/backend/catalog/api/tiles/collections/survey/search",
        "wcs": {
            "dtm": "https://environment.data.gov.uk/spatialdata/lidar-composite-digital-terrain-model-dtm-1m/wcs",
            "dsm": "https://environment.data.gov.uk/spatialdata/lidar-composite-digital-surface-model-last-return-dsm-1m/wcs",
        },
        "survey_index": "https://environment.data.gov.uk/spatialdata/survey-index-files/ogc/features/v1",
        "wcs_coverage_hint": {"dtm": "13787b9a-26a4-4775-8523-806d13af58fc__Lidar_Composite_Elevation_DTM_1m"},
        "licence": "OGL-3.0",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains Environment Agency information (c) Environment Agency and/or database right",
        "nominal": {"resolution_m": 1.0, "points_per_m2": "about 1 (published 1 m product; measured per site)",
                    "vertical_rmse_m": 0.15},
        "automated": True,
    },
    "nrw": {
        "publisher": "Natural Resources Wales",
        "nation": "Wales",
        "products": {"dsm": "NRW LiDAR DSM 1 m", "dtm": "NRW LiDAR DTM 1 m", "point_cloud": "NRW LiDAR point cloud"},
        "portal": "https://datamap.gov.wales/",
        "licence": "OGL-3.0",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains Natural Resources Wales information (c) Natural Resources Wales and database right",
        "automated": False,
        "why_not": "no machine endpoint confirmed yet; a tile placed by hand under --points or --dsm/--dtm is used",
    },
    "srsp": {
        "publisher": "Scottish Government, Scottish Remote Sensing Portal",
        "nation": "Scotland",
        "products": {"point_cloud": "Scottish Public Sector LiDAR phases 1-6 (LAZ), where flown"},
        "portal": "https://remotesensingdata.gov.scot/",
        "listing": "https://srsp-open-data.s3.amazonaws.com/?list-type=2&prefix=lidar/&delimiter=/",
        "licence": "OGL-3.0 (per phase; confirm on the portal for each tile)",
        "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "attribution": "Contains public sector information licensed under the Open Government Licence v3.0 "
                       "(Scottish Remote Sensing Portal)",
        "automated": False,
        "why_not": "coverage is by phase and patchy; the workflow records the listing as evidence first",
    },
}
OSM = {"publisher": "OpenStreetMap contributors", "licence": "ODbL-1.0",
       "licence_url": "https://opendatacommons.org/licenses/odbl/1-0/",
       "attribution": "(c) OpenStreetMap contributors", "overpass": "https://overpass-api.de/api/interpreter"}


class Refused(RuntimeError):
    pass


class Polite:
    """One request at a time; >= min_interval s between requests to the same host; at most `cap` requests per
    host per run; on 403/429 wait 5 min, doubling to 1 h, then stop for a person."""

    def __init__(self, min_interval: float = 40.0, cap: int = 16, sleep=time.sleep, clock=time.monotonic,
                 opener=None):
        self.min_interval, self.cap = min_interval, cap
        self.sleep, self.clock = sleep, clock
        self.last: dict[str, float] = {}
        self.count: dict[str, int] = {}
        self.log: list[dict] = []
        self.opener = opener or urllib.request.urlopen

    def request(self, url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 600,
                stream_to: Path | None = None) -> dict:
        host = urllib.parse.urlparse(url).netloc
        backoff = 300.0
        transient = 0
        while True:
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
                    if backoff > 3600:
                        raise Refused(f"{host} refused after the 1-hour pause; a person must restart") from e
                    self.sleep(backoff)
                    backoff *= 2
                    continue
                raise


# ------------------------------------------------------------------ OSM footprints
def overpass_footprint(http: Polite, lon: float, lat: float, radius_m: int = 600) -> dict | None:
    """The mapped power=substation polygon containing the point, else the largest within radius. WGS84 rings."""
    q = (f'[out:json][timeout:60];(way["power"="substation"](around:{radius_m},{lat},{lon});'
         f'relation["power"="substation"](around:{radius_m},{lat},{lon}););out geom meta;')
    res = http.request(OSM["overpass"], data=urllib.parse.urlencode({"data": q}).encode(),
                       headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=120)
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


def read_tiff_heights(path: Path, expect_shape: tuple[int, int]) -> np.ndarray:
    """Float heights from a GeoTIFF; GDAL_NODATA, and implausible values, become NaN. Never 0 for unknown."""
    import tifffile
    with tifffile.TiffFile(path) as t:
        page = t.pages[0]
        a = page.asarray().astype(np.float64)
        tag = page.tags.get(42113)
        nod = float(tag.value) if tag is not None else None
    if a.shape != expect_shape:
        raise ValueError(f"WCS returned {a.shape}, expected {expect_shape}; refusing to guess the georeference")
    bad = ~np.isfinite(a) | (a < -500) | (a > 1500)
    if nod is not None:
        bad |= a == nod
    return np.where(bad, np.nan, a)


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
