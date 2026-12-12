# Method Note: Satellite Change Detection Assistant

## 1. Design Principle and Evidence-First Contract

The Satellite Change Detection Assistant answers geospatial change questions over arbitrary coordinates, polygons, WKT strings, GeoJSON geometries, or registered site IDs without site-specific branches or hard-coded benchmark answers. Every number, date, classification, and spatial artifact is produced directly by the analytical pipeline from public Earth observation archives and tied to exact STAC item identifiers and capture dates.

Intent parsing, period resolution, and narrative formatting are deterministic. No external paid language-model API is required to run the stack, and no model step can invent measurements, dates, scene IDs, or causal claims. Every answer payload is validated at runtime against the starter pack `schemas/answer.schema.json` and `schemas/evidence.schema.json` (`additionalProperties: false`) using `jsonschema.Draft202012Validator` before it is returned by the API or written to JSONL.

## 2. Location Resolution and Spatial Zoning

Input locations are accepted in five forms: coordinate strings (`"45.01, 10.01"` or `"48.5947N, 1.2518W"`), `[lon, lat]` arrays, GeoJSON (`Point`, `Polygon`, `MultiPolygon`, `Feature`, `FeatureCollection`), WKT (`POINT`, `POLYGON`), and registered `site_id` references. Each input is validated against WGS84 bounds and projected to its local UTM zone (`EPSG:32601-32660` north, `EPSG:32701-32760` south) via `pyproj` so all distance buffers and area measurements use metric coordinates rather than distorted degree buffers.

From a point input with radius `r` (clamped to `[50, 5000]` m, default `500` m), the pipeline constructs three standard zones:

1. `area_of_interest`: metric circular buffer of radius `r` (or the supplied polygon).
2. `barrier_core`: inner structure zone (`min(max(0.25r, 60 m), 300 m)`) around the target coordinate.
3. `comparison_ring`: outer annular control zone from `r` to `min(2r, 8000 m)` (`ring_outer.difference(aoi)`).

For river-barrier and water queries, two hydrographic zones (`upstream` and `downstream` buffered reaches) are added automatically.

## 3. Public Imagery Retrieval and Seasonal Matching

All imagery is fetched live from public STAC catalogs over HTTPS with strict host allowlisting and no credentials required:

- Primary optical archive: Microsoft Planetary Computer `sentinel-2-l2a` (10 m/20 m) signed dynamically via the free anonymous SAS token endpoint (`/api/sas/v1/token/{collection}`, cached in memory for 10 minutes).
- Fallback optical archives: Element84 Earth Search `sentinel-2-l2a` when Planetary Computer returns no items, and Planetary Computer `landsat-c2-l2` (30 m) when fewer than two Sentinel-2 scenes are available or when a requested period predates 2016.
- Cloud-independent radar archive: Planetary Computer `sentinel-1-rtc` (VV backscatter), with Element84 `sentinel-1-grd` fallback.
- Terrain archive: Planetary Computer `cop-dem-glo-30` (30 m Copernicus DEM).

To avoid seasonal bias between `before` and `after` windows, the selector first deduplicates candidates by capture date, computes overlapping calendar months across both periods (preferring May-October hydrological/growing-season months when shared), filters `eo:cloud_cover <= 40%` (relaxing to `<= 65%` only when fewer than three scenes are found), and selects up to four temporally spaced scenes per period. The median day-of-year difference (`seasonal_gap_days`) is recorded in `periods` and fed directly into calibration.

