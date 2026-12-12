# Satellite Change Detection Assistant

Evidence-first geospatial change and river-barrier removal assistant built on Python 3.13, FastAPI, Leaflet, and public Earth observation archives (Microsoft Planetary Computer STAC, Element84 Earth Search, Copernicus DEM GLO-30, and OpenStreetMap).

Every reported value, date, classification, and spatial artifact is computed from real public imagery and linked to traceable STAC item IDs. All API inputs and outputs conform strictly to the authoritative starter pack schemas (`schemas/question.schema.json`, `schemas/answer.schema.json`, `schemas/evidence.schema.json`, `schemas/site.schema.json`).

## Demonstration Video

- Live walkthrough video (`demo.mp4`, 2m 43s, 1280x720 H.264): https://github.com/HyunsikParker/satellite-change-detection-assistant/releases/download/v1.0.0/demo.mp4 (also recorded in `VIDEO_LINK.txt`)

## Quickstart (Docker Compose)

The stack runs on CPU-only hardware (tested within 4 vCPU / 16 GB RAM; container capped at 2 CPU / 4 GB RAM) with a read-only root filesystem, non-root `app` user, dropped Linux capabilities, and loopback port binding (`127.0.0.1:8000`).

```bash
docker compose up --build
```

Once healthy:

- Web viewer: `http://127.0.0.1:8000/`
- Health check: `http://127.0.0.1:8000/health`
- Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`

### Verified Runtime Profile

- Cold two-period multi-scene STAC + DEM + SAR query: `56-144 s` (budget: `<= 180 s`)
- Cached repeat query: `0.002-0.05 s` (budget: `<= 15 s`)
- Hardware: CPU-only, zero GPU required, zero paid APIs required

## REST API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Service readiness and loaded site count |
| `GET` | `/` | Interactive Leaflet map viewer with site entry, before/after chips, indicators, and evidence table |
| `POST` | `/sites` | Register a site from coordinate string, `[lon, lat]`, GeoJSON, or WKT with configurable `radius_m` (50-5000 m) and optional zones |
| `GET` | `/sites` | List loaded development and user-registered sites |
| `POST` | `/ask` | Run evidence-first analysis on a `site_id` or unknown `location` and natural-language `question` (validated against `answer.schema.json`) |
| `GET` | `/sites/{site_id}/indicators` | Retrieve computed change indicators, uncertainty, river-barrier metrics, and artifact URLs |
| `GET` | `/sites/{site_id}/evidence` | Retrieve `evidence.schema.json`-compliant scene records, caveats, and downloadable artifacts |
| `GET` | `/artifacts/{run_id}/{filename}` | Download generated COG (`mndwi_change_cog.tif`), GeoJSON, or PNG chips (path-traversal protected) |

### Example Request (Unseen Location)

```bash
curl -sS -X POST http://127.0.0.1:8000/ask \
  -H "Content-Type: application/json" \
  -d '{
    "location": "48.5947, -1.2518",
    "radius_m": 1500,
    "question": "Was a river barrier removed near this location after 2019, and how did upstream and downstream water extent and observed flood extent change?"
  }'
```

## Environment Variables

No credentials or API keys are required for default operation. All settings are read from environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `SAT_CACHE_DIR` | `/tmp/sat_cache` | Writable cache and artifact directory (mounted as `tmpfs` under `read_only: true`) |
| `SAT_DATA_DIR` | `/app/data` | Manifest directory (`development_sites.json`, `development_questions.jsonl`) |
| `SAT_SCHEMAS_DIR` | `/app/schemas` | Authoritative JSON schema directory |
| `SAT_SITES_DIR` | `/app/sites` | Bundled site fixture directory |
| `PC_SDK_SUBSCRIPTION_KEY` | unset | Optional Microsoft Planetary Computer key; omitted by default (uses free anonymous SAS tokens) |

## Repository Layout

- `compose.yaml`: Hardened Docker Compose definition at repository root.
- `starter_app/`: Dockerfile, pinned requirements, FastAPI backend (`app/`), and Leaflet web viewer (`app/static/index.html`).
- `schemas/`: Unmodified authoritative JSON schemas (`question`, `answer`, `evidence`, `site`).
- `data/`, `sites/`, `reference_geometry/`: Bundled development site manifests and fixtures (no executable code).
- `outputs/`: Pre-generated, schema-validated results for `dev_site_001`, `dev_site_002`, and unseen generalization checks (`development_answers.jsonl`, `unseen_generalization_answers.jsonl`, COGs, GeoJSONs, and before/after PNG chips).
- `scripts/run_benchmark.py`: Reproducible benchmark runner for development and unseen cases.
- `evaluation/validate_submission.py`: Official starter pack JSONL validator.
- `tests/`: Automated unit, contract, unknown-site API, and pack-integrity tests.
- `METHOD_NOTE.md`: Technical method note covering retrieval, formulas, river connectivity, calibration, and limitations.

## Automated Tests and Security Verification

Run tests without writing bytecode or caches into the submission directory:

```bash
PYTHONDONTWRITEBYTECODE=1 pytest -o cache_dir=/tmp/pytest_cache
python3 evaluation/validate_submission.py --submission outputs/development_answers.jsonl
```

Run static and dependency security scans writing reports outside the repository:

```bash
mkdir -p ../scan-reports
semgrep scan --config auto --json --output ../scan-reports/semgrep-results.json .
trivy fs --timeout 10m --scanners vuln,secret,misconfig,license --format json --output ../scan-reports/trivy-results.json .
```

Verified results: `pytest` 11/11 passed (including `test_contract.py` and `test_pack_integrity.py`), `validate_submission.py` `VALID`, `semgrep` 0 ERROR/WARNING, and `trivy fs` 0 Critical/High vulnerabilities, 0 misconfigurations, 0 secrets.

## Data Sources, Libraries, and Licences

| Component | Source / Package | Licence |
|---|---|---|
| Sentinel-2 L2A & Sentinel-1 RTC | Microsoft Planetary Computer / Copernicus | CC-BY-4.0 / Copernicus Sentinel Data Terms |
| Sentinel-2 L2A & Sentinel-1 GRD (fallback) | Element84 Earth Search / Copernicus | CC-BY-4.0 / Copernicus Sentinel Data Terms |
| Landsat Collection 2 Level-2 | Microsoft Planetary Computer / USGS | Public Domain (USGS) |
| Copernicus DEM GLO-30 | Microsoft Planetary Computer / ESA & Airbus | Copernicus DEM Licence (Free and Open) |
| River & barrier hydrography | OpenStreetMap (Overpass API) | ODbL-1.0 |
| Web map basemap & JS library | OpenStreetMap tiles / Leaflet 1.9.4 | ODbL-1.0 / BSD-2-Clause |
| Backend & geospatial stack | FastAPI (MIT), Uvicorn (BSD-3), Pydantic (MIT), httpx (BSD-3), jsonschema (MIT), NumPy (BSD-3), Rasterio (BSD-3), Shapely (BSD-3), PyProj (MIT), Pillow (MIT-CMU), Matplotlib (PSF) | Open-source permissive licences |
