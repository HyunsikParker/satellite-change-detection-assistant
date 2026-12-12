# Standard security commands

Create reports outside the pack:

```bash
mkdir -p ../scan-reports
opengrep scan --config auto \
  --exclude-rule gitlab.security_code_scan.SCS0004-1 \
  --exclude-rule gitlab.bandit.B101 \
  --json --output ../scan-reports/opengrep-results.json .

trivy fs --timeout 10m \
  --scanners vuln,secret,misconfig,license \
  --format json --output ../scan-reports/trivy-results.json .
```

`SCS0004-1` is excluded because OpenGrep 2.1.0 cannot parse that external C# rule and this pack contains no C#. `B101` is excluded because the only assertion checks eligible for that rule are test checks; the pack itself avoids bare asserts. Reviewers should use a trusted external configuration and the same versions.
