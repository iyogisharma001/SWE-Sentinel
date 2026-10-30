# SWE-Sentinel

SWE-Sentinel is a GitHub pull-request test synthesizer and verified patch assistant. It inspects a pull request with Tree-sitter, asks a bounded LangGraph workflow for security findings and regression tests, executes generated tests in a network-disabled Docker sandbox, compares results against the PR base revision, and reports evidence through GitHub Checks, comments, and SARIF. A reviewer can apply a passing patch to the PR branch; Sentinel never merges the pull request.

## Run locally

Requirements: Python 3.11+, Docker Desktop/Engine with Linux containers, and a GitHub App or token for private source and PR reporting. LLM access is optional for local smoke behavior; model evaluation requires an OpenAI-compatible endpoint.

1. Copy `.env.example` to `.env` and set a random webhook secret. For local service-only mode, keep `DATABASE_URL` and `REDIS_URL` commented out; SQLite and FastAPI background tasks are used.
2. Build the test image, install the app, and start it:

   ```powershell
   docker build -t swe-sentinel-sandbox:latest -f Dockerfile .
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   python -m pip install -e ".[dev]"
   python -m sentinel
   ```

   Open `http://localhost:8000`. The dashboard identifies itself as a preview until the API is running. `/health`, `/ready`, and `/docs` expose service status and API documentation.

### Durable deployment with Docker Compose

Set `GITHUB_WEBHOOK_SECRET`, `DB_PASSWORD`, and GitHub credentials in `.env`. Build the sandbox and start the API, worker, PostgreSQL, and Redis:

```sh
docker compose --profile build-sandbox build sandbox-image
docker compose up --build -d sentinel worker db redis
```

The API and worker share the Docker socket to start isolated test containers. Keep the service host private and restrict Docker socket access. To view traces locally, set `OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318/v1/traces` in `.env`, then run `docker compose --profile observability up --build -d sentinel worker db redis jaeger`; open `http://localhost:16686` for Jaeger.

## Configure GitHub

For installation-scoped credentials, create a GitHub App with **Contents: read** for source retrieval, **Checks: read and write**, **Pull requests: read and write**, and **Issues: write** for PR comments. Grant **Contents: write** only if reviewers should be able to apply a verified patch to a PR branch. Subscribe to **Pull requests** and **Check runs** webhooks, point them to `https://<host>/webhooks/github`, and use the same secret as `GITHUB_WEBHOOK_SECRET`. Set `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `PUBLIC_BASE_URL`, and install the app on the target repositories. The webhook installation ID is used to mint short-lived installation tokens. A fine-grained `GITHUB_TOKEN` is supported for local development; GitHub App credentials are required for interactive Check buttons.

`opened`, `synchronize`, `reopened`, and `ready_for_review` start an analysis. Completed Check Runs expose **Run again** and **Apply verified patch** actions. Applying a patch creates a commit on the current PR head only when the analyzed head SHA still matches.

## Evaluation

`evals/cases.json` contains small base/head pairs with explicit behavior requirements. The harness generates tests for each case, runs the same tests against both revisions, and records whether the head passes while the base fails. It reports head pass rate, base failure rate, regression detection rate, latency, token counts, configured estimated cost, and a failure category. Results are written to JSON and CSV under `evals/results/` (ignored by Git).

Build the sandbox image first, then configure `OPENAI_API_KEY` (and optionally `OPENAI_BASE_URL`) and run:

```sh
python -m sentinel.evaluate --models gpt-4o-mini,gpt-4.1-mini
```

Use the same endpoint and evaluation cases when comparing models. To compare hosted and local providers, repeat the command with each endpoint configuration and preserve the result files. Cost estimates are only populated when `MODEL_PRICING_PER_MILLION` contains explicit rates, for example `{"gpt-4o-mini":[0.15,0.6]}` where the values are input and output USD per million tokens. Re-run the harness after prompt or model changes and report measured results rather than assumed improvements.

## What runs for each pull request

1. Verify the GitHub webhook HMAC and deduplicate by repository, PR, and head SHA.
2. Persist a job, then send it to Celery/Redis. Local development can use SQLite and background tasks.
3. Fetch the head and base archives plus the diff. Parse changed Python, JavaScript, and TypeScript files for declarations, signatures, and caller-to-callee edges.
4. Run LangGraph analyst and test-synthesizer nodes. The LLM receives PR title/description as untrusted requirements context and returns structured tool-call artifacts.
5. Execute generated tests in a disposable container with network disabled, a read-only root filesystem, dropped capabilities, `no-new-privileges`, non-root execution, CPU/memory/process/time limits, and an optional `SANDBOX_RUNTIME=runsc` gVisor runtime.
6. If head tests fail, request/apply a candidate patch only in the disposable checkout and retry up to three times. If the tests pass, run them on the original base revision to measure whether they distinguish the change.
7. Store model, token, cost estimate, duration, failure category, image ID, test output, and base/head comparison. Publish a Check Run with line annotations, a PR comment, and optional SARIF. Review links and job state survive process restarts in the database.

## Configuration

| Variable | Purpose |
| --- | --- |
| `GITHUB_WEBHOOK_SECRET` | Required HMAC-SHA256 webhook secret |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` | GitHub App JWT credentials; installation tokens are cached briefly in memory |
| `GITHUB_TOKEN` | Optional fine-grained token for local development |
| `PUBLIC_BASE_URL` | Public HTTPS URL for reviewer links |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `LLM_MODEL` | OpenAI-compatible model configuration |
| `MODEL_PRICING_PER_MILLION` | JSON mapping model IDs to `[input, output]` USD rates |
| `DATABASE_URL` | SQLAlchemy URL; local default is SQLite, Compose uses PostgreSQL |
| `REDIS_URL` | Enables the durable Celery worker queue when set |
| `SANDBOX_IMAGE`, `SANDBOX_RUNTIME` | Test image and optional Docker runtime such as `runsc` |
| `SANDBOX_TIMEOUT_SECONDS`, `MAX_REPAIR_ATTEMPTS` | Execution time and repair limit (capped at three) |
| `ENABLE_SARIF_UPLOAD` | Upload SARIF findings to GitHub code scanning when enabled and permitted |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Optional OTLP/HTTP trace endpoint |

## Development and CI

```sh
python -m pip install -e ".[dev]"
ruff check sentinel tests
pytest --cov=sentinel --cov-report=term-missing
```

GitHub Actions runs lint, tests, and builds both Docker images on pushes and pull requests. The test suite covers webhook signatures, AST/call-graph extraction, SARIF/Check annotations, and evaluation metric calculation.

The local fallback test generator is intentionally conservative. The evaluation harness and report expose when a generated test passes on both base and head; such a test is not counted as demonstrating regression detection. Target-project dependencies are not installed dynamically inside the sandbox. Extend and pin the sandbox image for additional languages and approved dependency sets.
