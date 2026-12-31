# SWE-Sentinel

[![CI](https://github.com/iyogisharma001/SWE-Sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/iyogisharma001/SWE-Sentinel/actions/workflows/ci.yml)

A pull request can say it fixes a bug without any proof that a test would have caught that bug.

SWE-Sentinel is a Python service and local CLI that looks for that proof. It asks a language model to write tests for the changed code, then runs them in a disposable Docker container on the code before and after the pull request. A test counts as evidence only if it fails before the change and passes after it.

In one run on real, merged bug-fix pull requests from toolz, boltons and more-itertools, Sentinel found this evidence in **6 of 8**, using a small local model (`qwen3.5:4b`) on CPU. This is a small sample and a single run, and the model sees the tests written by the pull request's author, so the result does not show that the model would find the bugs unaided. See [Results](#results) for details.

Sentinel reports evidence; it does not decide whether a change is safe. Any patch it proposes needs explicit human approval.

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

### Code map

| Module | Responsibility |
| --- | --- |
| `sentinel/workflow.py` | LangGraph pipeline: analyst → test synthesis → sandbox runs → base comparison → optional patch → finish |
| `sentinel/generated_tests.py` | Lifecycle of one generated test: host pre-flight, repair loop, head run, base run, classification |
| `sentinel/test_harness.py` | Host-side checks before Docker: syntax, undefined names (Ruff F821), imports that will resolve in the sandbox |
| `sentinel/evidence.py` | REGRESSION / CONTROL / BAD_TEST_ERROR / BAD_ASSERTION classification and summaries |
| `sentinel/agents.py` | Prompts, tool schemas, and forced tool calls to an OpenAI-compatible model |
| `sentinel/sandbox.py` | Disposable workspace and locked-down Docker container that runs pytest or jest |
| `sentinel/analysis.py` | Tree-sitter context for changed files and heuristic risk indicators |
| `sentinel/github.py` | GitHub REST client: diffs, safe tarball extraction, checks, comments, reviewer-approved commits |
| `sentinel/reporting.py` | Markdown report |
| `sentinel/main.py` | FastAPI webhook service, job tracking, and the reviewer patch page |
| `sentinel/analyze_pr.py` | Read-only CLI for one public PR |
| `sentinel/evaluate.py`, `sentinel/evaluate_prs.py` | Local fixture evaluation and real-PR evaluation |

## Windows and Ollama setup

Requirements: Python 3.13, Docker Desktop using Linux containers, and Ollama with a model already pulled. The default sandbox image supports Python tests; target-project dependencies are not installed automatically.

From PowerShell in the repository root:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
docker build -t swe-sentinel-sandbox:latest -f Dockerfile .
```

Copy `.env.example` to `.env` and set the local model configuration. Keep all credentials private. For Ollama, the relevant variables are `OPENAI_API_KEY` (a non-empty local placeholder such as `ollama`), `OPENAI_BASE_URL` (for example `http://localhost:11434/v1`), and `LLM_MODEL` (for example `qwen3.5:4b`). Optional model controls are `LLM_TEMPERATURE=0` for reproducible sampling and `LLM_THINKING=off` to request no reasoning output from Ollama. `MAX_TEST_REPAIR_ATTEMPTS=2` controls the separate generated-test repair loop. `LLM_CONTEXT_TOKENS` (default 4096) must match the context window the model is served with; Ollama uses 4096 unless `OLLAMA_CONTEXT_LENGTH` is raised on the server. Sentinel sends only the code around each change and trims prompts to fit, because a server that receives an oversized prompt silently drops its beginning. Confirm that Ollama is serving the model with `ollama list`.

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
python -m sentinel.analyze_pr --repo pytoolz/toolz --pr 635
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

## Evaluate on real bug-fix pull requests

`evals/real_prs.json` lists merged bug-fix PRs from public, dependency-free Python libraries (toolz, boltons, more-itertools). Each is analyzed with the read-only pipeline above:

```powershell
python -m sentinel.evaluate_prs
```

The headline metric is the share of bug-fix PRs where at least one generated test is REGRESSION evidence (fails on the PR's base commit, passes on its head commit). Results are written to `results/real-prs/` after every case (the run reported below is saved in `evals/real_prs_results_2026-11-23.md` and `.json`), so an interrupted run still leaves a report. `--limit N` runs only the first N cases; `--cases` selects another list. A case can set `"expected": "no_regression"` to act as a control, and the report counts any evidence found on controls as false evidence.

Two caveats apply to these numbers. The model sees the whole PR diff, including tests the PR author added, so it can borrow from them. And the sandbox does not install dependencies, so only projects that run with pytest alone are suitable.

## Results

### Real bug-fix pull requests

One run of `python -m sentinel.evaluate_prs` on 23 November 2026, using Ollama `qwen3.5:4b` on CPU (4,096-token context window) and the default Docker sandbox:

**Regression evidence found in 6 of 8 merged bug-fix PRs from toolz, boltons and more-itertools.** Of the other two, the model returned no usable tests for one, and wrote only an incorrect test for the other. The saved run also included a demo PR of mine, which is left out here because its repository no longer exists.

| PR | Evidence | Model tests | REGRESSION | CONTROL | BAD_TEST_ERROR | BAD_ASSERTION | Duration (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| pytoolz/toolz#635 | yes | 3 | 1 | 1 | 0 | 1 | 327 |
| mahmoud/boltons#450 | yes | 1 | 1 | 0 | 0 | 0 | 287 |
| mahmoud/boltons#406 | yes | 1 | 1 | 0 | 0 | 0 | 541 |
| mahmoud/boltons#403 | model failed | 0 | — | — | — | — | 1,242 |
| more-itertools/more-itertools#1342 | yes | 3 | 3 | 0 | 0 | 0 | 1,802 |
| more-itertools/more-itertools#1311 | yes | 1 | 1 | 0 | 0 | 0 | 521 |
| more-itertools/more-itertools#1153 | yes | 2 | 1 | 1 | 0 | 0 | 426 |
| more-itertools/more-itertools#1082 | no | 1 | 0 | 0 | 0 | 1 | 884 |

Across the 7 PRs where the model produced tests: 12 tests, 8 REGRESSION, 2 CONTROL, 0 BAD_TEST_ERROR (no import or syntax failures), and 2 BAD_ASSERTION, where the model's expected value was wrong. The median time per PR, across all 8, was 531 seconds on CPU. For `boltons#403` the model's reply could not be parsed after one retry, so Sentinel ran its fallback import smoke test; the report labels this `llm_parse_failure`, and the smoke test is not counted.

How to read these numbers:

- **The sample is small.** 8 PRs from 3 repositories, chosen because they run with pytest alone. This shows the approach works on real code. It is not a benchmark.
- **The model sees the PR's own tests.** Every PR here includes the author's test in its diff, and some generated tests closely follow it (for example `toolz#635`). The results show that Sentinel can produce and *verify* a test that proves a fix. They do not show that the model would find the bug unaided.
- **One run, one model.** LLM output varies between runs.

### History: what had to be fixed to get here

Before this round of fixes, three runs on the demo PR (its repository has since been deleted) produced 0 REGRESSION each, and every real PR fell back to the import smoke test. The causes were bugs, not model quality:

1. **Import validation accepted imports that could not work** (`from auth.claims import ...` for `src/auth/claims.py`). These tests then failed in Docker with `ModuleNotFoundError`. Imports are now checked against what the sandbox can actually resolve, and the model is told the exact import paths.
2. **The base revision ran the unrepaired test.** After a test was fixed for the head run, the original version without the fixes was what ran on base.
3. **Prompts overflowed the model's context window.** Up to 20,000 characters per changed file, plus symbol tables, call graphs and the diff, came to about 17,000 tokens. Ollama silently kept only the last 2,050, which dropped the instructions and the tool schema. The model now receives only the functions around each changed line, and the prompt is trimmed to fit `LLM_CONTEXT_TOKENS`.
4. **Model failures were hidden.** The fallback smoke test was reported as if the model had written it. Fallback tests are now labelled, the model failure stays as the failure category, and evaluations count fallback tests separately.

Other bugs fixed along the way: the heuristic security check crashed on the pattern `eval(` (it was treated as a regex); PR comments were skipped under GitHub App authentication; patches failed to apply, or had their line endings rewritten, on Windows hosts; and the CLI failed on PRs from deleted forks.

### Code checks

CI runs Ruff (lint and format check), the test suite with coverage, and the Docker builds for the application and sandbox images. Total test coverage was about **82%** on 26 December 2026, measured with Python 3.13.4 on Windows 11 (61% before the refactor).

Local fixture evaluation (`python -m sentinel.evaluate`): not re-run after these changes.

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

Each generated test uses a separate `tests/test_sentinel_generated_<pr>_<index>.py` file in a disposable workspace. Before starting Docker, the host parses each file, checks undefined names with Ruff F821, and checks that every import will resolve inside the sandbox: a project module at that path from the repository root, the standard library, or pytest. Anything else (a wrong path such as `auth.claims` for `src/auth/claims.py`, a relative import, or a package installed on the host but not in the image) is rejected before Docker starts, and the error lists the correct import lines for the changed files. To allow extra packages from a custom sandbox image, add them to `SANDBOX_THIRD_PARTY_MODULES` in `sentinel/test_harness.py`. The harness deterministically adds `import pytest` when needed and imports a uniquely matched changed project symbol when the test left it undefined; all such changes appear under “Harness fixes applied” in the report. A collision with an existing file is rejected without overwriting it. Sentinel runs the project's existing head suite separately, then runs each generated test against head and base and classifies the results.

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
- The evaluations are small: five local fixtures and eight real PRs. They show the approach works on real code; they are not a statistically meaningful benchmark.
- Small local models have small context windows. Set `LLM_CONTEXT_TOKENS` to the window the model is actually served with (for Ollama, raise it with the `OLLAMA_CONTEXT_LENGTH` server setting) so prompts are trimmed to fit.
- Public PR analysis requires network access from the host to GitHub and to the configured model endpoint. The test container itself has networking disabled.
- Static analysis checks are heuristic and should not replace a security review.

## Development checks

```powershell
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
python -m pytest --cov=sentinel --cov-report=term-missing
```

Ruff enforces a 120-character line limit and a cyclomatic complexity limit of 12 per function. GitHub Actions runs Ruff (lint and format check), pytest with coverage, and builds the application and sandbox Docker images.
