"""Deterministic natural-language intent, period, radius, and validity parser."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(19\d{2}|20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_RADIUS_KM_RE = re.compile(r"\bwithin\s+(\d+(?:\.\d+)?)\s*(?:km|kilomet(?:er|re)s?)\b", re.IGNORECASE)
_RADIUS_M_RE = re.compile(r"\bwithin\s+(\d+)\s*(?:m|met(?:er|re)s?)\b", re.IGNORECASE)
_SUBRES_RE = re.compile(
    r"\b(?:1\s*m|2\s*m|3\s*m|5\s*m|centimet(?:er|re)|fence|bench|mailbox|single\s+tree|culvert|pipe)\b",
    re.IGNORECASE,
)


@dataclass
class ParsedIntent:
    """질문 문장과 선택 파라미터로부터 추출한 분석 의도 및 기간."""

    analysis_type: str
    period_before: dict[str, str]
    period_after: dict[str, str]
    event_date: str | None
    indicators: list[str]
    radius_override_m: int | None
    language: str
    unreasonable_reasons: list[str] = field(default_factory=list)
    sub_resolution_warning: bool = False


def _normalize_period_input(
    value: str | dict[str, Any] | None,
    default_start: str,
    default_end: str,
) -> dict[str, str]:
    if isinstance(value, dict) and value.get("start") and value.get("end"):
        return {"start": str(value["start"]), "end": str(value["end"])}
    if isinstance(value, str):
        text = value.strip()
        if "/" in text:
            parts = text.split("/", 1)
            return {"start": parts[0].strip(), "end": parts[1].strip()}
        if ".." in text:
            parts = text.split("..", 1)
            return {"start": parts[0].strip(), "end": parts[1].strip()}
        if re.fullmatch(r"\d{4}", text):
            return {"start": f"{text}-01-01", "end": f"{text}-12-31"}
    return {"start": default_start, "end": default_end}


def _classify_analysis_type(question: str) -> tuple[str, list[str]]:
    q = question.lower()
    if any(k in q for k in ("barrier", "dam", "weir", "sluice", "lock gate", "lock_gate", "removal", "removed")):
        return "river_barrier_removal", ["MNDWI", "NDWI", "SAR_VV_WATER", "FLOOD_EXTENT", "NDVI"]
    if any(k in q for k in ("upstream", "downstream", "connected river", "river reach")):
        return "river_barrier_removal", ["MNDWI", "NDWI", "SAR_VV_WATER", "FLOOD_EXTENT"]
    if any(k in q for k in ("flood", "inundat", "overflow")):
        return "flood_extent_analysis", ["SAR_VV_WATER", "FLOOD_EXTENT", "MNDWI"]
    if any(k in q for k in ("burn", "fire", "wildfire", "scar")):
        return "burn_severity", ["NBR", "NDVI"]
    if any(k in q for k in ("vegetation", "forest", "deforest", "greenness", "ndvi", "canopy")):
        return "vegetation_change", ["NDVI", "NDWI"]
    if any(k in q for k in ("built-up", "built up", "urban", "building", "construction", "ndbi")):
        return "built_up_change", ["NDBI", "NDVI"]
    if any(k in q for k in ("water", "river", "lake", "reservoir", "pond", "mndwi", "ndwi")):
        return "water_extent_change", ["MNDWI", "NDWI", "SAR_VV_WATER"]
    if any(k in q for k in ("structure", "bridge", "pier", "embankment")):
        return "structure_change", ["NDBI", "MNDWI", "NDVI"]
    return "landscape_change", ["MNDWI", "NDVI", "NDBI"]


def parse_question(
    question: str,
    period_before: str | dict[str, Any] | None = None,
    period_after: str | dict[str, Any] | None = None,
    event_date: str | None = None,
    indicators: list[str] | None = None,
    available_period: dict[str, str] | None = None,
    language: str = "en",
) -> ParsedIntent:
    """자연어 질문과 요청 필드를 통합해 분석 유형, 비교 기간, 타당성 제약을 추출한다."""
    analysis_type, default_indicators = _classify_analysis_type(question)
    today = dt.date.today()
    avail_start = (available_period or {}).get("start", "2018-01-01")
    avail_end = (available_period or {}).get("end", today.isoformat())
    # 미래 날짜 상한 보정
    try:
        if dt.date.fromisoformat(avail_end[:10]) > today:
            avail_end = today.isoformat()
    except ValueError:
        avail_end = today.isoformat()

    # 질문에서 명시적 ISO 날짜 또는 연도 추출
    iso_dates = _ISO_DATE_RE.findall(question)
    years = [int(y) for y in _YEAR_RE.findall(question)]

    inferred_event: str | None = event_date
    if inferred_event is None and iso_dates:
        inferred_event = "-".join(iso_dates[0])

    default_before_start = avail_start
    default_before_end = "2019-12-31"
    default_after_start = "2020-01-01"
    default_after_end = avail_end

    if inferred_event:
        try:
            ev_dt = dt.date.fromisoformat(inferred_event[:10])
            b_start = dt.date(max(1984, ev_dt.year - 2), ev_dt.month, min(ev_dt.day, 28))
            b_end = ev_dt - dt.timedelta(days=1)
            a_start = ev_dt + dt.timedelta(days=1)
            a_end = min(today, dt.date(ev_dt.year + 2, ev_dt.month, min(ev_dt.day, 28)))
            default_before_start, default_before_end = b_start.isoformat(), b_end.isoformat()
            default_after_start, default_after_end = a_start.isoformat(), a_end.isoformat()
        except ValueError:
            pass
    elif len(years) >= 2:
        y1, y2 = min(years[0], years[1]), max(years[0], years[1])
        if y1 == y2:
            default_before_start, default_before_end = f"{y1 - 1}-01-01", f"{y1 - 1}-12-31"
            default_after_start, default_after_end = f"{y1}-01-01", min(avail_end, f"{y1 + 1}-12-31")
        else:
            default_before_start, default_before_end = f"{y1}-01-01", f"{y1}-12-31"
            default_after_start, default_after_end = f"{y2}-01-01", min(avail_end, f"{y2}-12-31")
    elif len(years) == 1:
        y = years[0]
        inferred_event = f"{y}-01-01"
        q_low = question.lower()
        if any(tok in q_low for tok in ("after ", "since ")):
            # "after 2019" / "since 2020": 기준 연도 이전(2년) vs 이후(최대 현재/가용종료)
            if "after " in q_low:
                default_before_start = f"{max(1984, y - 1)}-01-01"
                default_before_end = f"{y}-12-31"
                default_after_start = f"{y + 1}-01-01"
                default_after_end = avail_end
            else:
                default_before_start = f"{max(1984, y - 2)}-01-01"
                default_before_end = f"{y - 1}-12-31"
                default_after_start = f"{y}-01-01"
                default_after_end = avail_end
        else:
            default_before_start = f"{y - 2}-01-01"
            default_before_end = f"{y - 1}-12-31"
            default_after_start = f"{y}-01-01"
            default_after_end = min(avail_end, f"{y + 2}-12-31")
    else:
        # 연도가 명시되지 않은 경우 가용 기간을 전반/후반으로 분할
        try:
            s_dt = dt.date.fromisoformat(avail_start[:10])
            e_dt = dt.date.fromisoformat(avail_end[:10])
            mid = s_dt + (e_dt - s_dt) // 2
            default_before_start = s_dt.isoformat()
            default_before_end = mid.isoformat()
            default_after_start = (mid + dt.timedelta(days=1)).isoformat()
            default_after_end = e_dt.isoformat()
        except ValueError:
            pass

    pb = _normalize_period_input(period_before, default_before_start, default_before_end)
    pa = _normalize_period_input(period_after, default_after_start, default_after_end)

    # 반경 자연어 추출
    radius_override: int | None = None
    km_m = _RADIUS_KM_RE.search(question)
    if km_m:
        radius_override = max(50, min(5000, int(round(float(km_m.group(1)) * 1000))))
    else:
        m_m = _RADIUS_M_RE.search(question)
        if m_m:
            radius_override = max(50, min(5000, int(m_m.group(1))))

    # 요청 타당성(비합리적 기간·초해상도 객체) 검사
    unreasonable: list[str] = []
    for label, pdict in (("before", pb), ("after", pa)):
        try:
            s_d = dt.date.fromisoformat(pdict["start"][:10])
            e_d = dt.date.fromisoformat(pdict["end"][:10])
            if e_d < dt.date(1972, 7, 23):
                unreasonable.append(
                    f"Requested {label} period ({pdict['start']} to {pdict['end']}) predates public Landsat/Sentinel satellite archives (1972)."
                )
            if s_d > today:
                unreasonable.append(
                    f"Requested {label} period ({pdict['start']}) is in the future relative to {today.isoformat()}."
                )
            if s_d > e_d:
                unreasonable.append(f"Invalid {label} period ordering: start {s_d} > end {e_d}.")
        except ValueError:
            unreasonable.append(f"Unparseable ISO date in {label} period: {pdict}.")

    sub_res = bool(_SUBRES_RE.search(question))
    final_indicators = list(dict.fromkeys(indicators or default_indicators))

    return ParsedIntent(
        analysis_type=analysis_type,
        period_before=pb,
        period_after=pa,
        event_date=inferred_event,
        indicators=final_indicators,
        radius_override_m=radius_override,
        language=language or "en",
        unreasonable_reasons=unreasonable,
        sub_resolution_warning=sub_res,
    )
