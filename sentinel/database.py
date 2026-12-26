import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import DateTime, Integer, String, Text, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from sentinel.config import get_settings


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(100))
    repo: Mapped[str] = mapped_column(String(100))
    head_owner: Mapped[str] = mapped_column(String(100), default="")
    head_repo: Mapped[str] = mapped_column(String(100), default="")
    pull_number: Mapped[int] = mapped_column(Integer)
    head_sha: Mapped[str] = mapped_column(String(64))
    base_sha: Mapped[str] = mapped_column(String(64), default="")
    requirements: Mapped[str] = mapped_column(Text, default="")
    installation_id: Mapped[str] = mapped_column(String(32), default="")
    check_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="queued")
    failure_category: Mapped[str] = mapped_column(String(40), default="")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class Review(Base):
    __tablename__ = "reviews"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    patch_json: Mapped[str] = mapped_column(Text)
    used: Mapped[bool] = mapped_column(default=False)
    applied_sha: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


def _engine():
    url = get_settings().database_url
    if url.startswith("sqlite:///"):
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    return create_engine(
        url, pool_pre_ping=True, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {}
    )


engine = _engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)


def database_ready() -> bool:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def enqueue_job(
    job_id: str,
    owner: str,
    repo: str,
    number: int,
    sha: str,
    installation_id: str = "",
    *,
    head_owner: str = "",
    head_repo: str = "",
    base_sha: str = "",
    requirements: str = "",
) -> bool:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if job and job.status in {"queued", "running", "passed", "failed", "needs_review", "error"}:
            return False
        if not job:
            job = Job(
                id=job_id,
                owner=owner,
                repo=repo,
                head_owner=head_owner,
                head_repo=head_repo,
                pull_number=number,
                head_sha=sha,
                base_sha=base_sha,
                requirements=requirements,
                installation_id=installation_id,
            )
            session.add(job)
        job.status = "queued"
        job.updated_at = datetime.now(UTC)
        session.commit()
        return True


def update_job(
    job_id: str,
    status: str,
    result: dict[str, Any] | None = None,
    check_run_id: int | None = None,
    failure_category: str = "",
) -> None:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if not job:
            return
        job.status = status
        job.failure_category = failure_category
        job.updated_at = datetime.now(UTC)
        if result is not None:
            job.result_json = json.dumps(result)
        if check_run_id is not None:
            job.check_run_id = check_run_id
        session.commit()


def save_review(token: str, job_id: str, patch: dict[str, Any]) -> None:
    with SessionLocal() as session:
        session.merge(Review(token_hash=token_digest(token), job_id=job_id, patch_json=json.dumps(patch), used=False))
        session.commit()


def get_review(token: str) -> tuple[Review, dict[str, Any]] | None:
    with SessionLocal() as session:
        review = session.get(Review, token_digest(token))
        if not review or review.used:
            return None
        created_at = review.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        if created_at < datetime.now(UTC) - timedelta(days=7):
            return None
        job = session.get(Job, review.job_id)
        if not job:
            return None
        return review, {
            "owner": job.owner,
            "repo": job.repo,
            "head_owner": job.head_owner,
            "head_repo": job.head_repo,
            "number": job.pull_number,
            "sha": job.head_sha,
            "installation_id": job.installation_id,
            "patch": json.loads(review.patch_json),
            "applied_sha": review.applied_sha,
        }


def mark_review_used(token: str, applied_sha: str = "") -> None:
    with SessionLocal() as session:
        review = session.get(Review, token_digest(token))
        if review:
            review.used = True
            review.applied_sha = applied_sha
            session.commit()


def set_review_applied_sha(token: str, applied_sha: str) -> None:
    with SessionLocal() as session:
        review = session.get(Review, token_digest(token))
        if review:
            review.applied_sha = applied_sha
            session.commit()


def job_for_check(check_id: int) -> Job | None:
    with SessionLocal() as session:
        return session.scalar(select(Job).where(Job.check_run_id == check_id))


def get_job(job_id: str) -> Job | None:
    with SessionLocal() as session:
        return session.get(Job, job_id)


def get_patch_for_job(job_id: str) -> tuple[Review, dict[str, Any]] | None:
    with SessionLocal() as session:
        review = session.scalar(select(Review).where(Review.job_id == job_id).order_by(Review.created_at.desc()))
        job = session.get(Job, job_id)
        if not review or not job or review.used:
            return None
        return review, {
            "owner": job.owner,
            "repo": job.repo,
            "head_owner": job.head_owner,
            "head_repo": job.head_repo,
            "number": job.pull_number,
            "sha": job.head_sha,
            "installation_id": job.installation_id,
            "patch": json.loads(review.patch_json),
            "applied_sha": review.applied_sha,
        }
