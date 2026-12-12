"""Confidence calibration, needs_review triggers, and evidence-first narrative synthesis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .hydrography import HydrographyResult
from .nlp_parser import ParsedIntent
from .raster_analysis import PeriodAnalysisResult


@dataclass(frozen=True)
class CalibrationOutcome:
    """보정된 신뢰도, 검토 플래그, 주의사항 및 근거 기반 요약 답변."""

    confidence: str
    needs_review: bool
    caveats: list[str]
    answer_text: str


def calibrate_and_summarize(
    intent: ParsedIntent,
    analysis: PeriodAnalysisResult,
    hydro: HydrographyResult | None,
    seasonal_gap_days: float,
    radius_m: int,
) -> CalibrationOutcome:
    """관측 장면 수, 픽셀 유효율, 계절 정합성, 수문 연결성, 센서 일치도로 신뢰도를 산정한다."""
    caveats: list[str] = []
    review_triggers: list[str] = []

    if intent.unreasonable_reasons:
        for reason in intent.unreasonable_reasons:
            caveats.append(reason)
            review_triggers.append("unreasonable_request")
        answer = (
            "Insufficient evidence to answer reliably: "
            + " ".join(intent.unreasonable_reasons)
            + " No measurements were fabricated."
        )
        return CalibrationOutcome(
            confidence="low",
            needs_review=True,
            caveats=caveats,
            answer_text=answer,
        )

    b_n = len(analysis.before_optical)
    a_n = len(analysis.after_optical)
    valid_frac = float(analysis.uncertainty.get("mean_valid_pixel_fraction", 0.0))

    if b_n < 3 or a_n < 3:
        caveats.append(
            f"Valid optical scene count is below the 3-scene target (before={b_n}, after={a_n}); cloud/shadow filtering reduced sample size."
        )
        review_triggers.append("few_valid_scenes")

    if valid_frac < 0.60 and (b_n + a_n) > 0:
        caveats.append(f"Mean valid clear-pixel coverage across scenes was {valid_frac * 100:.1f}% (<60% threshold).")
        review_triggers.append("low_valid_coverage")

    if seasonal_gap_days > 45.0 and b_n > 0 and a_n > 0:
        caveats.append(
            f"Median observation dates differ by {seasonal_gap_days:.0f} day-of-year (>45 days), so hydrological or phenological seasonality may affect differences."
        )
        review_triggers.append("seasonal_mismatch")

    if analysis.optical_sar_conflict:
        caveats.append(
            "Optical Sentinel-2 MNDWI water-area trend and Sentinel-1 SAR backscatter water trend diverge in sign; independent review is required."
        )
        review_triggers.append("conflicting_sensors")

    if intent.sub_resolution_warning:
        caveats.append(
            "The query mentions a small object near or below Sentinel-2 10 m / Sentinel-1 10 m native pixel resolution; high-resolution aerial imagery is required to confirm."
        )
        review_triggers.append("sub_resolution")

    if intent.analysis_type == "river_barrier_removal":
        if hydro is None or not hydro.osm_verified:
            caveats.append(
                "OpenStreetMap hydrography could not be verified live; upstream/downstream zones were approximated from Copernicus DEM elevation gradients."
            )
            review_triggers.append("unresolved_osm_connectivity")
        if analysis.barrier_status == "Uncertain":
            caveats.append(
                "Barrier removal status remains Uncertain from 10 m satellite observations alone; no removal date is asserted without supporting evidence."
            )
            review_triggers.append("uncertain_barrier_status")
        caveats.append(
            "Observed before/after water or flood differences reflect temporal association only and do not establish causation without river discharge and rainfall controls."
        )

    if b_n == 0 or a_n == 0:
        confidence = "low"
        needs_review = True
        answer = (
            f"Insufficient cloud-free satellite observations were retrieved for the requested periods "
            f"({intent.period_before['start']}..{intent.period_before['end']} vs "
            f"{intent.period_after['start']}..{intent.period_after['end']}) within {radius_m} m "
            f"(before={b_n} scenes, after={a_n} scenes). Flagged for manual review."
        )
        return CalibrationOutcome(confidence=confidence, needs_review=needs_review, caveats=caveats, answer_text=answer)

    needs_review = len(review_triggers) > 0
    if not review_triggers and b_n >= 3 and a_n >= 3 and valid_frac >= 0.75:
        confidence = "high"
    elif len(review_triggers) <= 1 and b_n >= 2 and a_n >= 2 and valid_frac >= 0.55:
        confidence = "medium"
    else:
        confidence = "low"

    # 사실 기반 수치만 포함한 자연어 요약 (수치·날짜 날조 금지)
    v = analysis.values
    b_w = v.get("water_extent_before_m2", 0.0)
    a_w = v.get("water_extent_after_m2", 0.0)
    d_w = v.get("water_extent_delta_m2", 0.0)
    pct_w = v.get("water_extent_change_pct")
    pct_str = f" ({pct_w:+.1f}%)" if pct_w is not None else ""

    if intent.analysis_type == "river_barrier_removal":
        ud = analysis.upstream_downstream
        fc = analysis.flood_comparison
        up_d = ud.get("upstream_water_delta_m2", 0.0)
        dn_d = ud.get("downstream_water_delta_m2", 0.0)
        flood_txt = (
            f"Sentinel-1 permanent-water-excluded max flood extent changed from {fc['before_max_flood_extent_m2']:.0f} m2 "
            f"to {fc['after_max_flood_extent_m2']:.0f} m2 (temporal association only, causation not established)."
            if fc.get("before_max_flood_extent_m2") is not None
            else "Sentinel-1 SAR flood comparison had insufficient scenes."
        )
        answer = (
            f"Barrier status: {analysis.barrier_status}. Across {b_n} before scenes "
            f"({intent.period_before['start']} to {intent.period_before['end']}) and {a_n} after scenes "
            f"({intent.period_after['start']} to {intent.period_after['end']}) within {radius_m} m, "
            f"optical water extent changed from {b_w:.0f} m2 to {a_w:.0f} m2 (delta {d_w:+.0f} m2{pct_str}; "
            f"mean MNDWI {v['mndwi_before']:.3f} -> {v['mndwi_after']:.3f}). "
            f"Upstream water delta: {up_d:+.0f} m2; downstream water delta: {dn_d:+.0f} m2 "
            f"(connectivity: {ud.get('connectivity_source')}). {flood_txt}"
        )
    elif intent.analysis_type == "vegetation_change":
        answer = (
            f"Across {b_n} before and {a_n} after valid optical scenes within {radius_m} m, "
            f"mean NDVI changed from {v['ndvi_before']:.3f} to {v['ndvi_after']:.3f} "
            f"(delta {v['ndvi_delta']:+.3f}), and water extent changed by {d_w:+.0f} m2{pct_str}."
        )
    elif intent.analysis_type == "burn_severity":
        answer = (
            f"Across {b_n} before and {a_n} after valid optical scenes within {radius_m} m, "
            f"mean NBR changed from {v['nbr_before']:.3f} to {v['nbr_after']:.3f} "
            f"(delta {v['nbr_delta']:+.3f}, dNBR {-v['nbr_delta']:+.3f})."
        )
    elif intent.analysis_type == "built_up_change":
        answer = (
            f"Across {b_n} before and {a_n} after valid optical scenes within {radius_m} m, "
            f"mean NDBI changed from {v['ndbi_before']:.3f} to {v['ndbi_after']:.3f} "
            f"(delta {v['ndbi_delta']:+.3f}) and mean NDVI changed by {v['ndvi_delta']:+.3f}."
        )
    else:
        answer = (
            f"Across {b_n} before scenes ({intent.period_before['start']} to {intent.period_before['end']}) "
            f"and {a_n} after scenes ({intent.period_after['start']} to {intent.period_after['end']}) "
            f"within {radius_m} m, optical water extent changed from {b_w:.0f} m2 to {a_w:.0f} m2 "
            f"(delta {d_w:+.0f} m2{pct_str}; MNDWI {v['mndwi_before']:.3f} -> {v['mndwi_after']:.3f}, "
            f"NDVI {v['ndvi_before']:.3f} -> {v['ndvi_after']:.3f})."
        )

    return CalibrationOutcome(
        confidence=confidence,
        needs_review=needs_review,
        caveats=caveats,
        answer_text=answer,
    )
