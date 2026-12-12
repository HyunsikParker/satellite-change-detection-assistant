"""FastAPI REST API and web viewer server for the Satellite Change Detection Assistant."""

from __future__ import annotations

import re
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import APP_DIR, CACHE_DIR
from .geometry_utils import resolve_location
from .pipeline import load_manifest_sites, run_analysis

app = FastAPI(
    title="Satellite Change Detection Assistant",
    version="1.0.0",
    description="Evidence-first geospatial change and river-barrier removal assistant.",
)

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_STORE_LOCK = threading.Lock()
_SITES: dict[str, dict[str, Any]] = load_manifest_sites()
_SITE_LAST_RUN: dict[str, dict[str, Any]] = {}


class SiteCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site_id: str | None = Field(default=None, min_length=1, max_length=128)
    location: str | dict[str, Any] | list[Any]
    radius_m: int = Field(default=500, ge=50, le=5000)
    country_code: str = Field(default="ZZ", min_length=2, max_length=8)
    site_category: str = Field(default="general_change", min_length=1, max_length=128)
    available_period: dict[str, str] | None = None
    zones: list[dict[str, Any]] | None = None


class AskRequest(BaseModel):
    """schemas/question.schema.json과 정확히 일치하는 요청 계약."""

    model_config = ConfigDict(extra="forbid")

    question_id: str | None = Field(default=None, min_length=1)
    location: str | dict[str, Any] | list[Any] | None = None
    site_id: str | None = Field(default=None, min_length=1)
    question: str = Field(min_length=5, max_length=2000)
    radius_m: int = Field(default=500, ge=50, le=5000)
    period_before: str | dict[str, Any] | None = None
    period_after: str | dict[str, Any] | None = None
    event_date: str | None = None
    zones: list[dict[str, Any]] | None = None
    indicators: list[str] | None = None
    language: str = Field(default="en", min_length=2)

    @model_validator(mode="after")
    def require_one_location(self) -> "AskRequest":
        if (self.location is None) == (self.site_id is None):
            raise ValueError("Exactly one of location or site_id is required")
        return self


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "sites_loaded": len(_SITES)}


@app.get("/", response_class=HTMLResponse)
def web_viewer() -> HTMLResponse:
    index_path = APP_DIR / "static" / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="Web viewer asset missing")
    return HTMLResponse(content=index_path.read_text(encoding="utf-8"))


@app.get("/sites")
def list_sites() -> dict[str, Any]:
    with _STORE_LOCK:
        items = list(_SITES.values())
    return {"sites": items, "count": len(items)}


@app.post("/sites", status_code=201)
def create_site(req: SiteCreateRequest) -> dict[str, Any]:
    try:
        loc = resolve_location(req.location, radius_m=req.radius_m, extra_zones=req.zones)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sid = req.site_id or f"site_{uuid.uuid4().hex[:10]}"
    if not _SAFE_TOKEN_RE.fullmatch(sid):
        raise HTTPException(status_code=400, detail="site_id contains invalid characters")

    record = {
        "site_id": sid,
        "location": loc.input_geometry,
        "geometry": loc.aoi_geometry,
        "comparison_ring": loc.comparison_ring,
        "default_radius_m": loc.radius_m,
        "country_code": req.country_code,
        "site_category": req.site_category,
        "available_period": req.available_period or {"start": "2018-01-01", "end": "2026-12-31"},
        "named_zones": loc.named_zones,
        "question_ids": [],
    }
    with _STORE_LOCK:
        _SITES[sid] = record
    return record


def _ensure_site_run(site_id: str) -> dict[str, Any]:
    with _STORE_LOCK:
        site = _SITES.get(site_id)
        last_run = _SITE_LAST_RUN.get(site_id)
    if site is None:
        raise HTTPException(status_code=404, detail=f"Unknown site_id: {site_id}")
    if last_run is not None:
        return last_run

    default_q = (
        "Was a river barrier removed near this location after 2019, and how did upstream and downstream water extent change?"
        if "river" in str(site.get("site_category", "")).lower()
        else "Has water extent changed here since 2020?"
    )
    bundle = run_analysis(
        question=default_q,
        question_id=f"q_{site_id}_default",
        site_record=site,
        radius_m=int(site.get("default_radius_m", 500)),
    )
    with _STORE_LOCK:
        _SITE_LAST_RUN[site_id] = bundle
    return bundle


@app.post("/ask")
def ask(req: AskRequest) -> dict[str, Any]:
    site_record: dict[str, Any] | None = None
    if req.site_id is not None:
        with _STORE_LOCK:
            site_record = _SITES.get(req.site_id)
        if site_record is None:
            raise HTTPException(status_code=404, detail=f"Unknown site_id: {req.site_id}")

    try:
        bundle = run_analysis(
            question=req.question,
            question_id=req.question_id,
            location=req.location,
            site_record=site_record,
            radius_m=req.radius_m,
            period_before=req.period_before,
            period_after=req.period_after,
            event_date=req.event_date,
            zones=req.zones,
            indicators=req.indicators,
            language=req.language,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if req.site_id is not None:
        with _STORE_LOCK:
            _SITE_LAST_RUN[req.site_id] = bundle
    return bundle["answer"]


@app.get("/sites/{site_id}/indicators")
def get_site_indicators(site_id: str) -> dict[str, Any]:
    bundle = _ensure_site_run(site_id)
    ans = bundle["answer"]
    return {
        "site_id": site_id,
        "run_id": bundle["run_id"],
        "analysis_type": ans["analysis_type"],
        "periods": ans["periods"],
        "values": ans["values"],
        "units": ans["units"],
        "uncertainty": ans["uncertainty"],
        "confidence": ans["confidence"],
        "needs_review": ans["needs_review"],
        "barrier_status": ans.get("barrier_status"),
        "removal_window": ans.get("removal_window"),
        "upstream_downstream_measurements": ans.get("upstream_downstream_measurements"),
        "flood_comparison": ans.get("flood_comparison"),
        "artifacts": bundle["artifacts"],
    }


@app.get("/sites/{site_id}/evidence")
def get_site_evidence(site_id: str) -> dict[str, Any]:
    bundle = _ensure_site_run(site_id)
    ans = bundle["answer"]
    return {
        "site_id": site_id,
        "run_id": bundle["run_id"],
        "evidence": ans["evidence"],
        "artifacts": bundle["artifacts"],
        "caveats": ans["caveats"],
    }


@app.get("/artifacts/{run_id}/{filename}")
def get_artifact(run_id: str, filename: str) -> FileResponse:
    if not _SAFE_TOKEN_RE.fullmatch(run_id) or not _SAFE_TOKEN_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid artifact identifier")
    if ".." in run_id or ".." in filename:
        raise HTTPException(status_code=400, detail="Path traversal rejected")

    base_dir = (CACHE_DIR / "artifacts").resolve()
    target = (base_dir / run_id / filename).resolve()
    if not str(target).startswith(str(base_dir)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")

    media_type = "application/octet-stream"
    if filename.endswith(".png"):
        media_type = "image/png"
    elif filename.endswith(".geojson"):
        media_type = "application/geo+json"
    elif filename.endswith(".tif"):
        media_type = "image/tiff"
    return FileResponse(path=target, media_type=media_type, filename=filename)
