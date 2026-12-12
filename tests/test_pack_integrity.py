import json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
def test_integrity():
 forbidden={'opengrep-results.json','trivy-results.json','opengrep-results.sarif','trivy-findings.txt'}
 found=[p for p in ROOT.rglob('*') if p.name in forbidden]
 forbidden_dirs={'.pytest_cache','__pycache__','scan-reports','.venv','venv'}
 found += [p for p in ROOT.rglob('*') if p.is_dir() and p.name in forbidden_dirs]
 found += [p for p in ROOT.rglob('*') if p.is_file() and p.suffix in {'.pyc','.pyo'}]
 if found: raise AssertionError(f'Forbidden generated files or directories: {found}')
 for p in [ROOT/'compose.yaml',ROOT/'data/development_sites.json',ROOT/'data/development_questions.jsonl']:
  if not p.is_file(): raise AssertionError(f'Missing {p}')
