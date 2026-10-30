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

The landing page contains a static preview; it does not display live analysis results. Live work is submitted through a signed GitHub webhook or run directly with the CLI below.

## Analyze one public pull request (read-only)

With Ollama running and settings in `.env`, run:

```powershell
python -m sentinel.analyze_pr --repo iyogisharma001/sentinel-demo --pr 1
```

This downloads the public PR metadata and source archives, runs the local workflow and sandbox, then writes JSON and Markdown reports under `.sentinel-work/reports/`. Pass `--output-dir .sentinel-work/my-reports` to choose another local folder. The CLI makes GitHub read requests only; it does not create comments, checks, reviews, commits, or merges.

The API webhook also verifies `X-Hub-Signature-256` with HMAC-SHA256 and constant-time comparison. GitHub comments/checks/SARIF are disabled by default. To enable those integrations deliberately, set `ENABLE_GITHUB_WRITES=true`; patch application still requires an explicit reviewer action, and Sentinel has no merge operation.

## Run the local evaluation fixtures

Build the sandbox image first, then run:

```powershell
python -m sentinel.evaluate
```

The default cases are local base/head source fixtures; they do not fetch GitHub repositories. They include two simple fixes, one incomplete fix intended to exercise repair, one behavior-preserving refactor, and one comment-only change where no regression is expected. `--cases` selects a different JSON fixture list, `--models` selects comma-separated model IDs, and `--output-dir` selects the results folder.

The command writes:

- `results/results.csv`
- `results/results.md`
- `results/results.json`

## Results

Verified for this follow-up on Python 3.13.4:

- Ruff: passed.
- Pytest: 45 passed in 13.17 seconds.
- Total test coverage: 61%.
- Ollama `qwen3.5:4b` accepted `reasoning_effort: "none"`; a direct OpenAI-compatible request returned `OK` with no reasoning field.

Three read-only runs on `iyogisharma001/sentinel-demo` PR #1 completed using Ollama and Docker. Each generated five tests and reported 0 REGRESSION, 2 CONTROL, 3 BAD_TEST_ERROR, and 0 BAD_ASSERTION. Durations were 548.877, 622.099, and 537.058 seconds. Each BAD_TEST_ERROR test used two repair attempts but still failed on base with a `ModuleNotFoundError`; therefore 0 generated tests qualified as regression evidence in these runs. The reports are under `.sentinel-work/reports/pr1-final-run1-verified/`, `pr1-final-run2/`, and `pr1-final-run3/`.

The five-fixture Ollama/Docker evaluation has not completed, so there are no fixture accuracy, regression-detection, or latency figures to report. An earlier attempt before the Ollama thinking-control update stalled while waiting for the local model response. Evaluation outputs are written incrementally under `results/` when the command completes cases.

The CSV and Markdown table include the generated-test count, REGRESSION/CONTROL/BAD_TEST_ERROR/BAD_ASSERTION counts, elapsed duration, token count, and notes. Metric definitions are included in the Markdown report. Results are local artifacts and are ignored by Git.

### Evaluation metrics

- **Tests generated:** number of generated test artifacts returned for a case.
- **REGRESSION:** the generated test fails on base and passes on head. This is the only category counted as regression evidence.
- **CONTROL:** the test passes on base and head; it does not show that the change altered behavior.
- **BAD_TEST_ERROR:** the test has a syntax, import/name, collection, sandbox, or timeout error.
- **BAD_ASSERTION:** an assertion fails on head. This is distinct from errors in the generated test code.
- **Duration:** wall-clock seconds for the case, including model and sandbox calls.
- **Tokens:** prompt plus completion tokens reported by the configured model API. A zero means the provider did not return usage or the run failed before usage was available.
- **Notes:** the workflow's short summary; JSON contains detailed output and per-test evidence.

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
- Target repository dependencies are not installed dynamically. Add a reviewed, pinned sandbox image for projects needing extra packages.
- The evaluator's five fixtures are small demonstrations, not a statistically meaningful benchmark. No performance or accuracy claim is made from them until a real run completes.
- Public PR analysis requires network access from the host to GitHub and to the configured model endpoint. The test container itself has networking disabled.
- Static analysis checks are heuristic and should not replace a security review.

## Development checks

```powershell
python -m ruff check .
python -m pytest -q
python -m pytest --cov=sentinel --cov-report=term-missing
```

GitHub Actions runs Ruff, pytest with coverage, and builds the application and sandbox Docker images.
