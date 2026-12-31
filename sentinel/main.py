import hashlib
import html
import logging
import re
import secrets
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from sentinel.config import get_settings
from sentinel.database import (
    Review,
    SessionLocal,
    database_ready,
    enqueue_job,
    get_job,
    get_patch_for_job,
    get_review,
    init_db,
    job_for_check,
    save_review,
    update_job,
)
from sentinel.github import GitHubClient, GitHubError, verify_signature
from sentinel.models import CandidatePatch
from sentinel.observability import configure_tracing
from sentinel.queue import analyze_pull_request
from sentinel.sarif import findings_to_check_annotations, findings_to_sarif
from sentinel.workflow import SentinelWorkflow, report_markdown

settings = get_settings()
WEB_HOME = Path(__file__).resolve().parent.parent / "web" / "index.html"
log = logging.getLogger("swe_sentinel")


def redact_secrets(message: str) -> str:
    """Remove configured credentials and common token formats before logging errors."""
    for secret in (
        settings.github_token,
        settings.github_webhook_secret,
        settings.openai_api_key,
        settings.github_app_private_key,
    ):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+", r"\1[REDACTED]", message)
    return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "[REDACTED]", message)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    configure_tracing(settings.otel_exporter_otlp_endpoint)
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    FastAPIInstrumentor.instrument_app(app)
    HTTPXClientInstrumentor().instrument()
    yield


REVIEW_PAGE = """<!doctype html><html><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width'><title>SWE-Sentinel patch review</title>
<style>
body{{font:16px system-ui;max-width:900px;margin:3rem auto;padding:0 1rem;color:#172033}}
pre{{overflow:auto;background:#101827;color:#e7edf7;padding:1rem;border-radius:8px}}
button{{padding:.7rem 1.1rem;margin-right:.5rem;cursor:pointer}}
.accept{{background:#167d45;color:white}}.discard{{background:#eee}}
</style></head><body><h1>Review proposed patch</h1><p><b>{repo}</b></p><p>{rationale}</p>
<pre><code>{patch}</code></pre>
<form method='post'>
<button class='accept' name='decision' value='accept'>Apply verified patch to PR branch</button>
<button class='discard' name='decision' value='discard'>Discard suggestion</button>
</form>
<p>Applying creates a commit on the pull request branch. It does not merge the pull request.</p>
</body></html>"""

app = FastAPI(
    title="SWE-Sentinel",
    version="0.1.0",
    description="GitHub PR test synthesis and secure patch review",
    lifespan=lifespan,
)


@app.get("/", response_class=HTMLResponse)
def home() -> FileResponse:
    return FileResponse(WEB_HOME)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "swe-sentinel"}


@app.get("/ready")
def ready() -> JSONResponse:
    if not database_ready():
        return JSONResponse(status_code=503, content={"status": "not_ready", "database": "unavailable"})
    return JSONResponse(
        content={"status": "ready", "database": "ok", "queue": "redis" if settings.redis_url else "local-background"}
    )


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job.id,
        "repository": f"{job.owner}/{job.repo}",
        "pull_number": job.pull_number,
        "head_sha": job.head_sha,
        "status": job.status,
        "failure_category": job.failure_category,
        "check_run_id": job.check_run_id,
        "updated_at": job.updated_at.isoformat(),
    }


# pytest exit codes that mean the project's own suite did not fail: 0 = passed, 5 = no tests collected.
_SUITE_OK_EXIT_CODES = frozenset({0, 5})


def check_outcome(result: Any) -> tuple[str, str]:
    """Return the GitHub check (conclusion, title). Green requires a passing suite and regression evidence."""
    if result.status == "error":
        return "failure", "Error"
    if result.status == "needs_review":
        return "neutral", "Needs Review"
    if result.status == "passed":
        if result.existing_suite_exit_code not in _SUITE_OK_EXIT_CODES:
            return "neutral", "Existing test suite did not pass"
        if result.regression_count == 0:
            return "neutral", "No regression evidence"
        return "success", "Passed"
    # "failed" is never red: a generated test that fails on head may simply be wrong.
    category = result.failure_category
    if category == "sandbox_unavailable":
        return "neutral", "Sandbox unavailable"
    if category == "no_tests_generated":
        return "neutral", "No tests were generated"
    if result.bad_assertion_count:
        return "neutral", "Generated tests disagree with the PR"
    if result.bad_test_error_count or category == "test_code_errors":
        return "neutral", "Generated tests are broken"
    if category == "generated_tests_failed":  # no base revision, so no per-test counts
        return "neutral", "Generated tests disagree with the PR"
    return "neutral", "Analysis inconclusive"


_PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


def _run_pull_request(
    owner: str,
    repo: str,
    number: int,
    sha: str,
    base_sha: str = "",
    head_owner: str = "",
    head_repo: str = "",
    requirements: str = "",
    installation_id: str = "",
    job_id: str = "",
) -> None:
    """Analyze one PR end to end. Called from FastAPI background tasks or the Celery worker."""
    gh = GitHubClient(settings, installation_id)
    check_id = None
    try:
        if job_id:
            update_job(job_id, "running")
        if settings.enable_github_writes:
            check_id = gh.create_check(owner, repo, sha)
        if job_id:
            update_job(job_id, "running", check_run_id=check_id)
        diff = gh.get_diff(owner, repo, number)
        with (
            tempfile.TemporaryDirectory(prefix="sentinel-source-") as directory,
            tempfile.TemporaryDirectory(prefix="sentinel-base-") as base_directory,
        ):
            source, base_source = Path(directory), Path(base_directory)
            gh.download_source(head_owner or owner, head_repo or repo, sha, source)
            if base_sha:
                gh.download_source(owner, repo, base_sha, base_source)
            result = SentinelWorkflow(settings).run(
                owner,
                repo,
                number,
                sha,
                diff,
                source,
                base_dir=base_source if base_sha else None,
                requirements=requirements,
            )
        result.check_run_id = check_id
        _publish_result(gh, result, owner, repo, number, sha, check_id, job_id)
        if job_id:
            update_job(job_id, result.status, result.model_dump(mode="json"), check_id, result.failure_category)
    except Exception as exc:
        _report_analysis_error(gh, exc, owner, repo, number, check_id, job_id)


def _publish_result(
    gh: GitHubClient, result: Any, owner: str, repo: str, number: int, sha: str, check_id: int | None, job_id: str
) -> None:
    """Post the report to GitHub when writes are enabled (comment, check run, optional SARIF)."""
    if not settings.enable_github_writes:
        return
    review_url = ""
    if result.patch:
        token = secrets.token_urlsafe(32)
        if job_id:
            save_review(token, job_id, result.patch.model_dump())
        review_url = f"{settings.public_base_url.rstrip('/')}/reviews/{token}"
    gh.comment(owner, repo, number, report_markdown(result, review_url))
    conclusion, title = check_outcome(result)
    gh.finish_check(owner, repo, check_id, conclusion, title, result.summary, findings_to_check_annotations(result))
    if settings.enable_sarif_upload:
        try:
            gh.upload_sarif(owner, repo, sha, f"refs/pull/{number}/head", findings_to_sarif(result))
        except GitHubError as exc:
            log.error("SARIF upload failed for %s#%s: %s", owner + "/" + repo, number, redact_secrets(str(exc)))


def _report_analysis_error(
    gh: GitHubClient, exc: Exception, owner: str, repo: str, number: int, check_id: int | None, job_id: str
) -> None:
    summary = f"SWE-Sentinel could not finish this analysis: {exc}"
    if job_id:
        update_job(job_id, "error", {"error": summary}, check_id, "analysis_error")
    log.error("Analysis failed for %s/%s#%s: %s", owner, repo, number, redact_secrets(str(exc)))
    try:
        if settings.enable_github_writes:
            gh.finish_check(owner, repo, check_id, "failure", "Analysis error", summary)
            gh.comment(owner, repo, number, f"## SWE-Sentinel analysis error\n\n{summary}")
    except Exception:
        pass


