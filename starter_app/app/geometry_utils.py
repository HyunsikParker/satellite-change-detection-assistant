"""Location resolution, UTM metric buffering, comparison rings, and named zones."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from pyproj import CRS, Transformer
from shapely import wkt as shapely_wkt
from shapely.geometry import Point, mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shapely_transform

WGS84 = CRS.from_epsg(4326)

# "45.01, 10.01", "45.01N, 10.01E", "lat=45.01 lon=10.01" 등 좌표 문자열 패턴
_COORD_PAIR_RE = re.compile(
    r"^\s*(?:lat\s*[:=]\s*)?(?P<a_val>[+-]?\d+(?:\.\d+)?)\s*(?P<a_hem>[NSEWnsew])?"
    r"\s*[,;\s]\s*(?:lon(?:g)?\s*[:=]\s*)?(?P<b_val>[+-]?\d+(?:\.\d+)?)\s*(?P<b_hem>[NSEWnsew])?\s*$"
)


@dataclass(frozen=True)
class ResolvedLocation:
    """분석에 사용할 정규화 지오메트리 및 구역 집합."""

    center_lon: float
    center_lat: float
    radius_m: int
    utm_epsg: int
    input_geometry: dict[str, Any]
    aoi_geometry: dict[str, Any]
    comparison_ring: dict[str, Any]
    barrier_core: dict[str, Any]
    bbox_wgs84: tuple[float, float, float, float]
    named_zones: list[dict[str, Any]]


def utm_epsg_for_lonlat(lon: float, lat: float) -> int:
    """경위도 좌표에 대응하는 현지 UTM EPSG 코드를 계산한다."""
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    zone = max(1, min(60, zone))
    return (32600 if lat >= 0.0 else 32700) + zone


def _validate_lonlat(lon: float, lat: float) -> tuple[float, float]:
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        raise ValueError(f"Coordinates out of WGS84 bounds: lon={lon}, lat={lat}")
    return float(lon), float(lat)


def parse_location_geometry(location: str | dict[str, Any] | list[Any]) -> BaseGeometry:
    """좌표 문자열, [lon, lat] 배열, GeoJSON, WKT를 Shapely 지오메트리로 변환한다."""
    if isinstance(location, dict):
        gtype = location.get("type")
        if gtype == "Feature" and isinstance(location.get("geometry"), dict):
            geom = shape(location["geometry"])
        elif gtype == "FeatureCollection" and isinstance(location.get("features"), list):
            if not location["features"]:
                raise ValueError("Empty GeoJSON FeatureCollection")
            geom = shape(location["features"][0]["geometry"])
        else:
            geom = shape(location)
        if geom.is_empty or not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            raise ValueError("Invalid or empty GeoJSON geometry")
        centroid = geom.centroid
        _validate_lonlat(centroid.x, centroid.y)
        return geom

    if isinstance(location, list):
        if len(location) != 2 or not all(isinstance(v, (int, float)) for v in location):
            raise ValueError("Coordinate array must be [lon, lat] with two numbers")
        lon, lat = _validate_lonlat(float(location[0]), float(location[1]))
        return Point(lon, lat)

    if isinstance(location, str):
        raw = location.strip()
        if not raw:
            raise ValueError("Location string cannot be empty")
        # 1) WKT 우선 확인 (POINT, POLYGON, MULTIPOLYGON 등)
        upper = raw.upper()
        if upper.startswith(("POINT", "POLYGON", "MULTIPOLYGON", "LINESTRING", "GEOMETRYCOLLECTION")):
            geom = shapely_wkt.loads(raw)
            if geom.is_empty:
                raise ValueError("Empty WKT geometry")
            centroid = geom.centroid
            _validate_lonlat(centroid.x, centroid.y)
            return geom
        # 2) 좌표 문자열 ("lat, lon" 관례 준수 — Starter Pack q_dev_003: "45.01, 10.01")
        match = _COORD_PAIR_RE.match(raw)
        if match:
            a_val = float(match.group("a_val"))
            b_val = float(match.group("b_val"))
            a_hem = (match.group("a_hem") or "").upper()
            b_hem = (match.group("b_hem") or "").upper()
            if a_hem in ("S", "W"):
                a_val = -abs(a_val)
            if b_hem in ("S", "W"):
                b_val = -abs(b_val)
            if a_hem in ("E", "W") and b_hem in ("N", "S"):
                lon, lat = a_val, b_val
            else:
                # 일반 좌표 문자열은 lat, lon 순서 (단, 첫 값이 90 초과이면 lon, lat로 해석)
                if abs(a_val) > 90.0 and abs(b_val) <= 90.0:
                    lon, lat = a_val, b_val
                else:
                    lat, lon = a_val, b_val
            lon, lat = _validate_lonlat(lon, lat)
            return Point(lon, lat)
        raise ValueError(f"Unrecognized location string format: {raw}")

    raise ValueError(f"Unsupported location type: {type(location).__name__}")


def _to_utm(geom: BaseGeometry, utm_epsg: int) -> BaseGeometry:
    transformer = Transformer.from_crs(WGS84, CRS.from_epsg(utm_epsg), always_xy=True)
    return shapely_transform(transformer.transform, geom)


def _to_wgs84(geom: BaseGeometry, utm_epsg: int) -> BaseGeometry:
    transformer = Transformer.from_crs(CRS.from_epsg(utm_epsg), WGS84, always_xy=True)
    return shapely_transform(transformer.transform, geom)


def resolve_location(
    location: str | dict[str, Any] | list[Any],
    radius_m: int = 500,
    extra_zones: list[dict[str, Any]] | None = None,
) -> ResolvedLocation:
    """입력 위치로부터 AOI 버퍼, 비교 링, 배리어 코어 및 명명 구역을 생성한다."""
    clamped_radius = max(50, min(5000, int(radius_m)))
    geom_wgs84 = parse_location_geometry(location)
    centroid = geom_wgs84.centroid
    lon, lat = _validate_lonlat(centroid.x, centroid.y)
    utm_epsg = utm_epsg_for_lonlat(lon, lat)

    geom_utm = _to_utm(geom_wgs84, utm_epsg)
    if geom_utm.geom_type == "Point":
        aoi_utm = geom_utm.buffer(clamped_radius, resolution=32)
        ring_outer = geom_utm.buffer(min(clamped_radius * 2, 8000), resolution=32)
        core_utm = geom_utm.buffer(min(max(clamped_radius * 0.25, 60.0), 300.0), resolution=24)
    else:
        aoi_utm = geom_utm
        ring_outer = geom_utm.buffer(min(max(clamped_radius * 0.5, 200.0), 2000.0), resolution=24)
        core_utm = geom_utm.centroid.buffer(min(max(clamped_radius * 0.25, 60.0), 300.0), resolution=24)

    ring_utm = ring_outer.difference(aoi_utm)
    aoi_wgs84 = _to_wgs84(aoi_utm, utm_epsg)
    ring_wgs84 = _to_wgs84(ring_utm, utm_epsg)
    core_wgs84 = _to_wgs84(core_utm, utm_epsg)

    minx, miny, maxx, maxy = aoi_wgs84.bounds
    named_zones: list[dict[str, Any]] = [
        {
            "name": "area_of_interest",
            "role": "primary_aoi",
            "area_m2": round(float(aoi_utm.area), 1),
            "geometry": mapping(aoi_wgs84),
        },
        {
            "name": "barrier_core",
            "role": "structure_core",
            "area_m2": round(float(core_utm.area), 1),
            "geometry": mapping(core_wgs84),
        },
        {
            "name": "comparison_ring",
            "role": "control_ring",
            "area_m2": round(float(ring_utm.area), 1),
            "geometry": mapping(ring_wgs84),
        },
    ]

    if extra_zones:
        for idx, zone in enumerate(extra_zones):
            if isinstance(zone, dict) and isinstance(zone.get("geometry"), dict):
                named_zones.append(
                    {
                        "name": str(zone.get("name") or f"custom_zone_{idx + 1}"),
                        "role": str(zone.get("role") or "user_supplied"),
                        "geometry": zone["geometry"],
                    }
                )

    return ResolvedLocation(
        center_lon=round(lon, 6),
        center_lat=round(lat, 6),
        radius_m=clamped_radius,
        utm_epsg=utm_epsg,
        input_geometry=mapping(geom_wgs84),
        aoi_geometry=mapping(aoi_wgs84),
        comparison_ring=mapping(ring_wgs84),
        barrier_core=mapping(core_wgs84),
        bbox_wgs84=(round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)),
        named_zones=named_zones,
    )
