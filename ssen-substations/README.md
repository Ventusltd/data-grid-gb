# SSEN substation register

Official source: [SSEN Substation Data](https://data.ssen.co.uk/dataset/ssen-substation-data), SSEN Distribution, SEPD and SHEPD licence areas, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Resource ID `336d9720-353c-49d3-8415-11e1cf4a85b9`. Source publication frequency: weekly.

This is an acquisition-only project, independent of UKPN and GridAtlas V9.203. No map layer is enabled by this folder. The catalogue historically reported 267,447 records; this is a reference, not a required current count or distinct substation count.

Run `python -m pip install duckdb==1.3.2` then `python ssen-substations/fetch.py --output /tmp/ssen-register`. The GitHub workflow validates the full retrieval, publishes only a new immutable snapshot folder and does not modify existing datasets. No secret is required by the script; if the official endpoint denies access, it fails without publishing partial records. A manually downloaded authorised CSV can be handled separately.

The Parquet retains the provider fields including original X/Y metre and millimetre coordinates. These are not WGS84 coordinates; confirm the source CRS before transformation. Sorting by 10 km X/Y cells provides locality for future bounded queries without any consumer-side full GeoJSON. No records are deduplicated or filtered by voltage/status. The manifest records observed counts, field types, source provenance, coordinate-null counts and file hashes. A folder containing only this README and script is not evidence of successful acquisition; consult Actions and the snapshot manifest.
