# site-imagery: dated views of a 5 x 5 km box round an REPD project

Construction progress and site conditions from free satellite pictures, keyed by REPD id, for Drone View's
"construction view" and the site-conditions views on arrival (Neural Link SAT-1; owner addenda 63 and 64).
Every view is **dated, sourced and additive**, and none is live.

## The honest frame
- **Copernicus Sentinel-2 L2A** is free and frequent, with 10 m pixels and a pass about every 5 days when cloud
  allows. A solar farm's rows, compounds and tracks show as patterns, not as individual panels.
- **Esri World Imagery Wayback** is sharp but irregularly dated. A release date is a *publish* date; the capture date
  comes from that release's metadata. Wayback tiles are listed and shown from Esri at view time, and never copied here.
- **Copernicus Sentinel-1 radar** sees through cloud. Calm water shows dark, but so do smooth surfaces and radar
  shadow, so the water layer is an estimate.
- **Environment Agency flood zones** are planning context, not an event. **Warnings and river levels** here are a
  snapshot with its time ("as of"). They are live only when a viewer reads the EA API itself, each value with its time.
- A fresh very-high-resolution scan on demand (tasking Maxar, Planet or Airbus) is paid and needs the owner's own
  account and licence. Nothing here buys or tasks anything, and no account, key or secret is used.

## What one site produces (`<out>/<site-id>/`)
| file | what |
|---|---|
| `s2/s2-YYYYMMDD.png` | true colour on the box's BNG grid (10 m, 500 x 500), alpha 0 = no data |
| `tiles/s2-YYYYMMDD/{z}/{x}/{y}.png` | the same as XYZ web-mercator tiles, z11-z14 (newest and earlier scene) |
| `s2/change-OLD-NEW.png` | simple NDVI difference: orange = index fell, green = rose; not a classification |
| `s1/radar-YYYYMMDD.png`, `s1/water-estimate-YYYYMMDD.png` | radar VV (-25 to 0 dB) and radar-dark cells (estimate) |
| `flood/flood-zones.geojson` | EA flood-zone polygons clipped to the box (England) |
| `flood/flood-snapshot.json` | EA warnings in force and the latest levels near the box, as of the run; live sources |
| `manifest.json` | schema `data-grid-gb.site-imagery.v1`: box, scenes checked, views, licences, SHA-256 of every file |

## How scenes are chosen
- **The box.** It is 5,000 m square in British National Grid, aligned to 10 m. The REPD point is not the site:
  when the development's anchors (its REPD points and any supplied boundary) fit inside the box with 250 m to spare,
  the box is centred on their extent. Otherwise it is centred on the primary REPD point, and the manifest says so.
- **Cloud is measured inside the box**, not across the scene: the Sentinel-2 scene-classification layer, with
  classes 3, 8, 9 and 10 as cloud and classes 0 and 1 as no data. These are the estate's rules from globalgrid2050
  site-world. In September 2026 a whole-scene rule offered cloudy pictures of Little Crow (gridatlas run 34607304357).
  The newest clear scene has at most 10 % box cloud and 2 % no data. The earlier scene is the clear scene closest to
  365 days before (within 75 days either side), so the seasons match. Up to two extra clear scenes, at least 45 days
  apart, give more dated views.
- **Newer than the basemap** (Drone View's ground is Esri World Imagery) is set only when the Sentinel-2 capture date
  is later than the newest Esri capture date found at five points in the box. If either date is unknown, it is never
  claimed. A scene that is older says so in its title.

## Views: ENGINE-1 catalogue entries
Each `views[]` entry carries the fields Drone View's `grid-engine.mjs` `catalogue()` lists (`id`, `title`, `state`,
`how`), plus `kind`, `date`, `date_kind`, `source`, `licence`, `credit`, `files`, `newer_than_basemap` and `live: false`.
`state` is `available`, `not found`, `failed` or `not built`. A panel lists them as additional views and switches
each with `set(id, on)`. No view replaces any existing view.

## Run
- Offline, from `site-imagery/`: `python -m unittest discover -s tests -v`, then
  `python -m siteimg fixture /tmp/fx && python -m siteimg verify /tmp/fx`.
- Live: Actions tab, then **site-imagery**, then **Run workflow** (manual only; contents: read; uploads an artifact; commits
  nothing). Locally: `python -m siteimg build --sites sites.pilot.json --out out`, then `verify` and `index`.
- Install: `python -m pip install --require-hashes --only-binary=:all: -r requirements.lock`.

## Licences
Code: Apache-2.0 (the repository's). Sentinel products: "Contains modified Copernicus Sentinel data <year>" (free,
full and open). The radar collection's licence is read from the Planetary Computer catalogue at run time and recorded.
Environment Agency: Open Government Licence v3.0, as stated by each service and recorded. Esri: shown from Esri under
its terms, with its attribution; no Esri bytes are stored.
