# SWE-Sentinel

SWE-Sentinel is a Python service and local CLI for reviewing pull-request changes. It uses Tree-sitter to build context from changed code, asks an OpenAI-compatible language model to suggest tests and findings, and runs generated tests in a disposable Docker container against the pull-request head and base revisions.

Sentinel reports evidence; it does not decide whether a change is safe. A passing generated test is useful only when it fails on base and passes on head. Any proposed patch remains behind an explicit human review action.

## Architecture

```mermaid
flowchart TD
    A[GitHub PR webhook or local CLI] --> B[Fetch diff and base/head source]
    B --> C[Tree-sitter changed-file context]
    C --> D[LangGraph analyst and test synthesizer]
    D --> E[Existing suite on head]
    D --> F[Generated tests on head and base]
    E --> G[Evidence report]
    F --> G
    G --> H[Local JSON and Markdown]
    G --> I{GitHub writes enabled?}
    I -->|No, default| J[Read-only report]
    I -->|Yes| K[Check and comment]
    K --> L[Human approval]
    L --> M[Apply reviewed patch to PR branch]
    N[Docker sandbox] -. runs .-> E
    N -. runs .-> F
```

## Windows and Ollama setup

Requirements: Python 3.13, Docker Desktop using Linux containers, and Ollama with a model already pulled. The default sandbox image supports Python tests; target-project dependencies are not installed automatically.

From PowerShell in the repository root:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
docker build -t swe-sentinel-sandbox:latest -f Dockerfile .
```

Copy `.env.example` to `.env` and set the local model configuration. Keep all credentials private. For Ollama, the relevant variables are `OPENAI_API_KEY` (a non-empty local placeholder such as `ollama`), `OPENAI_BASE_URL` (for example `http://localhost:11434/v1`), and `LLM_MODEL` (for example `qwen3.5:4b`). Optional model controls are `LLM_TEMPERATURE=0` for reproducible sampling and `LLM_THINKING=off` to request no reasoning output from Ollama. `MAX_TEST_REPAIR_ATTEMPTS=2` controls the separate generated-test repair loop. Confirm that Ollama is serving the model with `ollama list`.

Start the API and open the dashboard or API docs:

```powershell
python -m sentinel
```

- Dashboard: `http://localhost:8000/`
- Health: `http://localhost:8000/health`
- Readiness: `http://localhost:8000/ready`
- Swagger docs: `http://localhost:8000/docs`

The dashboard at `/` can submit a public pull request for a live, read-only analysis and displays its job progress and report. Its terminal illustration is sample content; only the report returned after submitting a PR is live evidence. Keep the service private or add authentication before exposing the dashboard publicly.

### Dependency-aware sandbox setup

The sandbox never gets network access. For projects with extra dependencies, build a reviewed image containing a wheelhouse and configure an operator-owned setup command. The setup command is tokenized and executed inside the same resource-limited, network-disabled sandbox as the tests; pull-request files cannot choose or override it. For Python, maintain a hash-pinned lock file and build the wheelhouse from reviewed binary wheels. Example `.env` setting:

```dotenv
SANDBOX_SETUP_COMMAND=python -m pip install --no-index --find-links=/opt/sentinel/wheelhouse --require-hashes --target=/workspace/.sentinel-deps -r requirements.lock
```

The selected sandbox image must contain `/opt/sentinel/wheelhouse`; the command adds `/workspace/.sentinel-deps` to `PYTHONPATH` for the test run. Dependency setup has the same wall-clock, memory, CPU, process, user, and network restrictions as test execution. A failed setup is reported as `BAD_TEST_ERROR` evidence with its own marker and is not treated as a model-repairable assertion failure. Keep dependency setup configuration under operator control and only use lock files and wheelhouses you have reviewed.

## Analyze one public pull request (read-only)

With Ollama running and settings in `.env`, run:

```powershell
python -m sentinel.analyze_pr --repo iyogisharma001/sentinel-demo --pr 1
```