To keep cold multi-scene execution well inside the 3-minute CPU-only budget without downloading full 100 MB Sentinel-2 granules, `rasterio` performs windowed HTTP range reads (`from_bounds` in each scene's native UTM CRS) restricted to the AOI bounding box. Each band read transfers roughly 30-100 KB.

## 4. Spectral, SAR, and Flood Indicators

For every optical scene, Sentinel-2 `B03` (Green), `B04` (Red), `B08` (NIR), `B11` (SWIR1), `B12` (SWIR2), and `SCL` are aligned to the 10 m Green grid. Pixels outside `SCL` classes `{4: vegetation, 5: bare/not-vegetated, 6: water, 7: unclassified}` (including clouds, cloud shadows, cirrus, snow/ice, and saturated/no-data pixels) are masked out; Landsat scenes apply equivalent `qa_pixel` bit masking. Scenes with less than 40% valid clear pixels inside the AOI are dropped.

Across valid pixels, the pipeline computes:

- `MNDWI = (Green - SWIR1) / (Green + SWIR1 + 1e-6)` with open-water mask `MNDWI > 0.0`
- `NDWI = (Green - NIR) / (Green + NIR + 1e-6)`
- `NDVI = (NIR - Red) / (NIR + Red + 1e-6)` with vegetation mask `NDVI > 0.35`
- `NBR = (NIR - SWIR2) / (NIR + SWIR2 + 1e-6)` with burn proxy `NBR < 0.1` and `NDVI < 0.2`
- `NDBI = (SWIR1 - NIR) / (SWIR1 + NIR + 1e-6)` with built-up proxy `NDBI > 0.05` and `NDVI < 0.25`

Pixel counts are multiplied by exact native pixel area (`m^2`) to produce before/after area means, deltas, and percentage changes, plus temporal median MNDWI rasters and difference rasters (`after - before`).

For Sentinel-1 SAR scenes, linear VV backscatter is converted to decibels (`10 * log10(max(VV, 1e-6))`) and classified as open water where `VV < -16.0 dB`. Across all retrieved SAR scenes, pixels inundated in at least 70% of observations are labeled permanent water and excluded. Episodic flood extent for each scene is computed from the remaining non-permanent water pixels (`water_mask & ~permanent_mask`). Any before/after flood difference is explicitly tagged with `causation_established: false` because temporal association does not prove that a barrier removal caused downstream flooding without discharge and rainfall controls.

## 5. River Connectivity and Barrier Removal Analysis

River connectivity combines OpenStreetMap hydrography with Copernicus DEM elevation ordering:

1. A multi-mirror Overpass client (`overpass-api.de`, `lz4.overpass-api.de`, `overpass.kumi.systems`, `overpass.private.coffee`, bounded 10 s timeout per mirror) queries `waterway~"river|stream|canal|dam|weir|lock_gate"` as well as historical removal tags (`disused:waterway`, `was:waterway`, `abandoned:waterway`, `demolished:waterway`).
2. A windowed Copernicus DEM GLO-30 tile is read over the AOI. Elevation is sampled along each retrieved waterway polyline and at the query location so higher-elevation reaches are labeled `upstream` and lower-elevation reaches `downstream`.
3. When Overpass mirrors time out or return no waterway ways, the pipeline falls back to Copernicus DEM elevation gradients (`np.gradient`) to orient upstream (higher elevation) and downstream (lower elevation) reaches around the query point, labels `connectivity_source: "copernicus_dem_fallback"`, and forces `needs_review: true` so the reviewer sees that OSM verification was unavailable.

Barrier status (`Present`, `Absent`, `Uncertain`) requires at least two valid optical scenes in both periods:

- `Absent`: upstream water area contracts by at least 25% (`>= 5,000 m^2`), or overall AOI water area contracts by at least 30% (`>= 10,000 m^2`), or an OSM `disused/was` barrier tag coincides with water-area loss (`< -2,000 m^2`). The `removal_window` bounds the latest before scene and earliest after scene.
- `Present`: OSM lists an active barrier and optical water extent remains stable within `+/-15%`.
- `Uncertain`: all other cases, including sub-resolution structures, low scene counts, or uncorroborated minor fluctuations.

## 6. Uncertainty Quantification and Calibration

Uncertainty is reported from multi-scene dispersion rather than single-scene heuristics: sample standard deviation (`ddof=1`) for before/after water extent and MNDWI, combined 95% confidence-interval half-width (`sqrt(ci_before^2 + ci_after^2)`), and mean valid clear-pixel fraction.

The `needs_review` flag is set to `true` whenever any of the following triggers fire:

- fewer than 3 valid optical scenes in either period;
- mean clear-pixel fraction below 60%;
- seasonal mismatch (`seasonal_gap_days > 45`);
- optical MNDWI and Sentinel-1 SAR water trends disagree in sign (`> 5,000 m^2` magnitude each);
- the question targets sub-10 m objects (e.g., 2 m fences or small culverts);
- OSM river connectivity could not be verified live on a river-barrier query;
- `barrier_status` is `Uncertain`;
- the requested period predates public archives (1972) or lies in the future.

`confidence` is `high` only when zero review triggers fire with at least 3 scenes per period and `>= 75%` clear-pixel coverage, `medium` with at most one trigger and `>= 2` scenes per period, and `low` otherwise.

## 7. Measured Verification Results and Limitations

All development fixture questions (`data/development_questions.jsonl`) and two unseen generalization checks were executed against live Planetary Computer archives without site-specific tuning:

| Case | Location | Analysis Type | Scenes / Evidence | Optical Water Change | Barrier Status | Confidence / Review | Cold / Cached |
|---|---|---|---|---|---|---|---|
| `q_dev_001` (`dev_site_001`) | `50.01, 5.01` | `river_barrier_removal` | 15 records | `+1,125 m^2` | `Uncertain` | `low` / `true` | `56.15s` / `<0.01s` |
| `q_dev_002` (`dev_site_001`) | `50.01, 5.01` | `river_barrier_removal` | 15 records | `+400 m^2` | `Uncertain` | `low` / `true` | `102.63s` / `<0.01s` |
| `q_dev_003` (`dev_site_002`) | `45.01, 10.01` | `water_extent_change` | 15 records | `-825 m^2` | N/A | `high` / `false` | `144.22s` / `<0.01s` |
| Unseen Vezins Dam (FR) | `48.5947, -1.2518` | `river_barrier_removal` | 15 records | `29,500 -> 500 m^2 (-98.31%)` | `Absent` | `medium` / `true` | `96.35s` / `0.002s` |
| Unseen 1955 archival query | `48.5947, -1.2518` | `river_barrier_removal` | 0 records | None fabricated | `Uncertain` | `low` / `true` | `<0.05s` |

Each analyzed site also outputs a tiled, compressed Cloud-Optimized GeoTIFF (`mndwi_change_cog.tif`), vectorized `change_polygons.geojson`, `connected_reaches.geojson`, `zones.geojson`, and before/after/comparison PNG chips.

Known limitations:

1. 10 m Sentinel-2 and Sentinel-1 grids cannot resolve small weirs, narrow headwater streams (< 10 m wide), or minor structural repairs without aerial imagery.
2. Public Overpass mirrors experience intermittent rate-limiting or timeouts; the DEM-gradient fallback keeps upstream/downstream analysis operational while transparently flagging `needs_review: true`.
3. SAR backscatter thresholds (`-16 dB`) can miss flooded forest canopies or roughened wind-driven water surfaces; optical and SAR evidence are therefore reported side by side rather than merged silently.
