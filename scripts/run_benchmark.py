#!/usr/bin/env python3
"""Run live public-archive benchmark for development sites and unseen generalization checks."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

SUBMISSION_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SUBMISSION_ROOT / "starter_app"))

from app.pipeline import get_answer_validator, load_manifest_sites, run_analysis  # noqa: E402


def main() -> None:
    sites = load_manifest_sites()
    validator = get_answer_validator()
    q_file = SUBMISSION_ROOT / "data" / "development_questions.jsonl"
    out_root = SUBMISSION_ROOT / "outputs"
    out_root.mkdir(parents=True, exist_ok=True)

    answers: list[dict] = []
    for line in q_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        req = json.loads(line)
        qid = req["question_id"]
        sid = req.get("site_id")
        site_rec = sites.get(sid) if sid else None
        art_dir = out_root / (sid or ("dev_site_002" if qid == "q_dev_003" else f"unregistered_{qid}"))
        t0 = time.monotonic()
        bundle = run_analysis(
            question=req["question"],
            question_id=qid,
            location=req.get("location"),
            site_record=site_rec,
            radius_m=int(req.get("radius_m", 500)),
            language=req.get("language", "en"),
            use_cache=True,
            output_dir_override=art_dir,
        )
        ans = bundle["answer"]
        validator.validate(ans)
        answers.append(ans)
        print(
            f"[DEV] {qid} | type={ans['analysis_type']} | conf={ans['confidence']} | "
            f"needs_review={ans['needs_review']} | barrier={ans.get('barrier_status')} | "
            f"ev={len(ans['evidence'])} | water_delta={ans['values'].get('water_extent_delta_m2')} m2 | "
            f"elapsed={time.monotonic() - t0:.2f}s"
        )

    dev_jsonl = out_root / "development_answers.jsonl"
    dev_jsonl.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in answers) + "\n",
        encoding="utf-8",
    )

    # 미공개 실제 유럽 댐 철거 사례(Vezins Dam, France, 2019-2020) 콜드 + 캐시 일반화 검증
    unseen_q = (
        "Was a river barrier removed near this location after 2019, and how did upstream "
        "and downstream water extent and observed flood extent change?"
    )
    t_cold = time.monotonic()
    b_cold = run_analysis(
        question=unseen_q,
        question_id="q_unseen_vezins_001",
        location="48.5947, -1.2518",
        radius_m=1500,
        use_cache=True,
        output_dir_override=out_root / "unseen_vezins_dam",
    )
    cold_s = time.monotonic() - t_cold
    validator.validate(b_cold["answer"])

    t_warm = time.monotonic()
    b_warm = run_analysis(
        question=unseen_q,
        question_id="q_unseen_vezins_001_cached",
        location="48.5947, -1.2518",
        radius_m=1500,
        use_cache=True,
    )
    warm_s = time.monotonic() - t_warm
    validator.validate(b_warm["answer"])

    va = b_cold["answer"]
    print(
        f"[UNSEEN VEZINS] barrier={va.get('barrier_status')} | conf={va['confidence']} | "
        f"needs_review={va['needs_review']} | ev={len(va['evidence'])} | "
        f"water_before={va['values'].get('water_extent_before_m2')} -> after={va['values'].get('water_extent_after_m2')} "
        f"(pct={va['values'].get('water_extent_change_pct')}%) | "
        f"upstream_delta={va.get('upstream_downstream_measurements', {}).get('upstream_water_delta_m2')} m2 | "
        f"cold={cold_s:.2f}s | cached={warm_s:.3f}s"
    )

    # 비합리적 요청(1955년 위성 아카이브 이전) 정직한 거절 및 스키마 검증
    b_refusal = run_analysis(
        question="Was a dam removed at this location in 1955?",
        question_id="q_unseen_refusal_1955",
        location="48.5947, -1.2518",
        radius_m=1000,
        use_cache=False,
    )
    validator.validate(b_refusal["answer"])
    ra = b_refusal["answer"]
    print(
        f"[UNSEEN REFUSAL 1955] conf={ra['confidence']} | needs_review={ra['needs_review']} | "
        f"ev={len(ra['evidence'])} | answer={ra['answer'][:120]}"
    )

    (out_root / "unseen_generalization_answers.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in (va, ra)) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