This downloads the public PR metadata and source archives, runs the local workflow and sandbox, then writes JSON and Markdown reports under `.sentinel-work/reports/`. Pass `--output-dir .sentinel-work/my-reports` to choose another local folder. The CLI makes GitHub read requests only; it does not create comments, checks, reviews, commits, or merges.

The API webhook also verifies `X-Hub-Signature-256` with HMAC-SHA256 and constant-time comparison. GitHub comments/checks/SARIF are disabled by default. To enable those integrations deliberately, set `ENABLE_GITHUB_WRITES=true`; patch application still requires an explicit reviewer action, and Sentinel has no merge operation.

## Run the local evaluation fixtures

For the Python fixture benchmark, build its smaller Python-only sandbox image, then run:

```powershell
$env:SANDBOX_IMAGE = "swe-sentinel-evaluation:latest"
docker build -t $env:SANDBOX_IMAGE -f Dockerfile.evaluation .
python -m sentinel.evaluate
```

The normal `Dockerfile` remains the full Python and Node sandbox used for mixed-language repositories.

The default corpus has 12 local base/head Python fixtures; it does not fetch GitHub repositories. Cases cover input validation, boundary and logic fixes, incomplete fixes, behavior-preserving refactors, and a no-op change. Each fixture has a reviewed `expected_regression` label. `--cases` selects a different JSON fixture list, `--models` selects comma-separated model IDs, and `--output-dir` selects the results folder.

The command writes:

- `results/results.csv`
- `results/results.md`
- `results/results.json`

The report includes case-level precision, recall, specificity, F1, generated-test error rate, evaluation errors, and model request failures, plus the confusion matrix and per-case evidence. These metrics describe only the selected fixture corpus. Fixture labels are annotations in `evals/cases.json`; have someone review them before treating them as ground truth. A small synthetic corpus is a development signal, not a claim of performance on arbitrary repositories. The fixture evaluator disables production patch-proposal retries because it measures test generation and verification; `--test-repair-attempts 0` measures first-pass test quality. Model calls use `LLM_TIMEOUT_SECONDS` (default 240) with SDK retries disabled.

## Results

Verified locally on Python 3.13.4:

- Ruff: passed.
- Pytest: 68 passed in 12.14 seconds.
- Total test coverage: 67.00%; CI enforces a 60% coverage floor.
- The Python-only evaluation image was built and the Docker smoke test passed.

The first-pass evaluation on the local `qwen3.5:4b` model (test repairs and patch proposals disabled) covered all 12 synthetic fixtures and 32 generated tests. It detected 6 of 9 expected behavior changes, reported no false positives, and produced precision 100%, recall 66.7%, F1 80%, and an 18.8% bad-test rate. Three cases had LLM request failures, and one case hit a transient sandbox-unavailable result. These figures describe only this run and this small fixture corpus; they are not a claim of general performance. The ignored raw reports are in `results/resume-readiness/`.

Earlier exploratory runs on `iyogisharma001/sentinel-demo` PR #1 generated tests that failed with missing dependencies and produced no regression evidence. Those results motivated the operator-controlled, offline dependency setup. The local benchmark is a development measurement, not independent ground truth, and model request failures remain visible as failures in its report.

### Evaluation metrics

- **Tests generated:** number of generated test artifacts returned for a case.
- **REGRESSION:** the generated test fails on base and passes on head. This is the only category counted as regression evidence.
- **CONTROL:** the test passes on base and head; it does not show that the change altered behavior.
- **BAD_TEST_ERROR:** the test has a syntax, import/name, collection, sandbox, or timeout error.
- **BAD_ASSERTION:** an assertion fails on head. This is distinct from errors in the generated test code.
- **Duration:** wall-clock seconds for the case, including model and sandbox calls.
- **Tokens:** prompt plus completion tokens reported by the configured model API. A zero means the provider did not return usage or the run failed before usage was available.
- **Notes:** the workflow's short summary; JSON contains detailed output and per-test evidence.
- **Case-level scores:** a case counts as detected if at least one generated test is classified REGRESSION. Precision, recall, specificity, and F1 compare that decision with the reviewed fixture label.
- **Bad-test rate:** BAD_TEST_ERROR plus BAD_ASSERTION outcomes divided by generated tests; report `n/a` when the run generated no tests.

