"""End-to-end evidence-first satellite change analysis pipeline with schema validation and caching."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from .artifacts import generate_run_artifacts
from .calibration import calibrate_and_summarize
from .config import CACHE_DIR, DATA_DIR, SCHEMAS_DIR
from .geometry_utils import ResolvedLocation, resolve_location
from .hydrography import HydrographyResult, analyze_hydrography
from .nlp_parser import ParsedIntent, parse_question
from .raster_analysis import (
    PeriodAnalysisResult,
    aggregate_period_metrics,
    analyze_optical_scene,
    analyze_sar_scene,
)
from .stac_client import (
    StacScene,
    build_evidence_record,
    build_osm_evidence_record,
    search_stac_scenes,
    select_seasonally_matched_scenes,
)

_LOCK = threading.Lock()
_MEMORY_CACHE: dict[str, dict[str, Any]] = {}
_VALIDATOR_CACHE: Draft202012Validator | None = None


def get_answer_validator() -> Draft202012Validator:
    """answer.schema.json + evidence.schema.json 기반 공식 Draft 2020-12 검증기를 로드한다."""
    global _VALIDATOR_CACHE
    if _VALIDATOR_CACHE is not None:
        return _VALIDATOR_CACHE

    answer_schema = json.loads((SCHEMAS_DIR / "answer.schema.json").read_text(encoding="utf-8"))
    evidence_schema = json.loads((SCHEMAS_DIR / "evidence.schema.json").read_text(encoding="utf-8"))
    registry = Registry().with_resource(
        "evidence.schema.json",
        Resource.from_contents(evidence_schema),
    )
    _VALIDATOR_CACHE = Draft202012Validator(answer_schema, registry=registry)
    return _VALIDATOR_CACHE


def _canonical_run_id(
    loc: ResolvedLocation,
    intent: ParsedIntent,
    question: str,
) -> str:
    payload = {
        "center": [round(loc.center_lon, 5), round(loc.center_lat, 5)],
        "radius_m": loc.radius_m,
        "analysis_type": intent.analysis_type,
        "before": intent.period_before,
        "after": intent.period_after,
        "indicators": sorted(intent.indicators),
        "question_norm": " ".join(question.lower().split()),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"run_{digest}"


def _fetch_optical_period(
    loc: ResolvedLocation,
    pb: dict[str, str],
    pa: dict[str, str],
) -> tuple[list[StacScene], list[StacScene], float]:
    """Sentinel-2 L2A 우선 조회 후 장면 부족 또는 2016년 이전 구간에는 Landsat C2 L2로 보완한다."""
    need_landsat = pb["start"][:4] < "2016"
    collection = "landsat-c2-l2" if need_landsat else "sentinel-2-l2a"

    b_cand = search_stac_scenes(loc.bbox_wgs84, collection, pb["start"], pb["end"], max_cloud=40.0, limit=36)
    a_cand = search_stac_scenes(loc.bbox_wgs84, collection, pa["start"], pa["end"], max_cloud=40.0, limit=36)

    # 구름 임계치 완화 재시도
    if len(b_cand) < 3:
        b_cand = search_stac_scenes(loc.bbox_wgs84, collection, pb["start"], pb["end"], max_cloud=65.0, limit=36)
    if len(a_cand) < 3:
        a_cand = search_stac_scenes(loc.bbox_wgs84, collection, pa["start"], pa["end"], max_cloud=65.0, limit=36)

    # Sentinel-2 장면이 여전히 부족하면 Landsat C2 L2 폴백
    if not need_landsat and (len(b_cand) < 2 or len(a_cand) < 2):
        lb = search_stac_scenes(loc.bbox_wgs84, "landsat-c2-l2", pb["start"], pb["end"], max_cloud=50.0, limit=24)
        la = search_stac_scenes(loc.bbox_wgs84, "landsat-c2-l2", pa["start"], pa["end"], max_cloud=50.0, limit=24)
        if len(lb) > len(b_cand):
            b_cand = lb
        if len(la) > len(a_cand):
            a_cand = la

    return select_seasonally_matched_scenes(b_cand, a_cand, max_per_period=4)


def run_analysis(
    *,
    question: str,
    question_id: str | None = None,
    location: str | dict[str, Any] | list[Any] | None = None,
    site_record: dict[str, Any] | None = None,
    radius_m: int = 500,
    period_before: str | dict[str, Any] | None = None,
    period_after: str | dict[str, Any] | None = None,
    event_date: str | None = None,
    zones: list[dict[str, Any]] | None = None,
    indicators: list[str] | None = None,
    language: str = "en",
    use_cache: bool = True,
    output_dir_override: Path | None = None,
) -> dict[str, Any]:
    """질문과 위치에 대해 실제 공개 위성/수문 분석을 수행하고 스키마 검증 완료 응답을 반환한다."""
    t0 = time.monotonic()

    avail_period = (site_record or {}).get("available_period")
    intent = parse_question(
        question=question,
        period_before=period_before,
        period_after=period_after,
        event_date=event_date,
        indicators=indicators,
        available_period=avail_period,
        language=language,
    )

    eff_radius = intent.radius_override_m or (
        int(site_record["default_radius_m"])
        if site_record and "default_radius_m" in site_record and radius_m == 500
        else int(radius_m)
    )
    raw_loc = site_record["location"] if site_record is not None else location
    if raw_loc is None:
        raise ValueError("Location or registered site_record is required")

    loc = resolve_location(raw_loc, radius_m=eff_radius, extra_zones=zones)
    run_id = _canonical_run_id(loc, intent, question)
    qid = question_id or f"q_{run_id}"

    cache_file = CACHE_DIR / "runs" / f"{run_id}.json"
    if use_cache:
        with _LOCK:
            cached = _MEMORY_CACHE.get(run_id)
        if cached is None and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                with _LOCK:
                    _MEMORY_CACHE[run_id] = cached
            except Exception:
                cached = None
        if cached is not None:
            result = json.loads(json.dumps(cached))
            result["answer"]["question_id"] = qid
            result["answer"]["question"] = question
            result["meta"]["cached"] = True
            result["meta"]["elapsed_s"] = round(time.monotonic() - t0, 3)
            return result

    hydro: HydrographyResult | None = None
    b_opt_metrics = []
    a_opt_metrics = []
    b_sar_metrics = []
    a_sar_metrics = []
    seasonal_gap_days = 0.0

    if not intent.unreasonable_reasons:
        # 1) 하천/DEM 수문 정보와 광학/SAR STAC 검색을 병렬 수행해 콜드 레이턴시 단축
        need_hydro = intent.analysis_type in ("river_barrier_removal", "flood_extent_analysis", "water_extent_change")
        need_sar = intent.analysis_type in ("river_barrier_removal", "flood_extent_analysis", "water_extent_change")

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_hydro = pool.submit(analyze_hydrography, loc) if need_hydro else None
            f_opt = pool.submit(_fetch_optical_period, loc, intent.period_before, intent.period_after)
            f_sar_b = (
                pool.submit(
                    search_stac_scenes,
                    loc.bbox_wgs84,
                    "sentinel-1-rtc",
                    intent.period_before["start"],
                    intent.period_before["end"],
                    None,
                    16,
                )
                if need_sar
                else None
            )
            f_sar_a = (
                pool.submit(
                    search_stac_scenes,
                    loc.bbox_wgs84,
                    "sentinel-1-rtc",
                    intent.period_after["start"],
                    intent.period_after["end"],
                    None,
                    16,
                )
                if need_sar
                else None
            )

            hydro = f_hydro.result() if f_hydro else None
            b_opt_scenes, a_opt_scenes, seasonal_gap_days = f_opt.result()
            sar_b_cand = f_sar_b.result() if f_sar_b else []
            sar_a_cand = f_sar_a.result() if f_sar_a else []

        b_sar_scenes, a_sar_scenes, _ = select_seasonally_matched_scenes(sar_b_cand, sar_a_cand, max_per_period=3)

        # 2) COG 윈도우 픽셀 읽기 병렬 실행 (AOI만 읽으므로 장면당 ~1~3초)
        with ThreadPoolExecutor(max_workers=6) as pool:
            f_bo = [pool.submit(analyze_optical_scene, sc, loc, hydro) for sc in b_opt_scenes]
            f_ao = [pool.submit(analyze_optical_scene, sc, loc, hydro) for sc in a_opt_scenes]
            f_bs = [pool.submit(analyze_sar_scene, sc, loc, hydro) for sc in b_sar_scenes]
            f_as = [pool.submit(analyze_sar_scene, sc, loc, hydro) for sc in a_sar_scenes]

            b_opt_metrics = [m for m in (f.result() for f in f_bo) if m is not None]
            a_opt_metrics = [m for m in (f.result() for f in f_ao) if m is not None]
            b_sar_metrics = [m for m in (f.result() for f in f_bs) if m is not None]
            a_sar_metrics = [m for m in (f.result() for f in f_as) if m is not None]

    analysis: PeriodAnalysisResult = aggregate_period_metrics(
        before_opt=b_opt_metrics,
        after_opt=a_opt_metrics,
        before_sar=b_sar_metrics,
        after_sar=a_sar_metrics,
        hydro=hydro,
    )

    calibration = calibrate_and_summarize(
        intent=intent,
        analysis=analysis,
        hydro=hydro,
        seasonal_gap_days=seasonal_gap_days,
        radius_m=loc.radius_m,
    )

    # evidence.schema.json 준수 근거 목록 구성
    evidence_list: list[dict[str, Any]] = []
    ev_idx = 1
    for m in b_opt_metrics:
        bands = ["green", "red", "nir08", "swir16", "qa_pixel"] if m.scene.collection == "landsat-c2-l2" else ["B03", "B04", "B08", "B11", "B12", "SCL"]
        evidence_list.append(build_evidence_record(f"ev_{ev_idx:03d}", m.scene, bands, "before_optical_observation"))
        ev_idx += 1
    for m in a_opt_metrics:
        bands = ["green", "red", "nir08", "swir16", "qa_pixel"] if m.scene.collection == "landsat-c2-l2" else ["B03", "B04", "B08", "B11", "B12", "SCL"]
        evidence_list.append(build_evidence_record(f"ev_{ev_idx:03d}", m.scene, bands, "after_optical_observation"))
        ev_idx += 1
    for m in b_sar_metrics:
        evidence_list.append(build_evidence_record(f"ev_{ev_idx:03d}", m.scene, ["vv"], "before_sar_flood_observation"))
        ev_idx += 1
    for m in a_sar_metrics:
        evidence_list.append(build_evidence_record(f"ev_{ev_idx:03d}", m.scene, ["vv"], "after_sar_flood_observation"))
        ev_idx += 1
    if hydro and hydro.dem_scene is not None:
        evidence_list.append(build_evidence_record(f"ev_{ev_idx:03d}", hydro.dem_scene, ["data"], "terrain_elevation_hydrography"))
        ev_idx += 1
    if hydro and hydro.osm_verified:
        evidence_list.append(build_osm_evidence_record(f"ev_{ev_idx:03d}", dt.date.today().isoformat(), hydro.osm_element_count))

    # 공간/시각 아티팩트 생성 (COG, GeoJSON, PNG)
    art_dir = output_dir_override or (CACHE_DIR / "artifacts" / run_id)
    artifact_files = generate_run_artifacts(art_dir, loc, hydro, analysis)

    answer_payload: dict[str, Any] = {
        "question_id": qid,
        "question": question,
        "answer": calibration.answer_text,
        "geometry": loc.aoi_geometry,
        "analysis_type": intent.analysis_type,
        "periods": {
            "before": intent.period_before,
            "after": intent.period_after,
            "seasonal_gap_days": round(seasonal_gap_days, 1),
        },
        "values": analysis.values,
        "units": analysis.units,
        "uncertainty": analysis.uncertainty,
        "confidence": calibration.confidence,
        "caveats": calibration.caveats,
        "needs_review": calibration.needs_review,
        "evidence": evidence_list,
    }

    if intent.analysis_type == "river_barrier_removal":
        answer_payload["barrier_status"] = analysis.barrier_status
        answer_payload["removal_window"] = analysis.removal_window
        answer_payload["connected_reaches"] = (
            hydro.connected_reaches_geojson if hydro else {"type": "FeatureCollection", "features": []}
        )
        answer_payload["upstream_downstream_measurements"] = analysis.upstream_downstream
        answer_payload["flood_comparison"] = analysis.flood_comparison

    # 반환 전 공식 JSON 스키마 엄격 검증
    get_answer_validator().validate(answer_payload)

    elapsed_s = round(time.monotonic() - t0, 3)
    bundle = {
        "run_id": run_id,
        "answer": answer_payload,
        "artifacts": {k: f"/artifacts/{run_id}/{v}" for k, v in artifact_files.items()},
        "artifact_dir": str(art_dir),
        "meta": {
            "cached": False,
            "elapsed_s": elapsed_s,
            "center": [loc.center_lon, loc.center_lat],
            "radius_m": loc.radius_m,
            "zones": loc.named_zones,
            "comparison_ring": loc.comparison_ring,
        },
    }

    if use_cache:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        with _LOCK:
            _MEMORY_CACHE[run_id] = bundle

    return bundle


def load_manifest_sites() -> dict[str, dict[str, Any]]:
    """data/development_sites.json에서 초기 개발 사이트 목록을 로드한다."""
    sites_file = DATA_DIR / "development_sites.json"
    if not sites_file.is_file():
        return {}
    rows = json.loads(sites_file.read_text(encoding="utf-8"))
    return {str(row["site_id"]): row for row in rows if isinstance(row, dict) and row.get("site_id")}
