"""Retrieve official SSEN CKAN resource without authentication; fail closed."""
import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import pathlib
import time
import urllib.parse
import urllib.request
import urllib.error
import tempfile

RESOURCE = "336d9720-353c-49d3-8415-11e1cf4a85b9"
HOST = "https://ckan-prod.sse.datopian.com/api/3/action/"
CATALOGUE = "https://data.ssen.co.uk/dataset/ssen-substation-data"
REQUIRED = {"owner_name", "type", "class", "number", "status", "data_confidence",
            "fence_type", "operating_area", "locality", "location_x_m",
            "location_y_m", "location_x_mm", "location_y_mm"}


def request(action, **params):
    url = HOST + action + "?" + urllib.parse.urlencode(params)
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                "User-Agent": "Ventus-DataGridGB/1.0 (public-data acquisition)"})
            with urllib.request.urlopen(req, timeout=90) as response:
                result = json.load(response)
            if not result.get("success"):
                raise RuntimeError(f"CKAN rejected {action}: {result.get('error')}")
            return result["result"]
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)


def metadata():
    try:
        info = request("resource_show", id=RESOURCE)
        if info.get("id") != RESOURCE:
            raise RuntimeError("Resource metadata identity mismatch")
        return {k: info.get(k) for k in
                ("id", "name", "last_modified", "datastore_last_updated", "hash", "sha256", "url", "package_id")}
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403, 404):
            raise
        return {"id": RESOURCE, "metadata_unavailable_http": e.code}


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main():
    import duckdb
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=pathlib.Path)
    args = parser.parse_args()
    out = args.output
    if out.exists():
        raise RuntimeError("Refusing to overwrite output")
    before = metadata()
    first = request("datastore_search", resource_id=RESOURCE, limit=1, sort="_id asc")
    fields = first["fields"]
    names = [f["id"] for f in fields]
    if len(names) != len(set(names)) or not REQUIRED.issubset(names) or "_id" not in names:
        raise RuntimeError(f"Unexpected provider schema: {names}")
    expected = first["total"]
    if not isinstance(expected, int) or not 0 < expected <= 2_000_000 or first.get("total_was_estimated"):
        raise RuntimeError("No exact bounded positive total")
    print(f"SSEN source rows reported: {expected}", flush=True)
    with tempfile.TemporaryDirectory() as work:
        raw = pathlib.Path(work) / "records.ndjson"
        seen = set()
        previous = -1
        with raw.open("w", encoding="utf-8", newline="\n") as file:
            offset = 0
            while offset < expected:
                page = request("datastore_search", resource_id=RESOURCE, limit=5000, offset=offset, sort="_id asc")
                if page.get("total") != expected or page.get("total_was_estimated") or page["fields"] != fields:
                    raise RuntimeError("Source changed during retrieval")
                records = page["records"]
                if not records or len(records) > expected-offset:
                    raise RuntimeError("Incomplete pagination")
                for record in records:
                    if set(record) != set(names):
                        raise RuntimeError("Record schema changed")
                    identity = record["_id"]
                    if not isinstance(identity, int) or identity <= previous or identity in seen:
                        raise RuntimeError("Invalid, repeated or unordered CKAN identity")
                    previous = identity
                    seen.add(identity)
                    file.write(json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n")
                offset += len(records)
                if offset % 25000 == 0 or offset == expected:
                    print(f"Fetched {offset}/{expected}", flush=True)
                time.sleep(0.2)
        final = request("datastore_search", resource_id=RESOURCE, limit=1, sort="_id asc")
        after = metadata()
        if before != after or final["total"] != expected or final["fields"] != fields or final["records"] != first["records"]:
            raise RuntimeError("Source changed during capture")
        if len(seen) != expected:
            raise RuntimeError("Row closure failed")
        # Use explicit CKAN types, preserving text IDs and leading zeros.
        sqltypes = {"int": "BIGINT", "int4": "BIGINT", "int8": "BIGINT", "integer": "BIGINT",
                    "bigint": "BIGINT", "numeric": "DOUBLE", "float": "DOUBLE",
                    "float8": "DOUBLE", "double": "DOUBLE", "double precision": "DOUBLE",
                    "text": "VARCHAR", "string": "VARCHAR", "varchar": "VARCHAR",
                    "bool": "BOOLEAN", "boolean": "BOOLEAN", "timestamp": "VARCHAR",
                    "date": "VARCHAR"}
        columns = {}
        for field in fields:
            kind = field["type"].lower()
            if kind not in sqltypes:
                raise RuntimeError(f"Unrecognised CKAN type: {kind}")
            columns[field["id"]] = sqltypes[kind]
        db = duckdb.connect()
        db.execute("SET threads=1")
        db.execute("CREATE TABLE source AS SELECT * FROM read_json(?, format='newline_delimited', columns=?)", [str(raw), columns])
        count, unique, unplaced = db.execute(
            "SELECT count(*), count(DISTINCT _id), count(*) FILTER (WHERE location_x_m IS NULL OR location_y_m IS NULL OR NOT isfinite(location_x_m) OR NOT isfinite(location_y_m)) FROM source").fetchone()
        if count != expected or unique != expected:
            raise RuntimeError("Parquet input row closure failed")
        # Spatial locality only; source CRS is not inferred by this acquisition.
        out.mkdir(parents=True)
        parquet = out / "ssen_substations.parquet"
        ordered = """SELECT * FROM source ORDER BY
            floor(location_x_m / 10000) NULLS LAST,
            floor(location_y_m / 10000) NULLS LAST, _id"""
        db.execute("COPY (" + ordered + ") TO '" + str(parquet).replace("'", "''") +
                   "' (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 8192)")
        actual = db.execute("SELECT count(*), count(DISTINCT _id) FROM read_parquet(?)", [str(parquet)]).fetchone()
        if actual != (expected, expected):
            raise RuntimeError("Written Parquet closure failed")
        # Full bidirectional row comparison verifies no changed/dropped data.
        mismatches = db.execute(
            "SELECT count(*) FROM ((SELECT * FROM source EXCEPT ALL SELECT * FROM read_parquet(?)) UNION ALL (SELECT * FROM read_parquet(?) EXCEPT ALL SELECT * FROM source))",
            [str(parquet), str(parquet)]).fetchone()[0]
        if mismatches:
            raise RuntimeError("Parquet contents differ from source")
        owners = db.execute("SELECT owner_name,count(*) FROM source GROUP BY 1 ORDER BY 1").fetchall()
        manifest = {"schema": "data-grid-gb.ssen-substations.v1",
            "publisher": "SSEN Distribution", "catalogue": CATALOGUE,
            "resource_id": RESOURCE, "api": HOST + "datastore_search",
            "licence": "CC BY 4.0", "licence_url": "https://creativecommons.org/licenses/by/4.0/",
            "retrieved_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source_metadata": before, "source_fields": fields, "source_rows": expected,
            "distinct_ckan_rows": unique, "unplaced_or_nonfinite_rows": unplaced,
            "owner_counts": owners, "source_ndjson_sha256": sha(raw),
            "coordinate_note": "Original provider X/Y metre and millimetre coordinates; CRS not independently confirmed.",
            "row_order": "10km source-coordinate cells, then CKAN _id",
            "acquisition_note": "Ordered pagination and beginning/end checks; no transaction-wide snapshot guarantee from CKAN.",
            "artifacts": [{"path": parquet.name, "bytes": parquet.stat().st_size, "sha256": sha(parquet)}],
            "verification": {"row_count": actual[0], "distinct_ids": actual[1], "bidirectional_difference_rows": mismatches}}
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(manifest, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
