"""Real windowed COG pixel analysis for Sentinel-2 L2A, Sentinel-1 RTC/GRD, and Landsat C2 L2."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.warp import transform_bounds
from rasterio.windows import Window, from_bounds
from shapely.geometry import shape
from shapely.ops import transform as shapely_transform

from .geometry_utils import WGS84, ResolvedLocation
from .hydrography import HydrographyResult
from .stac_client import StacScene, sign_asset_href

# Sentinel-2 SCL 유효 지표 클래스: 4=식생, 5=나지, 6=수체, 7=미분류
S2_VALID_SCL_CLASSES = (4, 5, 6, 7)


@dataclass
class OpticalSceneMetrics:
    """단일 광학 장면의 픽셀 기반 지표 요약."""

    scene: StacScene
    valid_fraction: float
    pixel_area_m2: float
    mndwi_mean: float
    ndwi_mean: float
    ndvi_mean: float
    nbr_mean: float
    ndbi_mean: float
    water_area_m2: float
    vegetation_area_m2: float
    built_up_area_m2: float
    burned_area_m2: float
    upstream_water_m2: float | None = None
    downstream_water_m2: float | None = None
    upstream_mndwi: float | None = None
    downstream_mndwi: float | None = None
    barrier_core_mndwi: float | None = None
    comparison_ring_mndwi: float | None = None
    mndwi_grid: np.ndarray | None = None
    rgb_preview: np.ndarray | None = None
    transform: rasterio.Affine | None = None
    crs: CRS | None = None


@dataclass
class SarSceneMetrics:
    """단일 Sentinel-1 SAR 장면의 후방산란(dB) 기반 수체 마스크 요약."""

    scene: StacScene
    valid_fraction: float
    pixel_area_m2: float
    vv_db_mean: float
    water_mask: np.ndarray
    water_area_m2: float
    upstream_water_m2: float | None = None
    downstream_water_m2: float | None = None


@dataclass
class PeriodAnalysisResult:
    """전/후 비교 광학 + SAR 통합 분석 결과."""

    before_optical: list[OpticalSceneMetrics] = field(default_factory=list)
    after_optical: list[OpticalSceneMetrics] = field(default_factory=list)
    before_sar: list[SarSceneMetrics] = field(default_factory=list)
    after_sar: list[SarSceneMetrics] = field(default_factory=list)
    mndwi_before_median: np.ndarray | None = None
    mndwi_after_median: np.ndarray | None = None
    mndwi_diff: np.ndarray | None = None
    ref_transform: rasterio.Affine | None = None
    ref_crs: CRS | None = None
    values: dict[str, Any] = field(default_factory=dict)
    units: dict[str, str] = field(default_factory=dict)
    uncertainty: dict[str, Any] = field(default_factory=dict)
    upstream_downstream: dict[str, Any] = field(default_factory=dict)
    flood_comparison: dict[str, Any] = field(default_factory=dict)
    barrier_status: str = "Uncertain"
    removal_window: dict[str, Any] = field(default_factory=dict)
    optical_sar_conflict: bool = False


def _asset_for_band(assets: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for key in candidates:
        if key in assets:
            return assets[key]
    return None


def _rasterize_zone_mask(
    geom_wgs84: dict[str, Any] | None,
    out_shape: tuple[int, int],
    transform: rasterio.Affine,
    dst_crs: CRS,
) -> np.ndarray | None:
    if not geom_wgs84:
        return None
    try:
        g = shape(geom_wgs84)
        tr = Transformer.from_crs(WGS84, dst_crs, always_xy=True)
        g_proj = shapely_transform(tr.transform, g)
        # geometry_mask는 내부를 False로 반환하므로 invert=True로 내부=True 마스크 생성
        return geometry_mask([g_proj], out_shape=out_shape, transform=transform, invert=True)
    except Exception:
        return None


def _read_band_window(
    href: str,
    collection: str,
    catalog: str,
    bbox_wgs84: tuple[float, float, float, float],
    target_shape: tuple[int, int] | None = None,
    resampling: Resampling = Resampling.bilinear,
) -> tuple[np.ndarray, rasterio.Affine, CRS] | None:
    signed = sign_asset_href(href, collection, catalog)
    try:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff"):
            with rasterio.open(signed) as src:
                left, bottom, right, top = transform_bounds(WGS84, src.crs, *bbox_wgs84)
                win = from_bounds(left, bottom, right, top, src.transform).round_offsets().round_lengths()
                win = win.intersection(Window(0, 0, src.width, src.height))
                if win.width < 4 or win.height < 4:
                    return None
                if target_shape is not None:
                    arr = src.read(1, window=win, out_shape=target_shape, resampling=resampling).astype(np.float32)
                else:
                    arr = src.read(1, window=win).astype(np.float32)
                return arr, src.window_transform(win), src.crs
    except Exception:
        return None


def analyze_optical_scene(
    scene: StacScene,
    loc: ResolvedLocation,
    hydro: HydrographyResult | None,
) -> OpticalSceneMetrics | None:
    """Sentinel-2 L2A 또는 Landsat C2 L2 단일 장면에서 AOI 윈도우 지표를 산출한다."""
    is_landsat = scene.collection == "landsat-c2-l2"
    if is_landsat:
        green_href = _asset_for_band(scene.assets, ("green", "B03"))
        red_href = _asset_for_band(scene.assets, ("red", "B04"))
        nir_href = _asset_for_band(scene.assets, ("nir08", "nir", "B08"))
        swir1_href = _asset_for_band(scene.assets, ("swir16", "B11"))
        swir2_href = _asset_for_band(scene.assets, ("swir22", "B12"))
        qa_href = _asset_for_band(scene.assets, ("qa_pixel",))
    else:
        green_href = _asset_for_band(scene.assets, ("B03", "green"))
        red_href = _asset_for_band(scene.assets, ("B04", "red"))
        nir_href = _asset_for_band(scene.assets, ("B08", "nir"))
        swir1_href = _asset_for_band(scene.assets, ("B11", "swir16"))
        swir2_href = _asset_for_band(scene.assets, ("B12", "swir22"))
        qa_href = _asset_for_band(scene.assets, ("SCL", "scl"))

    if not (green_href and red_href and nir_href and swir1_href):
        return None

    # 기준 그리드는 10m Green(B03) 밴드 사용
    g_res = _read_band_window(green_href, scene.collection, scene.source_catalog, loc.bbox_wgs84)
    if g_res is None:
        return None
    green, win_transform, crs = g_res
    h, w = green.shape
    target_shape = (h, w)

    r_res = _read_band_window(red_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape)
    n_res = _read_band_window(nir_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape)
    s1_res = _read_band_window(swir1_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape)
    if r_res is None or n_res is None or s1_res is None:
        return None
    red, nir, swir1 = r_res[0], n_res[0], s1_res[0]

    s2_res = (
        _read_band_window(swir2_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape)
        if swir2_href
        else None
    )
    swir2 = s2_res[0] if s2_res is not None else swir1

    # 유효 픽셀 마스크 구성 (구름·그림자·눈·NoData 제외)
    valid = (green > 0) & (nir > 0) & (swir1 > 0) & np.isfinite(green) & np.isfinite(nir) & np.isfinite(swir1)
    if qa_href:
        qa_res = _read_band_window(
            qa_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape, Resampling.nearest
        )
        if qa_res is not None:
            qa_arr = qa_res[0].astype(np.int32)
            if is_landsat:
                # Landsat QA_PIXEL: bit 1(dilated cloud), 3(cloud), 4(cloud shadow), 5(snow) 제외
                bad_bits = (qa_arr & ((1 << 1) | (1 << 3) | (1 << 4) | (1 << 5))) != 0
                valid &= ~bad_bits
            else:
                valid &= np.isin(qa_arr, S2_VALID_SCL_CLASSES)

    aoi_mask = _rasterize_zone_mask(loc.aoi_geometry, target_shape, win_transform, crs)
    if aoi_mask is None or aoi_mask.sum() < 10:
        aoi_mask = np.ones(target_shape, dtype=bool)

    aoi_valid = aoi_mask & valid
    valid_fraction = float(aoi_valid.sum()) / float(max(1, int(aoi_mask.sum())))
    if valid_fraction < 0.40:
        return None

    eps = 1e-6
    mndwi = (green - swir1) / (green + swir1 + eps)
    ndwi = (green - nir) / (green + nir + eps)
    ndvi = (nir - red) / (nir + red + eps)
    nbr = (nir - swir2) / (nir + swir2 + eps)
    ndbi = (swir1 - nir) / (swir1 + nir + eps)

    mndwi_clean = np.where(valid, mndwi, np.nan)
    pixel_area_m2 = abs(float(win_transform.a) * float(win_transform.e))
    # 위경도 CRS(단위: 도)인 경우 미터 면적으로 환산
    if crs.is_geographic:
        lat_rad = math.radians(loc.center_lat)
        pixel_area_m2 = abs(float(win_transform.a) * 111320.0 * math.cos(lat_rad) * float(win_transform.e) * 110540.0)

    water_px = aoi_valid & (mndwi > 0.0)
    veg_px = aoi_valid & (ndvi > 0.35)
    built_px = aoi_valid & (ndbi > 0.05) & (ndvi < 0.25) & (mndwi <= 0.0)
    burn_px = aoi_valid & (nbr < 0.1) & (ndvi < 0.2) & (mndwi <= 0.0)

    def _zone_stats(zgeom: dict[str, Any] | None) -> tuple[float | None, float | None]:
        zm = _rasterize_zone_mask(zgeom, target_shape, win_transform, crs)
        if zm is None:
            return None, None
        zv = zm & valid
        if zv.sum() < 5:
            return None, None
        return float((zv & (mndwi > 0.0)).sum()) * pixel_area_m2, float(np.nanmean(mndwi[zv]))

    up_w, up_m = _zone_stats(hydro.upstream_polygon_wgs84 if hydro else None)
    down_w, down_m = _zone_stats(hydro.downstream_polygon_wgs84 if hydro else None)
    _, core_m = _zone_stats(loc.barrier_core)
    _, ring_m = _zone_stats(loc.comparison_ring)

    # 시각화용 False-Color/RGB 프리뷰 (NIR, Red, Green 정규화)
    def _norm(band: np.ndarray) -> np.ndarray:
        vals = band[valid]
        if vals.size < 10:
            return np.zeros_like(band, dtype=np.uint8)
        lo, hi = float(np.percentile(vals, 2)), float(np.percentile(vals, 98))
        scaled = np.clip((band - lo) / max(hi - lo, 1e-3), 0.0, 1.0)
        return (scaled * 255.0).astype(np.uint8)

    rgb_preview = np.stack([_norm(nir), _norm(red), _norm(green)], axis=-1)

    return OpticalSceneMetrics(
        scene=scene,
        valid_fraction=round(valid_fraction, 4),
        pixel_area_m2=pixel_area_m2,
        mndwi_mean=round(float(np.mean(mndwi[aoi_valid])), 4),
        ndwi_mean=round(float(np.mean(ndwi[aoi_valid])), 4),
        ndvi_mean=round(float(np.mean(ndvi[aoi_valid])), 4),
        nbr_mean=round(float(np.mean(nbr[aoi_valid])), 4),
        ndbi_mean=round(float(np.mean(ndbi[aoi_valid])), 4),
        water_area_m2=round(float(water_px.sum()) * pixel_area_m2, 1),
        vegetation_area_m2=round(float(veg_px.sum()) * pixel_area_m2, 1),
        built_up_area_m2=round(float(built_px.sum()) * pixel_area_m2, 1),
        burned_area_m2=round(float(burn_px.sum()) * pixel_area_m2, 1),
        upstream_water_m2=round(up_w, 1) if up_w is not None else None,
        downstream_water_m2=round(down_w, 1) if down_w is not None else None,
        upstream_mndwi=round(up_m, 4) if up_m is not None else None,
        downstream_mndwi=round(down_m, 4) if down_m is not None else None,
        barrier_core_mndwi=round(core_m, 4) if core_m is not None else None,
        comparison_ring_mndwi=round(ring_m, 4) if ring_m is not None else None,
        mndwi_grid=mndwi_clean,
        rgb_preview=rgb_preview,
        transform=win_transform,
        crs=crs,
    )


def analyze_sar_scene(
    scene: StacScene,
    loc: ResolvedLocation,
    hydro: HydrographyResult | None,
    target_shape: tuple[int, int] = (128, 128),
) -> SarSceneMetrics | None:
    """Sentinel-1 RTC/GRD VV 편파 후방산란(dB) 기반 수체·홍수 마스크를 계산한다."""
    vv_href = _asset_for_band(scene.assets, ("vv", "VV"))
    if not vv_href:
        return None
    res = _read_band_window(vv_href, scene.collection, scene.source_catalog, loc.bbox_wgs84, target_shape)
    if res is None:
        return None
    vv, win_transform, crs = res
    valid = np.isfinite(vv) & (vv > 0)
    aoi_mask = _rasterize_zone_mask(loc.aoi_geometry, target_shape, win_transform, crs)
    if aoi_mask is None or aoi_mask.sum() < 10:
        aoi_mask = np.ones(target_shape, dtype=bool)
    aoi_valid = aoi_mask & valid
    valid_fraction = float(aoi_valid.sum()) / float(max(1, int(aoi_mask.sum())))
    if valid_fraction < 0.40:
        return None

    # 선형 강도값이면 dB로 변환 (이미 음수 dB 값이면 그대로 사용)
    med_val = float(np.median(vv[aoi_valid]))
    vv_db = 10.0 * np.log10(np.maximum(vv, 1e-6)) if med_val > 0.0 else vv
    water_mask = aoi_valid & (vv_db < -16.0)

    pixel_area_m2 = abs(float(win_transform.a) * float(win_transform.e))
    if crs.is_geographic:
        lat_rad = math.radians(loc.center_lat)
        pixel_area_m2 = abs(float(win_transform.a) * 111320.0 * math.cos(lat_rad) * float(win_transform.e) * 110540.0)

    up_m = _rasterize_zone_mask(hydro.upstream_polygon_wgs84 if hydro else None, target_shape, win_transform, crs)
    down_m = _rasterize_zone_mask(hydro.downstream_polygon_wgs84 if hydro else None, target_shape, win_transform, crs)

    return SarSceneMetrics(
        scene=scene,
        valid_fraction=round(valid_fraction, 4),
        pixel_area_m2=pixel_area_m2,
        vv_db_mean=round(float(np.mean(vv_db[aoi_valid])), 3),
        water_mask=water_mask,
        water_area_m2=round(float(water_mask.sum()) * pixel_area_m2, 1),
        upstream_water_m2=round(float((water_mask & up_m).sum()) * pixel_area_m2, 1) if up_m is not None else None,
        downstream_water_m2=round(float((water_mask & down_m).sum()) * pixel_area_m2, 1) if down_m is not None else None,
    )


def _mean_and_ci(vals: list[float]) -> tuple[float, float, float]:
    """평균, 표준편차, 95% 신뢰구간 반폭을 계산한다."""
    if not vals:
        return 0.0, 0.0, 0.0
    arr = np.asarray(vals, dtype=np.float64)
    mean = float(np.mean(arr))
    if arr.size == 1:
        return mean, 0.0, 0.0
    std = float(np.std(arr, ddof=1))
    ci95 = 1.96 * std / math.sqrt(float(arr.size))
    return mean, std, ci95


def _pct_change(before: float, after: float) -> float | None:
    if abs(before) < 100.0:
        return None
    return round(((after - before) / before) * 100.0, 2)


def aggregate_period_metrics(
    before_opt: list[OpticalSceneMetrics],
    after_opt: list[OpticalSceneMetrics],
    before_sar: list[SarSceneMetrics],
    after_sar: list[SarSceneMetrics],
    hydro: HydrographyResult | None,
) -> PeriodAnalysisResult:
    """전/후 광학·SAR 장면 지표를 집계하고 상/하류 변화, 홍수 비교, 배리어 상태를 산출한다."""
    res = PeriodAnalysisResult(
        before_optical=before_opt,
        after_optical=after_opt,
        before_sar=before_sar,
        after_sar=after_sar,
    )

    # 동일 그리드 정렬 후 MNDWI 전/후 중앙값 래스터 및 변화 래스터 생성
    if before_opt and after_opt and before_opt[0].mndwi_grid is not None:
        ref_shape = before_opt[0].mndwi_grid.shape
        res.ref_transform = before_opt[0].transform
        res.ref_crs = before_opt[0].crs

        b_stack = [s.mndwi_grid for s in before_opt if s.mndwi_grid is not None and s.mndwi_grid.shape == ref_shape]
        a_stack = [s.mndwi_grid for s in after_opt if s.mndwi_grid is not None and s.mndwi_grid.shape == ref_shape]
        if b_stack and a_stack:
            with np.errstate(all="ignore"):
                b_arr = np.stack(b_stack, axis=0)
                a_arr = np.stack(a_stack, axis=0)
                b_valid = np.any(np.isfinite(b_arr), axis=0)
                a_valid = np.any(np.isfinite(a_arr), axis=0)
                b_med = np.full(ref_shape, np.nan, dtype=np.float32)
                a_med = np.full(ref_shape, np.nan, dtype=np.float32)
                if np.any(b_valid):
                    b_med[b_valid] = np.nanmedian(b_arr[:, b_valid], axis=0).astype(np.float32)
                if np.any(a_valid):
                    a_med[a_valid] = np.nanmedian(a_arr[:, a_valid], axis=0).astype(np.float32)
            res.mndwi_before_median = b_med
            res.mndwi_after_median = a_med
            res.mndwi_diff = (a_med - b_med).astype(np.float32)

    b_water, b_w_std, b_w_ci = _mean_and_ci([s.water_area_m2 for s in before_opt])
    a_water, a_w_std, a_w_ci = _mean_and_ci([s.water_area_m2 for s in after_opt])
    b_mndwi, b_m_std, _ = _mean_and_ci([s.mndwi_mean for s in before_opt])
    a_mndwi, a_m_std, _ = _mean_and_ci([s.mndwi_mean for s in after_opt])
    b_ndvi, _, _ = _mean_and_ci([s.ndvi_mean for s in before_opt])
    a_ndvi, _, _ = _mean_and_ci([s.ndvi_mean for s in after_opt])
    b_nbr, _, _ = _mean_and_ci([s.nbr_mean for s in before_opt])
    a_nbr, _, _ = _mean_and_ci([s.nbr_mean for s in after_opt])
    b_ndbi, _, _ = _mean_and_ci([s.ndbi_mean for s in before_opt])
    a_ndbi, _, _ = _mean_and_ci([s.ndbi_mean for s in after_opt])

    water_delta_m2 = round(a_water - b_water, 1)
    water_pct = _pct_change(b_water, a_water)

    res.values = {
        "valid_scene_count_before": len(before_opt),
        "valid_scene_count_after": len(after_opt),
        "sar_scene_count_before": len(before_sar),
        "sar_scene_count_after": len(after_sar),
        "water_extent_before_m2": round(b_water, 1),
        "water_extent_after_m2": round(a_water, 1),
        "water_extent_delta_m2": water_delta_m2,
        "water_extent_change_pct": water_pct,
        "mndwi_before": round(b_mndwi, 4),
        "mndwi_after": round(a_mndwi, 4),
        "mndwi_delta": round(a_mndwi - b_mndwi, 4),
        "ndvi_before": round(b_ndvi, 4),
        "ndvi_after": round(a_ndvi, 4),
        "ndvi_delta": round(a_ndvi - b_ndvi, 4),
        "nbr_before": round(b_nbr, 4),
        "nbr_after": round(a_nbr, 4),
        "nbr_delta": round(a_nbr - b_nbr, 4),
        "ndbi_before": round(b_ndbi, 4),
        "ndbi_after": round(a_ndbi, 4),
        "ndbi_delta": round(a_ndbi - b_ndbi, 4),
    }
    res.units = {
        "water_extent_before_m2": "m2",
        "water_extent_after_m2": "m2",
        "water_extent_delta_m2": "m2",
        "water_extent_change_pct": "percent",
        "mndwi_before": "index (-1 to 1)",
        "mndwi_after": "index (-1 to 1)",
        "mndwi_delta": "index_delta",
        "ndvi_delta": "index_delta",
        "nbr_delta": "index_delta",
        "ndbi_delta": "index_delta",
    }
    res.uncertainty = {
        "water_extent_before_std_m2": round(b_w_std, 1),
        "water_extent_after_std_m2": round(a_w_std, 1),
        "water_extent_delta_ci95_m2": round(math.hypot(b_w_ci, a_w_ci), 1),
        "mndwi_before_std": round(b_m_std, 4),
        "mndwi_after_std": round(a_m_std, 4),
        "mean_valid_pixel_fraction": round(
            float(np.mean([s.valid_fraction for s in (before_opt + after_opt)])) if (before_opt or after_opt) else 0.0,
            4,
        ),
    }

    # 상류/하류 수체 면적 및 MNDWI 비교
    up_b_vals = [s.upstream_water_m2 for s in before_opt if s.upstream_water_m2 is not None]
    up_a_vals = [s.upstream_water_m2 for s in after_opt if s.upstream_water_m2 is not None]
    dn_b_vals = [s.downstream_water_m2 for s in before_opt if s.downstream_water_m2 is not None]
    dn_a_vals = [s.downstream_water_m2 for s in after_opt if s.downstream_water_m2 is not None]

    up_b, _, _ = _mean_and_ci(up_b_vals)
    up_a, _, _ = _mean_and_ci(up_a_vals)
    dn_b, _, _ = _mean_and_ci(dn_b_vals)
    dn_a, _, _ = _mean_and_ci(dn_a_vals)

    res.upstream_downstream = {
        "connectivity_source": hydro.connectivity_source if hydro else "none",
        "upstream_water_before_m2": round(up_b, 1),
        "upstream_water_after_m2": round(up_a, 1),
        "upstream_water_delta_m2": round(up_a - up_b, 1),
        "upstream_water_change_pct": _pct_change(up_b, up_a),
        "downstream_water_before_m2": round(dn_b, 1),
        "downstream_water_after_m2": round(dn_a, 1),
        "downstream_water_delta_m2": round(dn_a - dn_b, 1),
        "downstream_water_change_pct": _pct_change(dn_b, dn_a),
        "elevation_upstream_m": hydro.elevation_upstream_m if hydro else None,
        "elevation_downstream_m": hydro.elevation_downstream_m if hydro else None,
        "units": "m2",
    }

    # Sentinel-1 SAR 상시 수체 제외 홍수 면적 비교 (비인과성 명시)
    all_sar = before_sar + after_sar
    if before_sar and after_sar:
        freq = np.mean(np.stack([s.water_mask.astype(np.float32) for s in all_sar], axis=0), axis=0)
        permanent_mask = freq >= 0.70
        b_floods = [float((s.water_mask & ~permanent_mask).sum()) * s.pixel_area_m2 for s in before_sar]
        a_floods = [float((s.water_mask & ~permanent_mask).sum()) * s.pixel_area_m2 for s in after_sar]
        bf_max, af_max = max(b_floods), max(a_floods)
        bf_mean, af_mean = float(np.mean(b_floods)), float(np.mean(a_floods))
        sar_b_mean = float(np.mean([s.water_area_m2 for s in before_sar]))
        sar_a_mean = float(np.mean([s.water_area_m2 for s in after_sar]))
        sar_delta = sar_a_mean - sar_b_mean
        if abs(water_delta_m2) > 5000.0 and abs(sar_delta) > 5000.0 and (water_delta_m2 * sar_delta < 0):
            res.optical_sar_conflict = True
        res.flood_comparison = {
            "sensor": "Sentinel-1 SAR (permanent water excluded at >=70% persistence)",
            "before_max_flood_extent_m2": round(bf_max, 1),
            "after_max_flood_extent_m2": round(af_max, 1),
            "before_mean_flood_extent_m2": round(bf_mean, 1),
            "after_mean_flood_extent_m2": round(af_mean, 1),
            "delta_max_flood_extent_m2": round(af_max - bf_max, 1),
            "flood_extent_larger_after": bool(af_max > bf_max * 1.15 and (af_max - bf_max) > 2500.0),
            "permanent_water_excluded_m2": round(float(permanent_mask.sum()) * all_sar[0].pixel_area_m2, 1),
            "causation_established": False,
            "causation_note": "Observed before/after flood differences represent temporal association only and do not establish causation without hydrological discharge and precipitation controls.",
            "units": "m2",
        }
    else:
        res.flood_comparison = {
            "sensor": "Sentinel-1 SAR unavailable for one or both periods",
            "before_max_flood_extent_m2": None,
            "after_max_flood_extent_m2": None,
            "flood_extent_larger_after": None,
            "causation_established": False,
            "causation_note": "Insufficient Sentinel-1 SAR scenes to compare episodic flood extent; temporal association never establishes causation.",
            "units": "m2",
        }

    # 강 배리어/댐 철거 상태 및 철거 구간 판정 (근거 부족 시 보수적으로 Uncertain 유지)
    up_pct = _pct_change(up_b, up_a)
    has_removed_osm = bool(hydro and hydro.removed_barrier_tags)
    has_active_osm_barrier = bool(hydro and hydro.osm_barriers)
    enough_scenes = len(before_opt) >= 2 and len(after_opt) >= 2

    if enough_scenes and (
        (up_pct is not None and up_pct <= -25.0 and (up_b - up_a) >= 5000.0)
        or (water_pct is not None and water_pct <= -30.0 and (b_water - a_water) >= 10000.0)
        or (has_removed_osm and water_delta_m2 < -2000.0)
    ):
        res.barrier_status = "Absent"
        latest_before = max(s.scene.capture_date for s in before_opt)
        earliest_after = min(s.scene.capture_date for s in after_opt)
        res.removal_window = {
            "latest_before_observation": latest_before,
            "earliest_after_observation": earliest_after,
            "basis": "Multi-scene upstream/impoundment water contraction" + (" corroborated by OSM disused/was barrier tag" if has_removed_osm else ""),
            "supporting_scene_ids": [before_opt[-1].scene.item_id, after_opt[0].scene.item_id],
        }
    elif enough_scenes and has_active_osm_barrier and (water_pct is None or abs(water_pct) < 15.0):
        res.barrier_status = "Present"
        res.removal_window = {
            "latest_before_observation": max(s.scene.capture_date for s in before_opt),
            "earliest_after_observation": min(s.scene.capture_date for s in after_opt),
            "basis": "OSM lists an active barrier and optical water extent remained stable within tolerance",
            "supporting_scene_ids": [before_opt[-1].scene.item_id, after_opt[0].scene.item_id],
        }
    else:
        res.barrier_status = "Uncertain"
        res.removal_window = {
            "latest_before_observation": max((s.scene.capture_date for s in before_opt), default=None),
            "earliest_after_observation": min((s.scene.capture_date for s in after_opt), default=None),
            "basis": "No conclusive multi-scene impoundment drawdown or corroborated barrier-removal signature detected at 10 m Sentinel-2 resolution",
            "supporting_scene_ids": [s.scene.item_id for s in (before_opt[:1] + after_opt[:1])],
        }

    return res
