"""Public STAC search client with Planetary Computer SAS signing and Earth Search fallback."""

from __future__ import annotations

import datetime as dt
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

import httpx

from .config import (
    COLLECTION_METADATA,
    EARTH_SEARCH_STAC_URL,
    HTTP_CONNECT_TIMEOUT_S,
    HTTP_READ_TIMEOUT_S,
    MAX_JSON_RESPONSE_BYTES,
    PC_SAS_TOKEN_BASE,
    PC_STAC_SEARCH_URL,
    PC_SUBSCRIPTION_KEY,
    validate_external_url,
)

_SAS_LOCK = threading.Lock()
_SAS_CACHE: dict[str, tuple[str, float]] = {}


@dataclass(frozen=True)
class StacScene:
    """표준화된 STAC 장면 메타데이터 및 서명 가능한 자산 URL."""

    item_id: str
    collection: str
    provider: str
    capture_date: str
    cloud_cover: float | None
    assets: dict[str, str]
    bbox: list[float] | None
    source_catalog: str


def _http_client(timeout_read: float = HTTP_READ_TIMEOUT_S) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(timeout_read, connect=HTTP_CONNECT_TIMEOUT_S),
        follow_redirects=False,
        headers={"User-Agent": "SatelliteChangeDetectionAssistant/1.0"},
    )


def _get_pc_sas_token(collection: str) -> str | None:
    """Microsoft Planetary Computer 익명(또는 키 기반) SAS 토큰을 10분간 캐싱해 반환한다."""
    now = time.monotonic()
    with _SAS_LOCK:
        cached = _SAS_CACHE.get(collection)
        if cached and cached[1] > now:
            return cached[0]

    url = validate_external_url(f"{PC_SAS_TOKEN_BASE}/{collection}")
    headers: dict[str, str] = {}
    if PC_SUBSCRIPTION_KEY:
        headers["Ocp-Apim-Subscription-Key"] = PC_SUBSCRIPTION_KEY

    try:
        with _http_client(15.0) as client:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            if len(resp.content) > MAX_JSON_RESPONSE_BYTES:
                raise ValueError("SAS token response exceeded byte limit")
            token = resp.json().get("token")
            if isinstance(token, str) and token:
                with _SAS_LOCK:
                    _SAS_CACHE[collection] = (token, now + 600.0)
                return token
    except Exception:
        return None
    return None


def sign_asset_href(href: str, collection: str, source_catalog: str) -> str:
    """Planetary Computer Azure Blob 자산 URL에 SAS 토큰을 부착한다."""
    validate_external_url(href)
    if source_catalog != "planetary-computer":
        return href
    parsed = urlparse(href)
    if not (parsed.hostname or "").lower().endswith(".blob.core.windows.net"):
        return href
    token = _get_pc_sas_token(collection)
    if not token:
        return href
    query = f"{parsed.query}&{token}" if parsed.query else token
    return urlunparse(parsed._replace(query=query))


