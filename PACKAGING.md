# Packaging

Before uploading the starter pack:

1. Remove generated reports, caches, bytecode, virtual environments, credentials, and downloaded satellite scenes.
2. Run `python -m pytest`.
3. Regenerate `CHECKSUMS.sha256` from the pack root:

   ```bash
   python -c "from hashlib import sha256; from pathlib import Path; root=Path('.'); excluded={'.pytest_cache','__pycache__','scan-reports','.venv','venv'}; files=sorted(p for p in root.rglob('*') if p.is_file() and p.name!='CHECKSUMS.sha256' and not any(part in excluded for part in p.parts)); print('\n'.join(f'{sha256(p.read_bytes()).hexdigest()}  {p.as_posix()}' for p in files))" > CHECKSUMS.sha256
   ```

4. Verify the archive contains no `.pyc`, `.pyo`, `.pytest_cache`, `scan-reports`, `opengrep-results.json`, `trivy-results.json`, `.env`, or credential files.

Reports belong in `../scan-reports`, never in this directory.
