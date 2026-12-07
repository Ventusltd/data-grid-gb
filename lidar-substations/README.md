# LiDAR substation massing models (pilot)

Height rasters and simplified 3D massing meshes of GB substations, built from open airborne LiDAR.

**Estimated from LiDAR, not a survey.** Open LiDAR gives heights and shapes at about 1 m: buildings, transformer
blocks, gantries, pylons and trees as blocks. It does not give equipment-level models. Busbars, conductors and
insulators are thinner than the point spacing, so they are not modelled. Every class (ground, structure,
vegetation) is an estimate. A survey flown before a site was built shows the ground before construction. The
manifest says so, and where either year is unknown it says the model may show pre-construction ground.

## Target: a visitor's-eye model

The aim is the site's shapes and heights as the LiDAR surface shows them: buildings, transformer blocks, gantries,
fences and pylons as solid forms, sitting on the ground under the satellite picture. No item of equipment is
identified or labelled, and nothing procedural is added. The only split is coarse: ground, built forms and trees.
It lets a viewer colour trees green and keeps them from looking like buildings.

## What each model says about itself

Each manifest has a `geometry_provenance` section that lists which geometry is measured, derived, estimated or
unavailable. Nothing is invented: no procedural transformers, gantries or pylons are added where LiDAR cannot
resolve them. Each manifest also has a `licences` section that keeps OGL LiDAR separate from ODbL OSM footprints.
The rasters and the mesh hold LiDAR-derived values only. A survey whose year cannot be set against the
construction year is reported as "the current equipment geometry has not been verified". No national run starts
until the five pilot sites are verified against imagery.

## Status

| part | state |
|---|---|
| pipeline (clip, classify, raster, mesh, manifest, verify, index) | built; offline tests pass on a synthetic fixture |
| real fetch (OSM footprints, EA point clouds, EA DSM/DTM fallback) | written, **not yet run**: the agent shell that wrote it cannot reach the hosts. It runs only in the `build` job of `.github/workflows/lidar-substations.yml`. |
| Wales (NRW) and Scotland (SRSP) | no machine endpoint confirmed. Sites are reported as "no measured surface here", never drawn as 0 m. A tile URL found by hand can be passed through the workflow's `manual_urls` input. |
| checked against satellite pictures | not done yet; do it on the first real build |

## Pilot sites (`sites.pilot.json`)

Thorpe Marsh, Cleve Hill and Bicker Fen (England, EA), Pembroke (Wales, NRW), Denny North (Scotland, SRSP). The
points come from GridAtlas's `grid_substations.parquet` (OSM points, pinned by commit and SHA-256). The footprint is
the OSM `power=substation` polygon fetched at build time. If there is none, a 300 m square is used and labelled
"estimated footprint".

## Method

1. Footprint: the OSM polygon that contains the site point, else the largest within 600 m, else the labelled
   square. Clip box = footprint + 25 m, snapped to whole metres on the British National Grid.
2. Fetch (rule R5 of ventus-grid-engine `docs/site-tile.md`): one request at a time, at least 40 s apart per host,
   at most 16 per host per run (and one `build` dispatch a day, so at most 16 a day: rule R5's daily cap), 5 min back-off doubling to 1 h on 403/429, then stop. Raw tiles are read in a
   temporary folder and deleted. Only derived products and receipts (URL, time, bytes, SHA-256) are kept.
   For England: the EA survey catalogue is asked for point-cloud tiles (newest National LIDAR Programme
   year per tile). If it lists none, the Composite DSM and DTM 1 m are taken from WCS.
3. Classify on a 1 m grid. Noise (ASPRS 7, 18) is dropped. Ground is the file's class 2 where used, else a 45 m
   windowed minimum + 0.5 m. Above 1 m: the file's classes where present (3-5 vegetation, 6 building), else
   multiple-return share and height roughness. Gaps of up to 2 cells in the surface are filled from neighbours.
   Larger gaps stay no data. Ground under structures is interpolated and counted.
4. Write per site: `height.png` (surface, DSM), `ground.png` (DTM): Terrarium RGBA,
   `h = R*256 + G + B/256 - 32768`, 1 cm steps, **alpha 0 = no data**. Also `classes.png` (0 no data, 1 ground,
   2 structure, 3 vegetation), `preview.png` (top-down drawing: class colours under a hillshade), and `mesh.glb`
   (glTF 2.0 binary, nodes `ground` (5 m grid), `structure` and `vegetation` (1 m columns merged into boxes by
   0.5 m / 1 m height steps); x east, y up, z south, metres from `origin_bng` and `origin_height_m` (ODN)). The
   last file is `manifest.json`.
5. `manifest.json` (schema `data-grid-gb.lidar-substation.v1`) holds the label, the site and its GridAtlas source
   record, the footprint and its source, the WGS84 to BNG operation actually used, the inputs (tile ids,
   products, requests, file and decoded SHA-256, licence and attribution for each), survey dates and the as-built
   check, the raster georeference, mesh counts, statistics (measured point density, class cells, structure height
   p50/p95/max) and the SHA-256 of every file.
6. `verify` fails closed on a missing or changed label, a file whose hash differs, or an input without a licence.
   `index` writes `index.json` with each site's WGS84 box and lazy-load bytes.

## Run

```bash
cd lidar-substations
python -m pip install --require-hashes --only-binary=:all: -r requirements.lock   # CPython 3.12, linux x86_64
python -m unittest discover -s tests -v                                           # offline
python -m lidarsub fixture --out /tmp/lidar-out && python -m lidarsub verify /tmp/lidar-out
python -m lidarsub local --site-id X --points tile.laz --footprint fp.geojson \
    --source-name "..." --licence OGL-3.0 --attribution "..." --out /tmp/lidar-out          # a tile you already have
python -m lidarsub fetch-build --sites sites.pilot.json --out /tmp/lidar-out              # network: Actions only
```

## Sizes and where the data lives

Synthetic fixture (160 x 140 m, about 2.3 points per m2): 147 kB a site in all. The mesh is 74 kB (27 kB gzip,
4,980 triangles) and the height PNG 26 kB. Phone cost (draw time, memory, frame rate) is not measured here. Drone
View draws on a 2D canvas, so a glTF file does not prove it can be shown; that rendering path belongs to ENGINE-1
and must be measured there. A real 400 kV site (about 300 x 400 m) is estimated at 150 to 700 kB. The pilot's five sites stay
under 4 MB and can be committed as an immutable `lidar-substations/<YYYYMMDDHHMM>-<run>/` snapshot by a reviewed
step. All 275 and 400 kV sites (about 400) would be roughly 100 to 250 MB. They go to one GitHub Release per
generation, with only the manifests and `index.json` committed. Raw LAZ is never stored (rule R5). One 5 km EA tile
is about 75 to 400 MB to fetch.

## Licences

Code: Apache-2.0 (the repository's licence). Data keeps its own terms, recorded per input in each manifest:
- Environment Agency LiDAR, OGL v3: "Contains Environment Agency information (c) Environment Agency and/or
  database right".
- Natural Resources Wales LiDAR, OGL v3, NRW attribution.
- Scottish Remote Sensing Portal LiDAR, OGL v3 per phase (confirm per tile).
- Footprints, (c) OpenStreetMap contributors, ODbL 1.0. Share-alike applies to products that republish them.

The synthetic fixture under `tests/fixture/` describes no real place.