def _post_stac_search(url: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    validate_external_url(url)
    with _http_client() as client:
        resp = client.post(url, json=payload)
        resp.raise_for_status()
        if len(resp.content) > MAX_JSON_RESPONSE_BYTES:
            raise ValueError("STAC search response exceeded 10 MB limit")
        data = resp.json()
        features = data.get("features")
        return features if isinstance(features, list) else []


def _extract_assets(item: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, asset in (item.get("assets") or {}).items():
        if isinstance(asset, dict) and isinstance(asset.get("href"), str):
            href = asset["href"]
            if href.startswith("https://"):
                out[key] = href
    return out


def _feature_to_scene(item: dict[str, Any], collection: str, source_catalog: str) -> StacScene | None:
    props = item.get("properties") or {}
    dt_raw = props.get("datetime") or props.get("start_datetime") or ""
    if not dt_raw:
        return None
    capture_date = str(dt_raw)[:10]
    cloud = props.get("eo:cloud_cover")
    cloud_f = float(cloud) if isinstance(cloud, (int, float)) else None
    meta = COLLECTION_METADATA.get(collection, {})
    provider = meta.get("provider", source_catalog)
    return StacScene(
        item_id=str(item.get("id") or ""),
        collection=collection,
        provider=provider,
        capture_date=capture_date,
        cloud_cover=cloud_f,
        assets=_extract_assets(item),
        bbox=item.get("bbox"),
        source_catalog=source_catalog,
    )


def search_stac_scenes(
    bbox_wgs84: tuple[float, float, float, float],
    collection: str,
    start_date: str,
    end_date: str,
    max_cloud: float | None = 40.0,
    limit: int = 36,
) -> list[StacScene]:
    """지정 기간·영역에 대해 Planetary Computer(실패 시 Earth Search) STAC 장면을 조회한다."""
    dt_range = f"{start_date[:10]}T00:00:00Z/{end_date[:10]}T23:59:59Z"
    payload: dict[str, Any] = {
        "bbox": list(bbox_wgs84),
        "collections": [collection],
        "datetime": dt_range,
        "limit": limit,
    }
    if max_cloud is not None and collection in ("sentinel-2-l2a", "landsat-c2-l2"):
        payload["query"] = {"eo:cloud_cover": {"lte": max_cloud}}

    scenes: list[StacScene] = []
    try:
        features = _post_stac_search(PC_STAC_SEARCH_URL, payload)
        for feat in features:
            sc = _feature_to_scene(feat, collection, "planetary-computer")
            if sc and sc.item_id:
                scenes.append(sc)
    except Exception:
        scenes = []

    # Planetary Computer 결과가 없으면 Element84 Earth Search로 폴백 (Sentinel-2/Sentinel-1)
    if not scenes and collection in ("sentinel-2-l2a", "sentinel-1-rtc"):
        es_collection = "sentinel-1-grd" if collection == "sentinel-1-rtc" else collection
        es_payload = dict(payload)
        es_payload["collections"] = [es_collection]
        try:
            features = _post_stac_search(EARTH_SEARCH_STAC_URL, es_payload)
            for feat in features:
                sc = _feature_to_scene(feat, es_collection, "earth-search")
                if sc and sc.item_id:
                    scenes.append(sc)
        except Exception:
            pass

    return scenes


def search_copernicus_dem(bbox_wgs84: tuple[float, float, float, float]) -> StacScene | None:
    """AOI를 포함하는 Copernicus DEM GLO-30 STAC 타일을 조회한다."""
    payload = {
        "bbox": list(bbox_wgs84),
        "collections": ["cop-dem-glo-30"],
        "limit": 4,
    }
    try:
        features = _post_stac_search(PC_STAC_SEARCH_URL, payload)
        for feat in features:
            sc = _feature_to_scene(feat, "cop-dem-glo-30", "planetary-computer")
            if sc and "data" in sc.assets:
                return sc
    except Exception:
        return None
    return None


def _scene_doy(scene: StacScene) -> int:
    try:
        return dt.date.fromisoformat(scene.capture_date[:10]).timetuple().tm_yday
    except ValueError:
        return 180


def select_seasonally_matched_scenes(
    before_candidates: list[StacScene],
    after_candidates: list[StacScene],
    max_per_period: int = 4,
    preferred_months: tuple[int, ...] = (5, 6, 7, 8, 9, 10),
) -> tuple[list[StacScene], list[StacScene], float]:
    """전/후 기간 간 계절(월/DOY)과 구름량을 맞춘 대표 장면 집합을 선정한다."""
    def _dedupe_by_date(items: list[StacScene]) -> list[StacScene]:
        best_by_date: dict[str, StacScene] = {}
        for sc in items:
            prev = best_by_date.get(sc.capture_date)
            if prev is None or (sc.cloud_cover or 0.0) < (prev.cloud_cover or 0.0):
                best_by_date[sc.capture_date] = sc
        return list(best_by_date.values())

    b_uniq = _dedupe_by_date(before_candidates)
    a_uniq = _dedupe_by_date(after_candidates)

    b_months = {int(s.capture_date[5:7]) for s in b_uniq if len(s.capture_date) >= 7}
    a_months = {int(s.capture_date[5:7]) for s in a_uniq if len(s.capture_date) >= 7}
    shared_months = b_months & a_months
    warm_shared = shared_months & set(preferred_months)
    target_months = warm_shared or shared_months or set(preferred_months)

    def _pick(items: list[StacScene]) -> list[StacScene]:
        if not items:
            return []
        in_season = [s for s in items if len(s.capture_date) >= 7 and int(s.capture_date[5:7]) in target_months]
        pool = in_season if len(in_season) >= 3 else items
        # 구름량 낮고 시간적으로 분산된 장면 선택
        pool_sorted = sorted(pool, key=lambda s: (s.cloud_cover if s.cloud_cover is not None else 25.0, s.capture_date))
        top_pool = sorted(pool_sorted[: max(max_per_period * 3, 12)], key=lambda s: s.capture_date)
        if len(top_pool) <= max_per_period:
            return top_pool
        step = (len(top_pool) - 1) / float(max_per_period - 1)
        chosen: list[StacScene] = []
        used_ids: set[str] = set()
        for idx in range(max_per_period):
            cand = top_pool[int(round(idx * step))]
            if cand.item_id not in used_ids:
                chosen.append(cand)
                used_ids.add(cand.item_id)
        return chosen

    b_sel = _pick(b_uniq)
    a_sel = _pick(a_uniq)

    if b_sel and a_sel:
        b_med_doy = sorted(_scene_doy(s) for s in b_sel)[len(b_sel) // 2]
        a_med_doy = sorted(_scene_doy(s) for s in a_sel)[len(a_sel) // 2]
        diff = abs(b_med_doy - a_med_doy)
        seasonal_gap_days = float(min(diff, 365 - diff))
    else:
        seasonal_gap_days = 180.0

    return b_sel, a_sel, seasonal_gap_days


def build_evidence_record(
    evidence_id: str,
    scene: StacScene,
    bands: list[str],
    role: str,
) -> dict[str, Any]:
    """evidence.schema.json(additionalProperties: false)에 100% 부합하는 근거 레코드를 생성한다."""
    meta = COLLECTION_METADATA.get(
        scene.collection,
        {
            "provider": scene.provider,
            "licence": "Open Public Archive",
            "attribution": scene.provider,
        },
    )
    return {
        "evidence_id": evidence_id,
        "provider": meta["provider"],
        "collection": scene.collection,
        "scene_or_item_id": scene.item_id,
        "capture_date": scene.capture_date[:10],
        "bands": bands if bands else ["metadata"],
        "role": role,
        "licence": meta["licence"],
        "attribution": meta["attribution"],
    }


def build_osm_evidence_record(evidence_id: str, query_date: str, element_count: int) -> dict[str, Any]:
    """OpenStreetMap Overpass 조회 결과에 대한 evidence.schema.json 레코드를 생성한다."""
    meta = COLLECTION_METADATA["openstreetmap-overpass"]
    return {
        "evidence_id": evidence_id,
        "provider": meta["provider"],
        "collection": "osm-hydrography-overpass",
        "scene_or_item_id": f"osm-overpass-hydro-{query_date}-n{element_count}",
        "capture_date": query_date[:10],
        "bands": ["waterway", "barrier_tags"],
        "role": "hydrography_and_barrier_context",
        "licence": meta["licence"],
        "attribution": meta["attribution"],
    }
