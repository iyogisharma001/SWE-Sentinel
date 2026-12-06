import hashlib
import html
import json
import logging
import re
import secrets
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import parse_qs

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from sentinel.analyze_pr import analyze_public_pr, parse_github_pr_url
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
    for secret in (settings.github_token, settings.github_webhook_secret, settings.openai_api_key,
                   settings.github_app_private_key):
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


app = FastAPI(title="SWE-Sentinel", version="0.1.0", description="GitHub PR test synthesis and secure patch review",
              lifespan=lifespan)


class AnalyzeRequest(BaseModel):
    pr_url: str


_analysis_jobs: dict[str, dict[str, Any]] = {}
_analysis_jobs_lock = Lock()
_analysis_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sentinel-readonly-analysis")


def _update_analysis_job(job_id: str, **updates: Any) -> None:
    with _analysis_jobs_lock:
        job = _analysis_jobs.get(job_id)
        if job is None:
            return
        job.update(updates)
        if updates.get("stage"):
            job["progress"].append(updates["stage"])


def _analysis_error_message(exc: Exception) -> str:
    message = redact_secrets(str(exc))
    lowered = message.lower()
    if "429" in lowered or "rate limit" in lowered or "api rate limit exceeded" in lowered:
        return f"GitHub rate limit reached. Try again later. Details: {message}"
    if "docker" in lowered or "sandbox" in lowered or "container" in lowered:
        return f"Docker verification failed. Check that Docker Desktop is running and the sandbox image is available. Details: {message}"
    return message or exc.__class__.__name__


def _run_read_only_analysis(job_id: str, owner: str, repo: str, number: int, pr_url: str) -> None:
    _update_analysis_job(job_id, status="running", stage="Starting read-only analysis")
    try:
        json_path, _ = analyze_public_pr(
            owner, repo, number,
            progress_callback=lambda stage: _update_analysis_job(job_id, status="running", stage=stage),
        )
        report = json.loads(json_path.read_text(encoding="utf-8"))
        _update_analysis_job(job_id, status="completed", stage="Analysis completed", pr_url=pr_url, report=report)
    except Exception as exc:
        _update_analysis_job(job_id, status="failed", stage="Analysis failed", error=_analysis_error_message(exc))


@app.post("/api/analyze", status_code=202)
def start_read_only_analysis(payload: AnalyzeRequest) -> dict[str, str]:
    try:
        owner, repo, number = parse_github_pr_url(payload.pr_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    job_id = uuid.uuid4().hex
    with _analysis_jobs_lock:
        _analysis_jobs[job_id] = {
            "job_id": job_id,
            "pr_url": payload.pr_url.strip(),
            "status": "queued",
            "stage": "Queued for analysis",
            "progress": ["Queued for analysis"],
            "report": None,
            "error": None,
        }
    _analysis_executor.submit(_run_read_only_analysis, job_id, owner, repo, number, payload.pr_url.strip())
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/analyze/{job_id}")
def read_only_analysis_status(job_id: str) -> dict[str, Any]:
    with _analysis_jobs_lock:
        job = _analysis_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Analysis job not found")
        return {**job, "progress": list(job["progress"])}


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
    return JSONResponse(content={"status": "ready", "database": "ok", "queue": "redis" if settings.redis_url else "local-background"})


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job_id": job.id, "repository": f"{job.owner}/{job.repo}", "pull_number": job.pull_number,
            "head_sha": job.head_sha, "status": job.status, "failure_category": job.failure_category,
            "check_run_id": job.check_run_id, "updated_at": job.updated_at.isoformat()}


