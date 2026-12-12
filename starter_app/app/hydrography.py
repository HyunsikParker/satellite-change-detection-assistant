"""Hydrography retrieval (OSM Overpass + Copernicus DEM) and upstream/downstream reach delineation."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

import httpx
import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds
from shapely.geometry import LineString, Point, mapping
from shapely.ops import transform as shapely_transform

from .config import (
    HTTP_CONNECT_TIMEOUT_S,
    MAX_JSON_RESPONSE_BYTES,
    OVERPASS_ENDPOINTS,
    OVERPASS_READ_TIMEOUT_S,
    validate_external_url,
)
from .geometry_utils import WGS84, ResolvedLocation
from .stac_client import StacScene, search_copernicus_dem, sign_asset_href


@dataclass
class HydrographyResult:
    """연결 하천 구간(상류/하류), 배리어 기록 및 DEM 고도 컨텍스트."""

    connectivity_source: str
    osm_verified: bool
    dem_verified: bool
    upstream_polygon_wgs84: dict[str, Any]
    downstream_polygon_wgs84: dict[str, Any]
    connected_reaches_geojson: dict[str, Any]
    osm_barriers: list[dict[str, Any]] = field(default_factory=list)
    removed_barrier_tags: list[dict[str, Any]] = field(default_factory=list)
    upstream_length_m: float = 0.0
    downstream_length_m: float = 0.0
    elevation_upstream_m: float | None = None
    elevation_downstream_m: float | None = None
    dem_scene: StacScene | None = None
    osm_element_count: int = 0


def _read_dem_window(
    dem_scene: StacScene,
    bbox_wgs84: tuple[float, float, float, float],
) -> tuple[np.ndarray, rasterio.Affine, CRS] | None:
    """Copernicus DEM GLO-30 COG에서 AOI 윈도우만 HTTP range read로 읽는다."""
    href = dem_scene.assets.get("data")
    if not href:
        return None
    signed = sign_asset_href(href, dem_scene.collection, dem_scene.source_catalog)
    try:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff"):
            with rasterio.open(signed) as src:
                left, bottom, right, top = transform_bounds(WGS84, src.crs, *bbox_wgs84)
                win = from_bounds(left, bottom, right, top, src.transform).round_offsets().round_lengths()
                win = win.intersection(rasterio.windows.Window(0, 0, src.width, src.height))
                if win.width < 2 or win.height < 2:
                    return None
                arr = src.read(1, window=win).astype(np.float32)
                win_transform = src.window_transform(win)
                return arr, win_transform, src.crs
    except Exception:
        return None


def _sample_dem_lonlat(
    dem_data: tuple[np.ndarray, rasterio.Affine, CRS] | None,
    lon: float,
    lat: float,
) -> float | None:
    if dem_data is None:
        return None
    arr, transform, crs = dem_data
    tr = Transformer.from_crs(WGS84, crs, always_xy=True)
    x, y = tr.transform(lon, lat)
    inv = ~transform
    col_f, row_f = inv * (x, y)
    r, c = int(round(row_f)), int(round(col_f))
    if 0 <= r < arr.shape[0] and 0 <= c < arr.shape[1]:
        val = float(arr[r, c])
        if math.isfinite(val) and val > -500.0:
            return val
    return None


def _query_overpass(lat: float, lon: float, radius_m: int) -> list[dict[str, Any]] | None:
    """다중 Overpass 미러를 순차 시도해 하천/배리어 및 철거 이력 태그를 조회한다."""
    query_radius = max(800, min(3500, int(radius_m * 1.3)))
    query = (
        f"[out:json][timeout:18];"
        f"("
        f'way(around:{query_radius},{lat},{lon})[waterway~"river|stream|canal|dam|weir|lock_gate"];'
        f'node(around:{query_radius},{lat},{lon})[waterway~"dam|weir|lock_gate"];'
        f'way(around:{query_radius},{lat},{lon})["disused:waterway"~"dam|weir"];'
        f'node(around:{query_radius},{lat},{lon})["disused:waterway"~"dam|weir"];'
        f'way(around:{query_radius},{lat},{lon})["was:waterway"~"dam|weir"];'
        f'node(around:{query_radius},{lat},{lon})["was:waterway"~"dam|weir"];'
        f");out geom;"
    )
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            validate_external_url(endpoint)
            with httpx.Client(
                timeout=httpx.Timeout(OVERPASS_READ_TIMEOUT_S, connect=HTTP_CONNECT_TIMEOUT_S),
                follow_redirects=False,
                headers={"User-Agent": "SatelliteChangeDetectionAssistant/1.0"},
            ) as client:
                resp = client.post(endpoint, data={"data": query})
                if resp.status_code != 200:
                    continue
                if len(resp.content) > MAX_JSON_RESPONSE_BYTES:
                    continue
                payload = resp.json()
                elements = payload.get("elements")
                if isinstance(elements, list):
                    return elements
        except Exception:
            continue
    return None


def _dem_gradient_reaches(
    loc: ResolvedLocation,
    dem_data: tuple[np.ndarray, rasterio.Affine, CRS] | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], float, float, float | None, float | None]:
    """Overpass 미응답 시 Copernicus DEM 고도 경사로부터 상류/하류 구간을 도출한다."""
    to_utm = Transformer.from_crs(WGS84, CRS.from_epsg(loc.utm_epsg), always_xy=True)
    to_wgs = Transformer.from_crs(CRS.from_epsg(loc.utm_epsg), WGS84, always_xy=True)
    cx, cy = to_utm.transform(loc.center_lon, loc.center_lat)

    # DEM 평균 경사 벡터 계산 (고도가 높은 방향 = upstream, 낮은 방향 = downstream)
    ux, uy = 0.0, 1.0
    elev_up: float | None = None
    elev_down: float | None = None

    if dem_data is not None:
        arr, _, _ = dem_data
        valid = np.where(np.isfinite(arr) & (arr > -500.0), arr, np.nan)
        if np.isfinite(valid).sum() >= 9:
            med = float(np.nanmedian(valid))
            filled = np.where(np.isfinite(valid), valid, med)
            gy, gx = np.gradient(filled)
            # 영상 행(y)은 북->남 증가이므로 지리 북쪽 방향은 -gy
            mean_gx = float(np.nanmean(gx))
            mean_gy = float(-np.nanmean(gy))
            norm = math.hypot(mean_gx, mean_gy)
            if norm > 1e-6:
                ux, uy = mean_gx / norm, mean_gy / norm

    reach_len = float(min(max(loc.radius_m * 0.85, 250.0), 2500.0))
    buf_w = float(min(max(loc.radius_m * 0.28, 75.0), 350.0))

    up_line_utm = LineString([(cx, cy), (cx + ux * reach_len, cy + uy * reach_len)])
    down_line_utm = LineString([(cx, cy), (cx - ux * reach_len, cy - uy * reach_len)])

    up_line_wgs = shapely_transform(to_wgs.transform, up_line_utm)
    down_line_wgs = shapely_transform(to_wgs.transform, down_line_utm)
    up_poly_wgs = shapely_transform(to_wgs.transform, up_line_utm.buffer(buf_w))
    down_poly_wgs = shapely_transform(to_wgs.transform, down_line_utm.buffer(buf_w))

    up_end = up_line_wgs.coords[-1]
    down_end = down_line_wgs.coords[-1]
    elev_up = _sample_dem_lonlat(dem_data, up_end[0], up_end[1])
    elev_down = _sample_dem_lonlat(dem_data, down_end[0], down_end[1])

    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "reach_role": "upstream",
                    "source": "copernicus_dem_gradient" if dem_data is not None else "geometric_fallback",
                    "length_m": round(reach_len, 1),
                    "elevation_m": round(elev_up, 2) if elev_up is not None else None,
                },
                "geometry": mapping(up_line_wgs),
            },
            {
                "type": "Feature",
                "properties": {
                    "reach_role": "downstream",
                    "source": "copernicus_dem_gradient" if dem_data is not None else "geometric_fallback",
                    "length_m": round(reach_len, 1),
                    "elevation_m": round(elev_down, 2) if elev_down is not None else None,
                },
                "geometry": mapping(down_line_wgs),
            },
        ],
    }
    return (
        mapping(up_poly_wgs),
        mapping(down_poly_wgs),
        fc,
        round(reach_len, 1),
        round(reach_len, 1),
        round(elev_up, 2) if elev_up is not None else None,
        round(elev_down, 2) if elev_down is not None else None,
    )


def analyze_hydrography(loc: ResolvedLocation) -> HydrographyResult:
    """OSM 하천·배리어 정보와 Copernicus DEM 고도를 결합해 상/하류 연결 구간을 판별한다."""
    dem_scene = search_copernicus_dem(loc.bbox_wgs84)
    dem_data = _read_dem_window(dem_scene, loc.bbox_wgs84) if dem_scene else None
    dem_verified = dem_data is not None

    elements = _query_overpass(loc.center_lat, loc.center_lon, loc.radius_m)
    if elements is None:
        up_poly, down_poly, fc, up_len, down_len, e_up, e_down = _dem_gradient_reaches(loc, dem_data)
        return HydrographyResult(
            connectivity_source="copernicus_dem_fallback" if dem_verified else "unresolved_geometric_fallback",
            osm_verified=False,
            dem_verified=dem_verified,
            upstream_polygon_wgs84=up_poly,
            downstream_polygon_wgs84=down_poly,
            connected_reaches_geojson=fc,
            upstream_length_m=up_len,
            downstream_length_m=down_len,
            elevation_upstream_m=e_up,
            elevation_downstream_m=e_down,
            dem_scene=dem_scene,
            osm_element_count=0,
        )

    barriers: list[dict[str, Any]] = []
    removed_tags: list[dict[str, Any]] = []
    waterway_lines: list[tuple[LineString, dict[str, Any]]] = []

    for el in elements:
        tags = el.get("tags") or {}
        ww = tags.get("waterway", "")
        if any(k in tags for k in ("disused:waterway", "was:waterway", "abandoned:waterway", "demolished:waterway")):
            removed_tags.append({"osm_id": el.get("id"), "type": el.get("type"), "tags": tags})
        if ww in ("dam", "weir", "lock_gate"):
            barriers.append({"osm_id": el.get("id"), "type": el.get("type"), "waterway": ww, "name": tags.get("name")})
        elif el.get("type") == "way" and ww in ("river", "stream", "canal"):
            geom_pts = el.get("geometry") or []
            coords = [(p["lon"], p["lat"]) for p in geom_pts if "lon" in p and "lat" in p]
            if len(coords) >= 2:
                waterway_lines.append((LineString(coords), tags))

    if not waterway_lines:
        up_poly, down_poly, fc, up_len, down_len, e_up, e_down = _dem_gradient_reaches(loc, dem_data)
        return HydrographyResult(
            connectivity_source="copernicus_dem_fallback" if dem_verified else "osm_no_waterway_found",
            osm_verified=True,
            dem_verified=dem_verified,
            upstream_polygon_wgs84=up_poly,
            downstream_polygon_wgs84=down_poly,
            connected_reaches_geojson=fc,
            osm_barriers=barriers,
            removed_barrier_tags=removed_tags,
            upstream_length_m=up_len,
            downstream_length_m=down_len,
            elevation_upstream_m=e_up,
            elevation_downstream_m=e_down,
            dem_scene=dem_scene,
            osm_element_count=len(elements),
        )

    to_utm = Transformer.from_crs(WGS84, CRS.from_epsg(loc.utm_epsg), always_xy=True)
    to_wgs = Transformer.from_crs(CRS.from_epsg(loc.utm_epsg), WGS84, always_xy=True)
    center_utm = Point(*to_utm.transform(loc.center_lon, loc.center_lat))
    center_elev = _sample_dem_lonlat(dem_data, loc.center_lon, loc.center_lat)

    upstream_lines_utm: list[LineString] = []
    downstream_lines_utm: list[LineString] = []
    features: list[dict[str, Any]] = []
    up_elevs: list[float] = []
    down_elevs: list[float] = []

    for line_wgs, tags in waterway_lines[:24]:
        line_utm = shapely_transform(to_utm.transform, line_wgs)
        mid = line_wgs.interpolate(0.5, normalized=True)
        start_pt = line_wgs.coords[0]
        end_pt = line_wgs.coords[-1]
        e_mid = _sample_dem_lonlat(dem_data, mid.x, mid.y)
        e_start = _sample_dem_lonlat(dem_data, start_pt[0], start_pt[1])
        e_end = _sample_dem_lonlat(dem_data, end_pt[0], end_pt[1])

        # 고도 기반 상류/하류 판별 (DEM 우선, 미가용 시 OSM 노드 방향 관례 사용)
        if e_mid is not None and center_elev is not None and abs(e_mid - center_elev) >= 0.5:
            role = "upstream" if e_mid > center_elev else "downstream"
        elif e_start is not None and e_end is not None and abs(e_start - e_end) >= 0.5:
            # 선분의 중심점이 기준점보다 상류 쪽에 있는지 판단
            high_pt = Point(*to_utm.transform(*(start_pt if e_start > e_end else end_pt)))
            low_pt = Point(*to_utm.transform(*(end_pt if e_start > e_end else start_pt)))
            role = "upstream" if center_utm.distance(high_pt) < center_utm.distance(low_pt) else "downstream"
        else:
            # OSM waterway는 상류->하류 방향으로 그려지는 관례 활용
            proj = line_utm.project(center_utm, normalized=True)
            role = "upstream" if proj >= 0.5 else "downstream"

        if role == "upstream":
            upstream_lines_utm.append(line_utm)
            if e_mid is not None:
                up_elevs.append(e_mid)
        else:
            downstream_lines_utm.append(line_utm)
            if e_mid is not None:
                down_elevs.append(e_mid)

        features.append(
            {
                "type": "Feature",
                "properties": {
                    "reach_role": role,
                    "source": "osm_copernicus_dem" if dem_verified else "osm_waterway",
                    "name": tags.get("name"),
                    "waterway": tags.get("waterway"),
                    "length_m": round(float(line_utm.length), 1),
                    "elevation_m": round(e_mid, 2) if e_mid is not None else None,
                },
                "geometry": mapping(line_wgs),
            }
        )

    # 한쪽 방향만 존재하면 DEM 폴백 기하로 보완해 상/하류 비교 구역을 항상 확보
    fb_up_poly, fb_down_poly, fb_fc, fb_up_len, fb_down_len, fb_e_up, fb_e_down = _dem_gradient_reaches(loc, dem_data)
    buf_w = float(min(max(loc.radius_m * 0.2, 60.0), 250.0))

    if upstream_lines_utm:
        up_union = upstream_lines_utm[0].buffer(buf_w)
        for ln in upstream_lines_utm[1:]:
            up_union = up_union.union(ln.buffer(buf_w))
        up_poly_wgs = mapping(shapely_transform(to_wgs.transform, up_union))
        up_len = round(sum(ln.length for ln in upstream_lines_utm), 1)
    else:
        up_poly_wgs, up_len = fb_up_poly, fb_up_len
        features.append(fb_fc["features"][0])

    if downstream_lines_utm:
        down_union = downstream_lines_utm[0].buffer(buf_w)
        for ln in downstream_lines_utm[1:]:
            down_union = down_union.union(ln.buffer(buf_w))
        down_poly_wgs = mapping(shapely_transform(to_wgs.transform, down_union))
        down_len = round(sum(ln.length for ln in downstream_lines_utm), 1)
    else:
        down_poly_wgs, down_len = fb_down_poly, fb_down_len
        features.append(fb_fc["features"][1])

    return HydrographyResult(
        connectivity_source="osm_and_copernicus_dem" if dem_verified else "osm_overpass_only",
        osm_verified=True,
        dem_verified=dem_verified,
        upstream_polygon_wgs84=up_poly_wgs,
        downstream_polygon_wgs84=down_poly_wgs,
        connected_reaches_geojson={"type": "FeatureCollection", "features": features},
        osm_barriers=barriers,
        removed_barrier_tags=removed_tags,
        upstream_length_m=up_len,
        downstream_length_m=down_len,
        elevation_upstream_m=round(float(np.mean(up_elevs)), 2) if up_elevs else fb_e_up,
        elevation_downstream_m=round(float(np.mean(down_elevs)), 2) if down_elevs else fb_e_down,
        dem_scene=dem_scene,
        osm_element_count=len(elements),
    )
