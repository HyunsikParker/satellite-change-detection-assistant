"""API contract and unknown-site flow tests using FastAPI TestClient."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "starter_app"))

from app.pipeline import get_answer_validator  # noqa: E402
from app.server import app  # noqa: E402

client = TestClient(app)


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_health_and_viewer() -> None:
    r = client.get("/health")
    _check(r.status_code == 200 and r.json()["status"] == "ok", f"Bad /health: {r.text}")

    v = client.get("/")
    _check(v.status_code == 200 and "Satellite Change Detection Assistant" in v.text, "Viewer HTML missing")


def test_site_registration_and_strict_ask_validation() -> None:
    # 신규 미등록 사이트 등록 (WKT 입력)
    r = client.post(
        "/sites",
        json={
            "site_id": "unit_test_site_01",
            "location": "POINT (5.01 50.01)",
            "radius_m": 750,
            "site_category": "river_structure_analysis",
        },
    )
    _check(r.status_code == 201, f"Site creation failed: {r.text}")
    body = r.json()
    _check(body["site_id"] == "unit_test_site_01", "site_id mismatch")
    _check(body["geometry"]["type"] == "Polygon", "Expected buffered AOI polygon")

    # location과 site_id 동시 전달 시 422 거부 (question.schema.json oneOf 계약)
    bad = client.post(
        "/ask",
        json={
            "location": "50.01, 5.01",
            "site_id": "unit_test_site_01",
            "question": "Has water extent changed here since 2020?",
        },
    )
    _check(bad.status_code == 422, f"Expected 422 for both location and site_id, got {bad.status_code}")

    # 스키마 외 추가 필드 전달 시 422 거부 (additionalProperties: false 계약)
    extra = client.post(
        "/ask",
        json={
            "location": "50.01, 5.01",
            "question": "Has water extent changed here since 2020?",
            "unexpected_key": True,
        },
    )
    _check(extra.status_code == 422, f"Expected 422 for extra field, got {extra.status_code}")


def test_unreasonable_unknown_site_ask_conforms_to_answer_schema() -> None:
    # 네트워크 호출 없이 즉시 거절되는 1955년 요청으로 스키마 100% 준수 검증
    r = client.post(
        "/ask",
        json={
            "location": "48.5947, -1.2518",
            "question": "Was a river barrier removed here in 1955?",
            "radius_m": 1000,
        },
    )
    _check(r.status_code == 200, f"Expected 200 schema-valid refusal, got {r.status_code}: {r.text}")
    ans = r.json()
    get_answer_validator().validate(ans)
    _check(ans["needs_review"] is True, "Unreasonable 1955 query must set needs_review=True")
    _check(ans["confidence"] == "low", "Unreasonable 1955 query must set confidence=low")
    _check(ans["barrier_status"] == "Uncertain", "Unreasonable 1955 river barrier query must be Uncertain")


def test_artifact_path_traversal_blocked() -> None:
    r = client.get("/artifacts/..%2F..%2Fetc/passwd")
    _check(r.status_code in (400, 404), f"Expected 400/404 for traversal, got {r.status_code}")


def test_generated_development_answers_if_present() -> None:
    dev_out = ROOT / "outputs" / "development_answers.jsonl"
    if not dev_out.is_file():
        return
    validator = get_answer_validator()
    lines = [ln for ln in dev_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    _check(len(lines) == 3, f"Expected 3 development answers, got {len(lines)}")
    for ln in lines:
        validator.validate(json.loads(ln))