def _run_pull_request(owner: str, repo: str, number: int, sha: str, base_sha: str = "",
                      head_owner: str = "", head_repo: str = "", requirements: str = "",
                      installation_id: str = "", job_id: str = "") -> None:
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
        head_owner, head_repo = head_owner or owner, head_repo or repo
        with tempfile.TemporaryDirectory(prefix="sentinel-source-") as directory, tempfile.TemporaryDirectory(prefix="sentinel-base-") as base_directory:
            source, base_source = Path(directory), Path(base_directory)
            gh.download_source(head_owner, head_repo, sha, source)
            if base_sha:
                gh.download_source(owner, repo, base_sha, base_source)
            result = SentinelWorkflow(settings).run(owner, repo, number, sha, diff, source,
                                                   base_dir=base_source if base_sha else None, requirements=requirements)
            result.check_run_id = check_id
            review_url = ""
            if result.patch and settings.enable_github_writes:
                token = secrets.token_urlsafe(32)
                if job_id:
                    save_review(token, job_id, result.patch.model_dump())
                review_url = f"{settings.public_base_url.rstrip('/')}/reviews/{token}"
            body = report_markdown(result, review_url)
            if settings.enable_github_writes:
                gh.comment(owner, repo, number, body)
                conclusion = {"passed": "success", "failed": "failure", "needs_review": "neutral", "error": "failure"}[result.status]
                gh.finish_check(owner, repo, check_id, conclusion, result.status.replace("_", " ").title(), result.summary,
                                findings_to_check_annotations(result))
            if settings.enable_github_writes and settings.enable_sarif_upload:
                try:
                    gh.upload_sarif(owner, repo, sha, f"refs/pull/{number}/head", findings_to_sarif(result))
                except GitHubError as exc:
                    log.error("SARIF upload failed for %s#%s: %s", owner + "/" + repo, number, redact_secrets(str(exc)))
            if job_id:
                update_job(job_id, result.status, result.model_dump(mode="json"), check_id, result.failure_category)
    except Exception as exc:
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
    signature = request.headers.get("X-Hub-Signature-256")
    if not verify_signature(body, signature, settings.github_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    event_name = request.headers.get("X-GitHub-Event")
    if event_name == "check_run":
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
            new_id = hashlib.sha256(f"{job.id}|retry|{time.time_ns()}".encode()).hexdigest()
            enqueue_job(new_id, job.owner, job.repo, job.pull_number, job.head_sha, job.installation_id,
                        head_owner=job.head_owner, head_repo=job.head_repo, base_sha=job.base_sha, requirements=job.requirements)
            _dispatch_job(background, new_id, job.owner, job.repo, job.pull_number, job.head_sha, job.base_sha,
                          job.head_owner, job.head_repo, job.requirements, job.installation_id)
            return {"status": "accepted", "job_id": new_id}
        if identifier == "apply_candidate":
            record = get_patch_for_job(job.id)
            if not record:
                return {"status": "ignored", "reason": "no unused verified patch exists"}
            _, item = record
            try:
                patch = CandidatePatch.model_validate(item["patch"])
                github = GitHubClient(settings, job.installation_id)
                commit = github.apply_verified_patch(job.owner, job.repo, job.pull_number, job.head_sha, patch.diff)
                github.submit_review(job.owner, job.repo, job.pull_number, commit,
                                     "Applied the verified SWE-Sentinel patch at the reviewer’s request.", "COMMENT")
                mark_review_used_for_job(job.id, commit)
            except (GitHubError, ValueError) as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {"status": "applied", "commit": commit}
        return {"status": "ignored", "reason": "unknown requested action"}
    if event_name != "pull_request":
        return {"status": "ignored", "reason": "unsupported event"}
    try:
        payload = await request.json()
        action = payload.get("action")
        if action not in {"opened", "synchronize", "reopened", "ready_for_review"}:
            return {"status": "ignored", "reason": f"unsupported pull request action: {action}"}
        repository = payload["repository"]
        pull = payload["pull_request"]
        owner, repo = repository["owner"]["login"], repository["name"]
        number, sha = int(pull["number"]), pull["head"]["sha"]
        base_sha = pull["base"]["sha"]
        head_repository = pull["head"].get("repo") or repository
        head_owner, head_repo = head_repository["owner"]["login"], head_repository["name"]
        requirements = f"Pull request title: {pull.get('title', '')}\n\nPull request description:\n{pull.get('body') or ''}"[:12_000]
        installation_id = str(payload.get("installation", {}).get("id", ""))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Malformed pull request webhook: {exc}") from exc
    init_db()
    job_id = hashlib.sha256(f"{owner}/{repo}#{number}@{sha}".encode()).hexdigest()
    created = enqueue_job(job_id, owner, repo, number, sha, installation_id, head_owner=head_owner, head_repo=head_repo,
                         base_sha=base_sha, requirements=requirements)
    if not created:
        return {"status": "duplicate", "job_id": job_id}
    _dispatch_job(background, job_id, owner, repo, number, sha, base_sha, head_owner, head_repo, requirements, installation_id)
    return {"status": "accepted", "repository": f"{owner}/{repo}", "pull_number": str(number), "job_id": job_id}


def _dispatch_job(background: BackgroundTasks, job_id: str, owner: str, repo: str, number: int, sha: str,
                  base_sha: str, head_owner: str, head_repo: str, requirements: str, installation_id: str) -> None:
    if settings.redis_url:
        analyze_pull_request.delay(owner, repo, number, sha, base_sha, head_owner, head_repo, requirements, installation_id, job_id)
    else:
        background.add_task(_run_pull_request, owner, repo, number, sha, base_sha, head_owner, head_repo, requirements, installation_id, job_id)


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
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'><title>SWE-Sentinel patch review</title><style>body{{font:16px system-ui;max-width:900px;margin:3rem auto;padding:0 1rem;color:#172033}}pre{{overflow:auto;background:#101827;color:#e7edf7;padding:1rem;border-radius:8px}}button{{padding:.7rem 1.1rem;margin-right:.5rem;cursor:pointer}}.accept{{background:#167d45;color:white}}.discard{{background:#eee}}</style></head><body><h1>Review proposed patch</h1><p><b>{repo}</b></p><p>{rationale}</p><pre><code>{patch}</code></pre><form method='post'><button class='accept' name='decision' value='accept'>Apply verified patch to PR branch</button><button class='discard' name='decision' value='discard'>Discard suggestion</button></form><p>Applying creates a commit on the pull request branch. It does not merge the pull request.</p></body></html>"""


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
    comment = ("Applied the SWE-Sentinel candidate patch in a new commit after human approval.\n\n" if decision == "accept" else "Discarded the SWE-Sentinel candidate patch.\n\n") + f"Rationale: {patch.rationale}\n\n```diff\n{patch.diff[:10_000]}\n```"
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
    return HTMLResponse(f"<h1>Decision recorded</h1><p>{html.escape(decision.title())} suggestion for {html.escape(owner + '/' + repo)} #{number}.</p>")

