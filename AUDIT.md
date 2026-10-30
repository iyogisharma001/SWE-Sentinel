# SWE-Sentinel claim audit

This audit records the statements in `README.md` and `web/index.html` at Phase 0 (commit `6b4e529`) and compares them with the implementation at that point. “Implemented” means code exists; it does not imply that the behavior was exercised in this audit. Phase 7 rewrote the README and changed static landing-page copy based on these findings.

## README claims

| Claim | Implementation | Finding |
| --- | --- | --- |
| Pull requests are parsed with Tree-sitter; Python, JavaScript, and TypeScript declarations, signatures, and caller edges are extracted. | `sentinel/analysis.py` parses supported source files and creates analysis context; `sentinel/workflow.py` supplies it to the agents. | Implemented for supported syntax; this is not a complete program-wide code property graph. |
| A bounded LangGraph workflow uses analyst and test-synthesizer nodes. | `sentinel/agents.py`, `sentinel/workflow.py` | Implemented. |
| Generated tests run in a network-disabled Docker sandbox. | `sentinel/sandbox.py`, `DockerSandbox.run`, `network_disabled=True` | Implemented in the Docker create configuration. |
| The sandbox drops capabilities, enables `no-new-privileges`, runs as a non-root user, and applies CPU, memory, PID, and time limits. | `sentinel/sandbox.py`: `cap_drop`, `security_opt`, `exec_run(user="10001:10001")`, `nano_cpus`, `mem_limit`, `pids_limit`; container lifetime is bounded by the configured sleep. | Implemented in configuration; timeout behavior has not yet been verified under a deliberately hung test. |
| The container root filesystem is read-only for local bind mode. | `sentinel/sandbox.py`: `read_only` is true only for `SANDBOX_SOURCE_MODE=bind`; `/tmp` is a writable tmpfs and `/workspace` is a writable bind mount. | Implemented for bind mode. Compose archive mode uses a writable container overlay. |
| A candidate patch is retried up to three times and does not merge automatically. | `sentinel/workflow.py` caps `max_repair_attempts` at 3. `sentinel/main.py` applies a patch only after a reviewer uses an explicit Check Run action or accepts a review page; `sentinel/github.py` creates a branch commit, not a merge. | Retry cap and no automatic merge are implemented. However, default webhook processing currently creates Check Runs and comments, so default GitHub behavior is not read-only. |
| Webhooks are verified with a GitHub HMAC signature. | `sentinel/main.py` calls `verify_signature`; `sentinel/github.py` uses HMAC-SHA256 and `hmac.compare_digest`. | Implemented when a configured secret is present. |
| Webhook jobs are deduplicated and persisted; SQLite/background tasks work locally and Celery/Redis is optional. | `sentinel/main.py` and `sentinel/database.py`; `sentinel/queue.py` | Implemented. |
| Reports include model/token/cost/duration, failure, image, base/head evidence; SARIF can be uploaded. | `sentinel/models.py`, `sentinel/workflow.py`, `sentinel/sarif.py`, `sentinel/main.py` | Implemented in report data path; SARIF upload is gated by configuration. Metrics and quality are not yet independently validated. |
| Evaluation cases report head pass, base failure, regression detection, latency, tokens, estimated cost, and failure category. | `sentinel/evaluate.py`, `evals/cases.json` | Implemented as a harness; the requested five local fixture cases and per-test REGRESSION/CONTROL/BAD classification are NOT IMPLEMENTED yet. |
| Tests are generated and compared on both base and head; passing-on-both tests are not regression evidence. | `sentinel/workflow.py` runs the generated set on head and then base. `sentinel/evaluate.py` computes case-level outcomes. | Partial: there is no per-generated-test classification/report, and generated test placement can collide with an existing test file. |
| Install with the documented commands, run the dashboard, Docker Compose, and Jaeger setup. | `pyproject.toml`, `Dockerfile`, `docker-compose.yml`, `sentinel/main.py`, `web/index.html` | Configuration/code exists; each documented deployment path has not been run as part of this audit. |
| Local development uses SQLite and FastAPI background tasks; Compose runs API, worker, PostgreSQL, and Redis; optional Jaeger receives OTLP traces. | `sentinel/config.py`, `sentinel/main.py`, `sentinel/database.py`, `sentinel/queue.py`, `sentinel/observability.py`, `docker-compose.yml` | Configuration and code paths exist. The Compose/Jaeger deployment was not exercised during the audit. |
| The Docker socket host should be private and Docker socket access restricted. | `docker-compose.yml` mounts `/var/run/docker.sock`; no host firewall or socket authorization policy is enforced by Sentinel. | Operational guidance only; host isolation is NOT IMPLEMENTED by this repository. |
| GitHub App permissions enable source reads, Checks, PR/issue comments, and optional branch patch commits. | `sentinel/github.py` implements archive/diff GETs, Check Run APIs, issue comments, SARIF upload, and `apply_verified_patch`. | API methods exist. GitHub permission grants are configured outside the code and are not verified by Sentinel. |
| Installation tokens are short-lived; fine-grained tokens are supported for local development. | `sentinel/github.py`, `GitHubClient._installation_token`, and `GitHubClient.__init__` | Implemented in code; live token permissions/expiry were not verified. |
| PR webhook actions `opened`, `synchronize`, `reopened`, and `ready_for_review` start analysis. | `sentinel/main.py`, `github_webhook` | Implemented. Other pull-request actions are ignored. |
| Check Run actions allow rerun and applying a verified patch; apply checks the analyzed head is still current. | `sentinel/github.py` creates the actions; `sentinel/main.py` handles requested actions; `sentinel/github.py`, `apply_verified_patch`, checks the expected SHA. | Implemented, but live Check Run interaction was not exercised. |
| Health, readiness, docs, and dashboard are available at the documented paths. | `sentinel/main.py`, routes `/`, `/health`, `/ready`, and FastAPI-generated `/docs` | Routes are implemented; availability depends on starting the service and database. |
| OpenTelemetry traces can be sent to `OTEL_EXPORTER_OTLP_ENDPOINT`. | `sentinel/observability.py`, `sentinel/main.py`, `docker-compose.yml` | Implemented when configured; no trace collector was used during this audit. |
| Model pricing JSON provides estimated cost per million tokens. | `sentinel/agents.py` reads `MODEL_PRICING_PER_MILLION`; `sentinel/config.py` defines the setting. | Implemented as an estimate when a model rate is supplied, not a billed-cost measurement. |
| CI runs lint, tests, and builds both Docker images. | `.github/workflows/ci.yml` | Workflow configuration exists; current green status is not asserted by this audit. |
| Target project dependencies are not installed dynamically in the sandbox. | `sentinel/sandbox.py` copies the source and runs preselected Python/Jest commands; it does not install target dependencies. | Implemented. |

