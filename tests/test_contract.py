import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT=Path(__file__).resolve().parents[1]


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_contract():
 rows=[json.loads(x) for x in open(ROOT/'data/development_questions.jsonl') if x.strip()]
 if len(rows)!=3: raise AssertionError('Expected three fixture questions')
 if not all({'question_id','question','radius_m','language'}<=row.keys() for row in rows): raise AssertionError('Question contract mismatch')


def test_examples_match_canonical_schemas():
    question_schema = load_json(ROOT / "schemas/question.schema.json")
    answer_schema = load_json(ROOT / "schemas/answer.schema.json")
    request = load_json(ROOT / "examples/sample_request.json")
    answer = load_json(ROOT / "examples/sample_answer.json")

    Draft202012Validator(question_schema).validate(request)
    Draft202012Validator(answer_schema).validate(answer)
