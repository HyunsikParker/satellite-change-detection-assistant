"""Spatial and visual artifact generator: Cloud-Optimized GeoTIFF, GeoJSON, and before/after PNG chips."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.features import shapes as raster_shapes
from shapely.geometry import mapping, shape
from shapely.ops import transform as shapely_transform

from .geometry_utils import WGS84, ResolvedLocation
from .hydrography import HydrographyResult
from .raster_analysis import PeriodAnalysisResult


def _write_cog_float32(
    path: Path,
    array: np.ndarray,
    transform: rasterio.Affine,
    crs: Any,
) -> bool:
    """타일링·압축·오버뷰가 포함된 Cloud-Optimized GeoTIFF(COG)를 생성한다."""
    data = np.where(np.isfinite(array), array, -9999.0).astype(np.float32)
    h, w = data.shape
    block_h = max(16, min(256, (h // 16) * 16 or 16))
    block_w = max(16, min(256, (w // 16) * 16 or 16))
    profile = {
        "driver": "GTiff",
        "height": h,
        "width": w,
        "count": 1,
        "dtype": "float32",
        "crs": crs,
        "transform": transform,
        "nodata": -9999.0,
        "tiled": True,
        "blockxsize": block_w,
        "blockysize": block_h,
        "compress": "DEFLATE",
    }
    try:
        with rasterio.open(path, "w", **profile) as dst:
            dst.write(data, 1)
            if h >= 64 and w >= 64:
                dst.build_overviews([2, 4], Resampling.average)
                dst.update_tags(ns="rio_overview", resampling="average")
        return True
    except Exception:
        return False


def _write_change_polygons(
    path: Path,
    mndwi_diff: np.ndarray,
    transform: rasterio.Affine,
    crs: Any,
) -> dict[str, Any]:
    """유의미한 MNDWI 변화(|delta| >= 0.15) 픽셀을 WGS84 GeoJSON 폴리곤으로 벡터화한다."""
    cls = np.zeros(mndwi_diff.shape, dtype=np.int16)
    cls[np.isfinite(mndwi_diff) & (mndwi_diff >= 0.15)] = 1   # water_gain
    cls[np.isfinite(mndwi_diff) & (mndwi_diff <= -0.15)] = -1  # water_loss

    tr = Transformer.from_crs(crs, WGS84, always_xy=True)
    features: list[dict[str, Any]] = []
    for geom_dict, val in raster_shapes(cls, mask=(cls != 0), transform=transform):
        val_i = int(val)
        if val_i == 0:
            continue
        geom_wgs = shapely_transform(tr.transform, shape(geom_dict))
        if geom_wgs.is_empty:
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "change_class": "water_gain" if val_i > 0 else "water_loss",
                    "mndwi_delta_threshold": 0.15,
                },
                "geometry": mapping(geom_wgs),
            }
        )
        if len(features) >= 150:
            break

    fc = {"type": "FeatureCollection", "features": features}
    path.write_text(json.dumps(fc, indent=2) + "\n", encoding="utf-8")
    return fc


def _write_png_chips(
    out_dir: Path,
    analysis: PeriodAnalysisResult,
    loc: ResolvedLocation,
) -> list[str]:
    """Before/After 위성 칩과 MNDWI 변화 비교 PNG 이미지를 생성한다."""
    created: list[str] = []
    b_opt = analysis.before_optical
    a_opt = analysis.after_optical
    if not b_opt or not a_opt:
        return created

    b_chip = b_opt[-1]
    a_chip = a_opt[-1]

    if b_chip.rgb_preview is not None:
        fig, ax = plt.subplots(figsize=(4.2, 4.2), dpi=130)
        ax.imshow(b_chip.rgb_preview)
        ax.set_title(f"Before ({b_chip.scene.capture_date})\n{b_chip.scene.item_id[:28]}", fontsize=8)
        ax.axis("off")
        fig.tight_layout(pad=0.4)
        fig.savefig(out_dir / "before_chip.png")
        plt.close(fig)
        created.append("before_chip.png")

    if a_chip.rgb_preview is not None:
        fig, ax = plt.subplots(figsize=(4.2, 4.2), dpi=130)
        ax.imshow(a_chip.rgb_preview)
        ax.set_title(f"After ({a_chip.scene.capture_date})\n{a_chip.scene.item_id[:28]}", fontsize=8)
        ax.axis("off")
        fig.tight_layout(pad=0.4)
        fig.savefig(out_dir / "after_chip.png")
        plt.close(fig)
        created.append("after_chip.png")

    if analysis.mndwi_diff is not None:
        fig, axes = plt.subplots(1, 3, figsize=(11.5, 3.8), dpi=130)
        if b_chip.rgb_preview is not None:
            axes[0].imshow(b_chip.rgb_preview)
        axes[0].set_title(f"Before FCC ({b_chip.scene.capture_date})", fontsize=9)
        axes[0].axis("off")

        if a_chip.rgb_preview is not None:
            axes[1].imshow(a_chip.rgb_preview)
        axes[1].set_title(f"After FCC ({a_chip.scene.capture_date})", fontsize=9)
        axes[1].axis("off")

        im = axes[2].imshow(analysis.mndwi_diff, cmap="RdBu", vmin=-0.5, vmax=0.5)
        axes[2].set_title(f"MNDWI Change (After - Before)\n({loc.center_lat:.4f}, {loc.center_lon:.4f})", fontsize=9)
        axes[2].axis("off")
        fig.colorbar(im, ax=axes[2], fraction=0.046, pad=0.04, label="Delta MNDWI")
        fig.tight_layout(pad=0.6)
        fig.savefig(out_dir / "comparison_chip.png")
        plt.close(fig)
        created.append("comparison_chip.png")

    return created


def generate_run_artifacts(
    out_dir: Path,
    loc: ResolvedLocation,
    hydro: HydrographyResult | None,
    analysis: PeriodAnalysisResult,
) -> dict[str, str]:
    """COG 래스터, GeoJSON 폴리곤/구역/하천, PNG 비교 칩을 생성하고 파일 목록을 반환한다."""
    out_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str] = {}

    zones_fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": z["name"], "role": z.get("role"), "area_m2": z.get("area_m2")},
                "geometry": z["geometry"],
            }
            for z in loc.named_zones
        ],
    }
    (out_dir / "zones.geojson").write_text(json.dumps(zones_fc, indent=2) + "\n", encoding="utf-8")
    artifacts["zones_geojson"] = "zones.geojson"

    if hydro is not None:
        (out_dir / "connected_reaches.geojson").write_text(
            json.dumps(hydro.connected_reaches_geojson, indent=2) + "\n",
            encoding="utf-8",
        )
        artifacts["connected_reaches_geojson"] = "connected_reaches.geojson"

    if analysis.mndwi_diff is not None and analysis.ref_transform is not None and analysis.ref_crs is not None:
        if _write_cog_float32(out_dir / "mndwi_change_cog.tif", analysis.mndwi_diff, analysis.ref_transform, analysis.ref_crs):
            artifacts["change_cog"] = "mndwi_change_cog.tif"
        _write_change_polygons(out_dir / "change_polygons.geojson", analysis.mndwi_diff, analysis.ref_transform, analysis.ref_crs)
        artifacts["change_polygons_geojson"] = "change_polygons.geojson"

    for png_name in _write_png_chips(out_dir, analysis, loc):
        artifacts[png_name.replace(".png", "")] = png_name

    return artifacts