## Sandbox and repair behavior

Each generated test uses a separate `tests/test_sentinel_generated_<pr>_<index>.py` file in a disposable workspace. Before starting Docker, the host parses each file, checks undefined names with Ruff F821, and verifies imports from local project modules. The harness deterministically adds `import pytest` when needed and imports a uniquely matched changed project symbol when the test left it undefined; all such changes appear under “Harness fixes applied” in the report. A collision with an existing file is rejected without overwriting it. Sentinel runs the project's existing head suite separately, then runs each generated test against head and base and classifies the results.

Generated test outcomes are **REGRESSION** (fails on base, passes on head), **CONTROL** (passes on both), **BAD_TEST_ERROR** (syntax, import, name, collection, or execution error), or **BAD_ASSERTION** (an assertion fails on head). Only REGRESSION tests count as evidence. For a BAD_TEST_ERROR, a separate test-repair loop gives the model the exact error output and current test; each candidate is revalidated on the host before it can run in Docker. The loop is capped by `MAX_TEST_REPAIR_ATTEMPTS` and is distinct from production patch repair. Reports list the attempt count per generated test and explicitly say when zero tests qualified as evidence.

Docker containers are configured with networking disabled, a 1 GiB memory limit, one CPU, a PID limit of 128, a wall-clock timeout, UID/GID 10001, all Linux capabilities dropped, and `no-new-privileges`. Local bind mode makes the container root read-only and mounts only the temporary workspace writable; Compose archive mode uses a disposable writable overlay because the daemon may not see the host path. These are Docker configuration controls, not a hardened VM boundary.

To run one small real-container smoke test with the configured image:

```powershell
python -m sentinel.sandbox_smoke
```

`MAX_REPAIR_ATTEMPTS` is clamped to a hard maximum of three. A patch is applied only to the temporary checkout for verification. It is never committed or sent to GitHub by the local CLI. For webhook mode with GitHub writes enabled, applying a passing patch requires an explicit human action and writes a commit on the PR branch; it still does not merge.

## Known limitations

- Tree-sitter context is limited to supported Python, JavaScript, and TypeScript files and changed-file slices; this is not a complete code property graph.
- Generated tests are LLM suggestions. Results depend on the model, prompt, and dependency support, and passing tests do not prove correctness.
- Dependency setup is opt-in and controlled by the operator. Use a reviewed image, hash-pinned lock file, and offline wheelhouse; arbitrary dependency setup is not inferred from an untrusted pull request.
- The evaluator's 12 fixtures are a development benchmark, not a statistically representative sample of real-world PRs. Do not claim general accuracy from fixture scores.
- Public PR analysis requires network access from the host to GitHub and to the configured model endpoint. The test container itself has networking disabled.
- Docker's controls are defense in depth, not a hardened VM boundary. Compose defaults to requiring an installed runtime such as gVisor (`runsc`) or Kata and fails closed if it is not configured. The local `.env.example` leaves the requirement off for development machines without that runtime. The compose worker still needs access to the Docker daemon, so deploy it on a dedicated, least-privilege host.
- Static analysis checks are heuristic and should not replace a security review.

## Development checks

```powershell
python -m ruff check .
python -m pytest -q
python -m pytest --cov=sentinel --cov-report=term-missing
```

The project dashboard and CLI are useful for a live walkthrough: start the service, open `http://localhost:8000/`, submit a public PR URL, and inspect the base-versus-head evidence. The service needs a configured model endpoint and Docker image; the sandbox itself stays offline.

GitHub Actions runs Ruff, pytest with coverage, and builds the application and sandbox Docker images.
