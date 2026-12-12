"""Unit tests for geometry parsing, NLP intent extraction, spectral calculations, and calibration."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "starter_app"))

from app.calibration import calibrate_and_summarize  # noqa: E402
from app.geometry_utils import parse_location_geometry, resolve_location, utm_epsg_for_lonlat  # noqa: E402
from app.nlp_parser import parse_question  # noqa: E402
from app.raster_analysis import OpticalSceneMetrics, SarSceneMetrics, aggregate_period_metrics  # noqa: E402
from app.stac_client import StacScene, select_seasonally_matched_scenes  # noqa: E402


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_location_formats_and_buffers() -> None:
    # 좌표 문자열 (lat, lon)
    g1 = parse_location_geometry("45.01, 10.01")
    _check(abs(g1.x - 10.01) < 1e-5 and abs(g1.y - 45.01) < 1e-5, f"Unexpected coord parse: {g1}")

    # WKT
    g2 = parse_location_geometry("POINT (5.01 50.01)")
    _check(abs(g2.x - 5.01) < 1e-5 and abs(g2.y - 50.01) < 1e-5, f"Unexpected WKT parse: {g2}")

    # GeoJSON Point & [lon, lat] list
    g3 = parse_location_geometry({"type": "Point", "coordinates": [-1.2518, 48.5947]})
    g4 = parse_location_geometry([-1.2518, 48.5947])
    _check(abs(g3.x - g4.x) < 1e-6 and abs(g3.y - g4.y) < 1e-6, "GeoJSON/list mismatch")

    # UTM EPSG & buffer/ring/zones
    _check(utm_epsg_for_lonlat(5.01, 50.01) == 32631, "Expected EPSG:32631 for 5.01E, 50.01N")
    loc = resolve_location("48.5947, -1.2518", radius_m=1000)
    _check(loc.radius_m == 1000, "Radius mismatch")
    _check(loc.aoi_geometry["type"] == "Polygon", "AOI must be Polygon")
    _check(loc.comparison_ring["type"] == "Polygon", "Comparison ring must be Polygon")
    zone_names = {z["name"] for z in loc.named_zones}
    _check({"area_of_interest", "barrier_core", "comparison_ring"} <= zone_names, f"Missing zones: {zone_names}")


def test_nlp_intent_and_unreasonable_detection() -> None:
    i1 = parse_question("Was a river barrier removed near this location after 2019 within 2 km?")
    _check(i1.analysis_type == "river_barrier_removal", f"Wrong type: {i1.analysis_type}")
    _check(i1.radius_override_m == 2000, f"Wrong radius override: {i1.radius_override_m}")
    _check(i1.period_before["end"] == "2019-12-31", f"Wrong before end: {i1.period_before}")
    _check(i1.period_after["start"] == "2020-01-01", f"Wrong after start: {i1.period_after}")
    _check(not i1.unreasonable_reasons, f"Unexpected refusal: {i1.unreasonable_reasons}")

    i2 = parse_question("Was a dam removed here in 1955?")
    _check(len(i2.unreasonable_reasons) >= 1, "Expected 1955 archival refusal")

    i3 = parse_question("Was a 2m fence removed here since 2020?")
    _check(i3.sub_resolution_warning, "Expected sub-resolution warning for 2m fence")


def test_seasonal_matching_and_aggregation() -> None:
    def _sc(item_id: str, date: str, cloud: float) -> StacScene:
        return StacScene(item_id, "sentinel-2-l2a", "PC", date, cloud, {}, None, "planetary-computer")

    before = [_sc("b1", "2018-07-10", 5.0), _sc("b2", "2018-08-12", 8.0), _sc("b3", "2019-07-15", 10.0)]
    after = [_sc("a1", "2021-07-11", 4.0), _sc("a2", "2022-08-10", 6.0), _sc("a3", "2023-07-20", 9.0)]
    b_sel, a_sel, gap = select_seasonally_matched_scenes(before, after, max_per_period=3)
    _check(len(b_sel) == 3 and len(a_sel) == 3, "Expected 3 matched scenes per period")
    _check(gap <= 20.0, f"Expected tight seasonal gap, got {gap}")

    # Synthetic barrier removal: upstream water drops > 50%
    def _opt(sc: StacScene, water: float, up_water: float, mndwi: float) -> OpticalSceneMetrics:
        return OpticalSceneMetrics(
            scene=sc,
            valid_fraction=0.92,
            pixel_area_m2=100.0,
            mndwi_mean=mndwi,
            ndwi_mean=mndwi,
            ndvi_mean=0.4,
            nbr_mean=0.3,
            ndbi_mean=-0.1,
            water_area_m2=water,
            vegetation_area_m2=50000.0,
            built_up_area_m2=1000.0,
            burned_area_m2=0.0,
            upstream_water_m2=up_water,
            downstream_water_m2=10000.0,
        )

    b_opt = [_opt(s, 80000.0, 60000.0, 0.25) for s in b_sel]
    a_opt = [_opt(s, 25000.0, 15000.0, -0.05) for s in a_sel]
    mask_perm = np.zeros((16, 16), dtype=bool)
    mask_perm[:4, :4] = True
    mask_flood = mask_perm.copy()
    mask_flood[4:8, 4:8] = True
    b_sar = [SarSceneMetrics(b_sel[0], 0.95, 100.0, -14.0, mask_perm, 1600.0)]
    a_sar = [SarSceneMetrics(a_sel[0], 0.95, 100.0, -15.0, mask_flood, 3200.0)]

    agg = aggregate_period_metrics(b_opt, a_opt, b_sar, a_sar, hydro=None)
    _check(agg.barrier_status == "Absent", f"Expected Absent barrier status, got {agg.barrier_status}")
    _check(agg.flood_comparison["causation_established"] is False, "Must never assert causation")

    intent = parse_question("Was a river barrier removed after 2019?")
    cal = calibrate_and_summarize(intent, agg, hydro=None, seasonal_gap_days=gap, radius_m=1500)
    _check(cal.needs_review is True, "Missing OSM hydrography on barrier question must trigger needs_review")
    _check(any("causation" in c.lower() for c in cal.caveats), "Must include non-causation caveat")
