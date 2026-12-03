from celery import Celery

from sentinel.config import get_settings

settings = get_settings()
celery_app = Celery(
    "swe_sentinel", broker=settings.redis_url or "memory://", backend=settings.redis_url or "cache+memory://"
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    task_reject_on_worker_lost=True,
)


@celery_app.task(
    name="sentinel.analyze_pull_request", autoretry_for=(ConnectionError,), retry_backoff=True, max_retries=3
)
def analyze_pull_request(
    owner: str,
    repo: str,
    number: int,
    sha: str,
    base_sha: str,
    head_owner: str,
    head_repo: str,
    requirements: str,
    installation_id: str,
    job_id: str,
) -> None:
    from sentinel.database import get_job
    from sentinel.main import _run_pull_request

    _run_pull_request(owner, repo, number, sha, base_sha, head_owner, head_repo, requirements, installation_id, job_id)
    job = get_job(job_id)
    if job and job.status == "error":
        raise RuntimeError(f"SWE-Sentinel job {job_id} failed; see persisted failure category {job.failure_category}")