## Landing page (`web/index.html`) claims

| Claim | Implementation | Finding |
| --- | --- | --- |
| “Reads the diff, maps the code paths, writes regression tests, then runs them in a locked-down sandbox.” | `sentinel/github.py`, `sentinel/analysis.py`, `sentinel/agents.py`, `sentinel/sandbox.py` | Diff reading, supported-language parsing, test synthesis, and sandbox execution exist. Tests are not yet classified individually as regressions, and “locked-down” should be read as the listed Docker settings rather than a hardened VM boundary. |
| “Every suggested fix is verified before a human sees it.” | `sentinel/workflow.py` verifies a patch by rerunning synthesized tests before setting `needs_review`. | Implemented for this limited test evidence; it is not a proof of correctness. |
| “Verify GitHub signature and fetch exact head diff.” | `sentinel/main.py`, `sentinel/github.py` | Implemented. |
| “Tree-sitter extracts changed symbols, signatures and callers.” | `sentinel/analysis.py` | Implemented for supported languages and parser coverage. |
| “LangGraph analysts return findings and focused regression tests.” | `sentinel/agents.py`, `sentinel/workflow.py` | Analysis and synthesis exist, but focus/regression quality is NOT IMPLEMENTED as a deterministic guarantee. |
| “Run with no network and strict resource limits; retry at most 3×.” | `sentinel/sandbox.py`, `sentinel/workflow.py` | Network and resource settings and a repair-attempt cap exist. Timeout and retry behavior need adversarial tests; there is no runtime verification yet. |
| “Publish check, logs and a verified patch for a deliberate decision.” | `sentinel/main.py`, `sentinel/workflow.py`, `sentinel/github.py` | Current webhook flow publishes comments/checks automatically; patch application requires a reviewer action. This conflicts with the requested default-read-only policy. |
| “Accepting creates a commit on the PR branch. Sentinel never merges the pull request.” | `sentinel/main.py`, `sentinel/github.py` | The review page/action applies a commit after human approval; no merge API exists. |
| The landing page demo/report visuals represent actual analysis output. | `web/index.html` | NOT IMPLEMENTED as live data: displayed content is static HTML/demo content. |

## `python -m sentinel.analyze_pr` flow

1. Parse `--repo owner/name`, `--pr number`, and optional `--output-dir`; reject a malformed repository identifier.
2. Load application settings. Require a configured model API key, then create a copy of settings with GitHub token and GitHub App credentials cleared.
3. Construct `GitHubClient` with those read-only settings. Fetch the public PR metadata, resolve its head repository and exact head/base SHAs, and fetch the diff through unauthenticated GitHub GET requests.
4. Download the head source archive and base source archive into separate temporary directories. Build bounded requirements context from the PR title and description.
5. Run `SentinelWorkflow` with the diff, head checkout, base checkout, repository/PR metadata, and requirements context. The workflow analyzes the code, asks the agents to synthesize tests, executes them in Docker, may propose/apply a patch only inside the temporary head checkout, and tests against base for comparison.
6. Create the selected output directory (default: `.sentinel-work/reports`) and write one JSON report and one Markdown report named from owner, repository, PR number, and abbreviated head SHA.
7. Print the two report paths and a read-only completion message. This CLI does not call GitHub comment, Check Run, review, patch, or merge endpoints.

The analysis itself has network access to GitHub and the configured model endpoint; only the sandbox test container is configured with its network disabled.