@app.post("/webhooks/github", status_code=202)
async def github_webhook(request: Request, background: BackgroundTasks) -> dict[str, str]:
    body = await request.body()
    if not verify_signature(body, request.headers.get("X-Hub-Signature-256"), settings.github_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    event_name = request.headers.get("X-GitHub-Event")
    if event_name == "check_run":
        return await _handle_check_run(request, background)
    if event_name == "pull_request":
        return await _handle_pull_request(request, background)
    return {"status": "ignored", "reason": "unsupported event"}


async def _handle_check_run(request: Request, background: BackgroundTasks) -> dict[str, str]:
    """Reviewer buttons on the check run: re-run the analysis or apply a verified patch."""
    if not settings.enable_github_writes:
        return {"status": "ignored", "reason": "GitHub writes are disabled"}
    try:
        payload = await request.json()
        if payload.get("action") != "requested_action":
            return {"status": "ignored", "reason": "unsupported check-run action"}
        identifier = payload["requested_action"]["identifier"]
        job = job_for_check(int(payload["check_run"]["id"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Malformed check-run webhook: {exc}") from exc
    if not job:
        return {"status": "ignored", "reason": "unknown check run"}
    if identifier == "rerun_analysis":
        return _rerun_job(job, background)
    if identifier == "apply_candidate":
        return _apply_candidate(job)
    return {"status": "ignored", "reason": "unknown requested action"}


def _rerun_job(job: Any, background: BackgroundTasks) -> dict[str, str]:
    new_id = hashlib.sha256(f"{job.id}|retry|{time.time_ns()}".encode()).hexdigest()
    enqueue_job(
        new_id,
        job.owner,
        job.repo,
        job.pull_number,
        job.head_sha,
        job.installation_id,
        head_owner=job.head_owner,
        head_repo=job.head_repo,
        base_sha=job.base_sha,
        requirements=job.requirements,
    )
    _dispatch_job(
        background,
        new_id,
        job.owner,
        job.repo,
        job.pull_number,
        job.head_sha,
        job.base_sha,
        job.head_owner,
        job.head_repo,
        job.requirements,
        job.installation_id,
    )
    return {"status": "accepted", "job_id": new_id}


def _apply_candidate(job: Any) -> dict[str, str]:
    record = get_patch_for_job(job.id)
    if not record:
        return {"status": "ignored", "reason": "no unused verified patch exists"}
    _, item = record
    try:
        patch = CandidatePatch.model_validate(item["patch"])
        github = GitHubClient(settings, job.installation_id)
        commit = github.apply_verified_patch(job.owner, job.repo, job.pull_number, job.head_sha, patch.diff)
        github.submit_review(
            job.owner,
            job.repo,
            job.pull_number,
            commit,
            "Applied the verified SWE-Sentinel patch at the reviewer’s request.",
            "COMMENT",
        )
        mark_review_used_for_job(job.id, commit)
    except (GitHubError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "applied", "commit": commit}


def _parse_pull_request(payload: dict[str, Any]) -> dict[str, Any]:
    repository = payload["repository"]
    pull = payload["pull_request"]
    head_repository = pull["head"].get("repo") or repository
    description = f"Pull request title: {pull.get('title', '')}\n\nPull request description:\n{pull.get('body') or ''}"
    return {
        "owner": repository["owner"]["login"],
        "repo": repository["name"],
        "number": int(pull["number"]),
        "sha": pull["head"]["sha"],
        "base_sha": pull["base"]["sha"],
        "head_owner": head_repository["owner"]["login"],
        "head_repo": head_repository["name"],
        "requirements": description[:12_000],
        "installation_id": str(payload.get("installation", {}).get("id", "")),
    }


async def _handle_pull_request(request: Request, background: BackgroundTasks) -> dict[str, str]:
    try:
        payload = await request.json()
        action = payload.get("action")
        if action not in _PR_ACTIONS:
            return {"status": "ignored", "reason": f"unsupported pull request action: {action}"}
        pr = _parse_pull_request(payload)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Malformed pull request webhook: {exc}") from exc
    init_db()
    owner, repo, number, sha = pr["owner"], pr["repo"], pr["number"], pr["sha"]
    job_id = hashlib.sha256(f"{owner}/{repo}#{number}@{sha}".encode()).hexdigest()
    created = enqueue_job(
        job_id,
        owner,
        repo,
        number,
        sha,
        pr["installation_id"],
        head_owner=pr["head_owner"],
        head_repo=pr["head_repo"],
        base_sha=pr["base_sha"],
        requirements=pr["requirements"],
    )
    if not created:
        return {"status": "duplicate", "job_id": job_id}
    _dispatch_job(
        background,
        job_id,
        owner,
        repo,
        number,
        sha,
        pr["base_sha"],
        pr["head_owner"],
        pr["head_repo"],
        pr["requirements"],
        pr["installation_id"],
    )
    return {"status": "accepted", "repository": f"{owner}/{repo}", "pull_number": str(number), "job_id": job_id}


def _dispatch_job(
    background: BackgroundTasks,
    job_id: str,
    owner: str,
    repo: str,
    number: int,
    sha: str,
    base_sha: str,
    head_owner: str,
    head_repo: str,
    requirements: str,
    installation_id: str,
) -> None:
    if settings.redis_url:
        analyze_pull_request.delay(
            owner, repo, number, sha, base_sha, head_owner, head_repo, requirements, installation_id, job_id
        )
    else:
        background.add_task(
            _run_pull_request,
            owner,
            repo,
            number,
            sha,
            base_sha,
            head_owner,
            head_repo,
            requirements,
            installation_id,
            job_id,
        )


def mark_review_used_for_job(job_id: str, applied_sha: str = "") -> None:
    from sqlalchemy import select

    with SessionLocal() as session:
        review = session.scalar(select(Review).where(Review.job_id == job_id, Review.used.is_(False)))
        if review:
            review.used = True
            review.applied_sha = applied_sha
            session.commit()


@app.get("/reviews/{token}", response_class=HTMLResponse)
def review_page(token: str) -> str:
    if not settings.enable_github_writes:
        raise HTTPException(status_code=404, detail="GitHub review actions are disabled")
    record = get_review(token)
    if not record:
        raise HTTPException(status_code=404, detail="Review link is missing, expired, or already used")
    _, item = record
    patch = html.escape(item["patch"]["diff"][:20_000])
    rationale = html.escape(item["patch"]["rationale"])
    repo = html.escape(f"{item['owner']}/{item['repo']} #{item['number']}")
    return REVIEW_PAGE.format(repo=repo, rationale=rationale, patch=patch)


@app.post("/reviews/{token}", response_class=HTMLResponse)
async def submit_review(token: str, request: Request) -> HTMLResponse:
    if not settings.enable_github_writes:
        raise HTTPException(status_code=404, detail="GitHub review actions are disabled")
    record = get_review(token)
    if not record:
        raise HTTPException(status_code=404, detail="Review link is missing, expired, or already used")
    _, item = record
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    decision = (form.get("decision") or [None])[0]
    if decision not in {"accept", "discard"}:
        raise HTTPException(status_code=400, detail="Choose accept or discard")
    if not (settings.github_token or (settings.github_app_id and item.get("installation_id"))):
        raise HTTPException(status_code=503, detail="GitHub token is required to record this review")
    owner, repo, number, sha = item["owner"], item["repo"], item["number"], item["sha"]
    patch = CandidatePatch.model_validate(item["patch"])
    comment = (
        "Applied the SWE-Sentinel candidate patch in a new commit after human approval.\n\n"
        if decision == "accept"
        else "Discarded the SWE-Sentinel candidate patch.\n\n"
    ) + f"Rationale: {patch.rationale}\n\n```diff\n{patch.diff[:10_000]}\n```"
    try:
        github = GitHubClient(settings, item.get("installation_id", ""))
        if decision == "accept":
            commit = item.get("applied_sha") or github.apply_verified_patch(owner, repo, number, sha, patch.diff)
            from sentinel.database import set_review_applied_sha

            set_review_applied_sha(token, commit)
        else:
            commit = sha
        github.submit_review(owner, repo, number, commit, comment, "COMMENT")
    except GitHubError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    from sentinel.database import mark_review_used

    mark_review_used(token, commit if decision == "accept" else "")
    return HTMLResponse(
        f"<h1>Decision recorded</h1><p>{html.escape(decision.title())} suggestion for "
        f"{html.escape(owner + '/' + repo)} #{number}.</p>"
    )
