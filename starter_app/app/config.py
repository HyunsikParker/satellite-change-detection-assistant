"""Configuration, host allowlists, and runtime paths for the assistant."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parents[1]

# 컨테이너 read_only: true 환경에서도 안전하게 동작하도록 /tmp 하위를 기본 캐시 경로로 사용
CACHE_DIR = Path(os.environ.get("SAT_CACHE_DIR", "/tmp/sat_cache"))
DATA_DIR = Path(os.environ.get("SAT_DATA_DIR", str(REPO_ROOT / "data")))
SCHEMAS_DIR = Path(os.environ.get("SAT_SCHEMAS_DIR", str(REPO_ROOT / "schemas")))
SITES_DIR = Path(os.environ.get("SAT_SITES_DIR", str(REPO_ROOT / "sites")))
REF_GEOM_DIR = Path(os.environ.get("SAT_REF_GEOM_DIR", str(REPO_ROOT / "reference_geometry")))

# 선택적 환경변수 (미설정 시 익명 무료 Planetary Computer SAS 토큰으로 동작)
PC_SUBSCRIPTION_KEY = os.environ.get("PC_SDK_SUBSCRIPTION_KEY") or os.environ.get(
    "PLANETARY_COMPUTER_API_KEY"
)

# 외부 네트워크 요청 허용 호스트 (SSRF 방지)
ALLOWED_EXACT_HOSTS = frozenset(
    {
        "planetarycomputer.microsoft.com",
        "earth-search.aws.element84.com",
        "sentinel-cogs.s3.us-west-2.amazonaws.com",
        "overpass-api.de",
        "lz4.overpass-api.de",
        "overpass.kumi.systems",
        "overpass.private.coffee",
    }
)
ALLOWED_HOST_SUFFIXES = (".blob.core.windows.net", ".s3.us-west-2.amazonaws.com")

MAX_JSON_RESPONSE_BYTES = 10 * 1024 * 1024
HTTP_CONNECT_TIMEOUT_S = 8.0
HTTP_READ_TIMEOUT_S = 35.0
OVERPASS_READ_TIMEOUT_S = 10.0

PC_STAC_SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
PC_SAS_TOKEN_BASE = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
EARTH_SEARCH_STAC_URL = "https://earth-search.aws.element84.com/v1/search"

OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)

# 공개 데이터셋 라이선스 및 출처 메타데이터 (evidence.schema.json 필수 항목)
COLLECTION_METADATA: dict[str, dict[str, str]] = {
    "sentinel-2-l2a": {
        "provider": "Microsoft Planetary Computer / Copernicus",
        "licence": "CC-BY-4.0 / Copernicus Sentinel Data Terms",
        "attribution": "Contains modified Copernicus Sentinel data processed by ESA",
    },
    "sentinel-1-rtc": {
        "provider": "Microsoft Planetary Computer / Copernicus",
        "licence": "CC-BY-4.0 / Copernicus Sentinel Data Terms",
        "attribution": "Contains modified Copernicus Sentinel-1 RTC data",
    },
    "sentinel-1-grd": {
        "provider": "Element84 Earth Search / Copernicus",
        "licence": "CC-BY-4.0 / Copernicus Sentinel Data Terms",
        "attribution": "Contains modified Copernicus Sentinel-1 GRD data",
    },
    "landsat-c2-l2": {
        "provider": "Microsoft Planetary Computer / USGS",
        "licence": "Public Domain (USGS Landsat Collection 2)",
        "attribution": "Landsat Collection 2 Level-2 courtesy of the U.S. Geological Survey",
    },
    "cop-dem-glo-30": {
        "provider": "Microsoft Planetary Computer / Copernicus",
        "licence": "Copernicus DEM Licence (Free and Open)",
        "attribution": "Copernicus DEM GLO-30 (ESA / Airbus)",
    },
    "openstreetmap-overpass": {
        "provider": "OpenStreetMap",
        "licence": "ODbL-1.0",
        "attribution": "Map data (c) OpenStreetMap contributors",
    },
}


def validate_external_url(url: str) -> str:
    """외부 요청 URL이 HTTPS이며 허용 호스트 목록에 속하는지 검증한다."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
    host = (parsed.hostname or "").lower()
    if host in ALLOWED_EXACT_HOSTS:
        return url
    if any(host.endswith(suffix) for suffix in ALLOWED_HOST_SUFFIXES):
        return url
    raise ValueError(f"External host not in allowlist: {host}")
