import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from sentinel import database


@pytest.fixture
def isolated_database(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    database.init_db()
    yield engine
    engine.dispose()


def test_job_lifecycle_is_idempotent_and_persists_result(isolated_database):
    assert database.database_ready()
    assert database.enqueue_job("job-1", "org", "repo", 7, "head", base_sha="base", requirements="pytest")
    assert not database.enqueue_job("job-1", "org", "repo", 7, "head")

    database.update_job("job-1", "running", check_run_id=123)
    database.update_job("job-1", "failed", {"summary": "missing dependency"}, failure_category="sandbox")
    job = database.get_job("job-1")

    assert job is not None
    assert job.status == "failed"
    assert job.failure_category == "sandbox"
    assert job.check_run_id == 123
    assert json.loads(job.result_json) == {"summary": "missing dependency"}
    assert database.job_for_check(123).id == "job-1"
    assert database.job_for_check(999) is None
    database.update_job("missing", "failed")


def test_review_is_hashed_expires_and_can_only_be_used_once(isolated_database):
    database.enqueue_job("job-review", "org", "repo", 3, "sha", installation_id="42")
    patch = {"path": "src/app.py", "diff": "diff --git", "rationale": "fix"}
    database.save_review("secret-review-token", "job-review", patch)

    saved = database.get_review("secret-review-token")
    assert saved is not None
    review, details = saved
    assert review.token_hash == database.token_digest("secret-review-token")
    assert review.token_hash != "secret-review-token"
    assert details["owner"] == "org" and details["repo"] == "repo"
    assert details["installation_id"] == "42"
    assert details["patch"] == patch
    assert database.get_patch_for_job("job-review")[1]["patch"] == patch
    assert database.get_review("unknown-token") is None

    database.set_review_applied_sha("secret-review-token", "applied-sha")
    assert database.get_review("secret-review-token")[1]["applied_sha"] == "applied-sha"
    database.mark_review_used("secret-review-token", "applied-sha")
    assert database.get_review("secret-review-token") is None
    assert database.get_patch_for_job("job-review") is None


def test_review_lookup_rejects_expired_or_orphaned_entries(isolated_database):
    database.enqueue_job("job-expired", "org", "repo", 4, "sha")
    database.save_review("expired-token", "job-expired", {"diff": "expired"})
    with database.SessionLocal() as session:
        review = session.get(database.Review, database.token_digest("expired-token"))
        review.created_at = datetime.now(UTC) - timedelta(days=8)
        session.commit()
    assert database.get_review("expired-token") is None

    database.save_review("orphan-token", "missing-job", {"diff": "orphan"})
    assert database.get_review("orphan-token") is None
    assert database.get_patch_for_job("missing-job") is None


def test_job_with_nonterminal_status_can_be_requeued(isolated_database):
    database.enqueue_job("job-retry", "org", "repo", 5, "sha")
    database.update_job("job-retry", "cancelled")

    assert database.enqueue_job("job-retry", "org", "repo", 5, "new-sha", base_sha="new-base")
    assert database.get_job("job-retry").status == "queued"


def test_database_ready_returns_false_when_connection_fails(monkeypatch):
    class BrokenEngine:
        def connect(self):
            raise RuntimeError("database offline")

    monkeypatch.setattr(database, "engine", BrokenEngine())
    assert database.database_ready() is False
