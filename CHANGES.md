# SWE-Sentinel upgrade log

Branch: `improve/sentinel-v2`

## Phases and commits

| Phase | Commit | Files changed | What changed, why, and where to see it | Local check result |
| --- | --- | --- | --- | --- |
| 0 — Audit | `6b4e529` | `AUDIT.md` | Maps the original README and landing-page claims to code or gaps, then documents the original `analyze_pr.py` flow. Open the audit file. | Ruff passed; 13 pytest tests passed. |
| 1 — Test placement and quality | `8fce732` | `sentinel/models.py`, `sentinel/sandbox.py`, `sentinel/workflow.py`, `tests/test_sandbox.py`, `tests/test_reporting.py` | Adds PR-specific generated test placement in a disposable workspace, collision rejection, separate existing-suite execution, base/head per-test evidence, and REGRESSION/CONTROL/BAD classification. Check the Markdown report or unit tests. | Ruff passed; 17 pytest tests passed. |
| 2 — Sandbox hardening | `0c1d15c` | `.env.example`, `docker-compose.yml`, `sentinel/config.py`, `sentinel/sandbox.py`, `tests/test_sandbox_config.py` | Adds non-root container identity, an enforced execution timeout, source-transfer mode, and checks for network, memory/CPU/PID limits, dropped capabilities, `no-new-privileges`, and read-only bind mode. Run the sandbox tests. | Ruff passed; 20 pytest tests passed. |
| 3 — Small-model robustness | `de44002` | `sentinel/agents.py`, `sentinel/models.py`, `sentinel/workflow.py`, `tests/test_agents.py` | Adds `<think>` removal and JSON extraction, Pydantic validation, one parse-error retry, a hard maximum of three repair attempts, attempt logs, and model/token/duration/failure reporting. Run the agent tests. | Ruff passed; 24 pytest tests passed. |
| 4 — Evaluation harness | `87b5a2a` | `.gitignore`, `evals/cases.json`, `sentinel/evaluate.py`, `tests/test_evaluate.py` | Adds five local fixture scenarios, `python -m sentinel.evaluate`, CSV/Markdown/JSON output, and metric definitions. Results are saved after each completed fixture under `results/`. | Ruff passed; 27 pytest tests passed. |
| 5 — Reports | `3e89908` | `sentinel/workflow.py`, `tests/test_reporting.py` | Adds a summary, risk notes, separate existing-suite results, base/head test evidence, classification counts, and limitations to Markdown reports. JSON output remains available. Inspect a generated report or run report tests. | Ruff passed; 27 pytest tests passed. |
| 6 — Security and tests | `8444150` | `.env.example`, `sentinel/config.py`, `sentinel/main.py`, `tests/test_security_defaults.py` | Makes GitHub comments/checks/SARIF and review actions opt-in with `ENABLE_GITHUB_WRITES=false` by default; adds checks for no-write behavior, signed webhook handling, and log-token redaction. HMAC verification uses constant-time comparison. Run the security tests. | Ruff passed; 31 pytest tests passed. |
| 7 — Documentation and final verification | Pending commit | `README.md`, `AUDIT.md`, `web/index.html`, `sentinel/evaluate.py`, `sentinel/workflow.py`, `sentinel/agents.py`, `sentinel/analyze_pr.py`, `sentinel/sandbox_smoke.py`, tests | Documents setup and limitations, labels the web preview as static, adds a real sandbox smoke command, prefers exception-type assertions, saves fixture results incrementally, and classifies against the original head before repair. Open README; run the commands below. | Ruff passed; 34 pytest tests passed in 6.95 seconds; 55% coverage; real Docker smoke test passed (1 test). |

## Reproduce the checks

From PowerShell at the repository root:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
docker build -t swe-sentinel-sandbox:latest -f Dockerfile .
python -m ruff check .
python -m pytest -q
python -m pytest --cov=sentinel --cov-report=term-missing
python -m sentinel.sandbox_smoke
```

The final local verification used Python 3.13.4. The unit tests mock the Docker API to verify container options; `python -m sentinel.sandbox_smoke` additionally ran one test in the real Docker image and returned exit code 0.

Run the five local fixture cases with the Ollama settings in `.env`:

```powershell
python -m sentinel.evaluate
```

The intended outputs are `results/results.csv`, `results/results.md`, and `results/results.json`. Each completed fixture is saved immediately.

Run a public PR analysis without GitHub write permissions:

```powershell
python -m sentinel.analyze_pr --repo iyogisharma001/sentinel-demo --pr 1
```

Reports are written under `.sentinel-work/reports/` unless `--output-dir` is supplied. This CLI performs GitHub GET requests and local writes only.

For each phase’s Ruff and pytest checks, the commands were `python -m ruff check .` and `python -m pytest -q`; the table records the pass count after each phase. Phase 7 also ran pytest with coverage. To reproduce those checks in the project environment, activate `.venv` first as shown above.

## Not verified

- The five-fixture run using Ollama model `qwen3.5:4b` did not complete. The observed stack trace was waiting for response headers in the local model HTTP request, before the first case reached Docker. No fixture results or model-performance metrics are claimed.
- The incomplete-fix fixture is designed to exercise the repair path, but the local-model repair behavior was not observed end to end because the evaluation stalled before sandbox execution.
- The real Docker smoke test confirms one generated pytest test ran successfully. It does not independently inspect every active container setting; those configuration values are covered by mocked Docker API unit tests.
- GitHub webhook, Check Run, comment, and reviewer-approval flows were tested with local mocks/test clients, not against a live repository. GitHub writes remain disabled by default.
- GitHub Actions was not run from this workspace. The configured workflow includes Ruff, pytest with coverage, and Docker image builds.

No `.env` contents or credentials were added to the commits. Evaluation output directories are ignored by Git.
