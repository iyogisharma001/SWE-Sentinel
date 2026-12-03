import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from sentinel import main
from sentinel.database import enqueue_job, get_job, init_db
from sentinel.models import AnalysisResult, CandidatePatch

SECRET = "api-test-secret"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main.settings, "github_webhook_secret", SECRET)
    with TestClient(main.app) as test_client:
        yield test_client


def _post(client, event: str, payload: dict):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/github", content=body, headers={"X-Hub-Signature-256": signature, "X-GitHub-Event": event}
    )


def _pull_request_event(sha: str, action: str = "opened") -> dict:
    return {
        "action": action,
        "repository": {"name": "repo", "owner": {"login": "org"}},
        "pull_request": {
            "number": 9,
            "title": "Fix subject",
            "body": "Reject empty subjects",
            "head": {"sha": sha, "repo": {"name": "repo-fork", "owner": {"login": "contributor"}}},
            "base": {"sha": "base-sha"},
        },
        "installation": {"id": 77},
    }


def test_health_and_readiness(client):
    assert client.get("/health").json() == {"status": "ok", "service": "swe-sentinel"}
    ready = client.get("/ready").json()
    assert ready["status"] == "ready" and ready["database"] == "ok"


def test_pull_request_webhook_enqueues_once_and_exposes_job_status(client, monkeypatch):
    dispatched = []
    monkeypatch.setattr(main, "_dispatch_job", lambda background, *args: dispatched.append(args))
    sha = uuid.uuid4().hex

    first = _post(client, "pull_request", _pull_request_event(sha))
    duplicate = _post(client, "pull_request", _pull_request_event(sha, action="synchronize"))

    assert first.status_code == 202 and first.json()["status"] == "accepted"
    assert duplicate.json() == {"status": "duplicate", "job_id": first.json()["job_id"]}
    assert len(dispatched) == 1
    job_id, owner, repo, number, head_sha, base_sha, head_owner, head_repo, requirements, installation = dispatched[0]
    assert (owner, repo, number, head_sha, base_sha) == ("org", "repo", 9, sha, "base-sha")
    assert (head_owner, head_repo, installation) == ("contributor", "repo-fork", "77")
    assert requirements.startswith("Pull request title: Fix subject")

    status = client.get(f"/jobs/{job_id}").json()
    assert status["status"] == "queued" and status["repository"] == "org/repo"
    assert client.get("/jobs/does-not-exist").status_code == 404


def test_pull_request_webhook_ignores_unsupported_actions_and_rejects_malformed_payloads(client):
    closed = _post(client, "pull_request", _pull_request_event("sha", action="closed"))
    assert closed.json()["status"] == "ignored"

    malformed = _post(client, "pull_request", {"action": "opened", "repository": {}})
    assert malformed.status_code == 400


class FakeGitHub:
    calls: list[tuple] = []

    def __init__(self, settings, installation_id=""):
        pass

    def create_check(self, owner, repo, sha):
        self.calls.append(("create_check", sha))
        return 555

    def get_diff(self, owner, repo, number):
        return "diff --git a/app.py b/app.py\n+++ b/app.py\n"

    def download_source(self, owner, repo, sha, destination):
        self.calls.append(("download", f"{owner}/{repo}", sha))

    def comment(self, owner, repo, number, body):
        self.calls.append(("comment", body))

    def finish_check(self, owner, repo, check_id, conclusion, title, summary, annotations=None):
        self.calls.append(("finish_check", check_id, conclusion, title))

    def upload_sarif(self, *args):
        self.calls.append(("upload_sarif",))


def _new_job(sha: str) -> str:
    init_db()
    job_id = hashlib.sha256(sha.encode()).hexdigest()
    enqueue_job(job_id, "org", "repo", 9, sha, "")
    return job_id


def test_analysis_with_github_writes_posts_report_check_and_review_link(monkeypatch):
    FakeGitHub.calls = []
    patch = CandidatePatch(path="app.py", diff="--- a/app.py\n+++ b/app.py\n", rationale="fix")

    class Workflow:
        def __init__(self, settings):
            pass

        def run(self, owner, repo, number, sha, diff, source, *, base_dir=None, requirements=""):
            assert base_dir is not None
            return AnalysisResult(
                status="needs_review", repository="org/repo", pull_number=9, summary="1 REGRESSION", patch=patch
            )

    monkeypatch.setattr(main, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(main, "SentinelWorkflow", Workflow)
    monkeypatch.setattr(main.settings, "enable_github_writes", True)
    monkeypatch.setattr(main.settings, "enable_sarif_upload", False)
    monkeypatch.setattr(main.settings, "public_base_url", "https://sentinel.example.test/")
    sha = uuid.uuid4().hex
    job_id = _new_job(sha)

    main._run_pull_request("org", "repo", 9, sha, base_sha="base", head_owner="fork", head_repo="r", job_id=job_id)

    names = [call[0] for call in FakeGitHub.calls]
    assert names == ["create_check", "download", "download", "comment", "finish_check"]
    assert FakeGitHub.calls[1] == ("download", "fork/r", sha)
    assert "https://sentinel.example.test/reviews/" in FakeGitHub.calls[3][1]
    assert FakeGitHub.calls[4] == ("finish_check", 555, "neutral", "Needs Review")
    job = get_job(job_id)
    assert job.status == "needs_review" and job.check_run_id == 555


def test_analysis_error_is_recorded_and_reported(monkeypatch):
    FakeGitHub.calls = []

    class Workflow:
        def __init__(self, settings):
            pass

        def run(self, *args, **kwargs):
            raise RuntimeError("model endpoint unreachable")

    monkeypatch.setattr(main, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(main, "SentinelWorkflow", Workflow)
    monkeypatch.setattr(main.settings, "enable_github_writes", True)
    sha = uuid.uuid4().hex
    job_id = _new_job(sha)

    main._run_pull_request("org", "repo", 9, sha, job_id=job_id)

    job = get_job(job_id)
    assert job.status == "error" and job.failure_category == "analysis_error"
    assert ("finish_check", 555, "failure", "Analysis error") in FakeGitHub.calls
    assert any(call[0] == "comment" and "model endpoint unreachable" in call[1] for call in FakeGitHub.calls)


def test_review_pages_are_unavailable_when_writes_are_disabled(client, monkeypatch):
    monkeypatch.setattr(main.settings, "enable_github_writes", False)
    assert client.get("/reviews/some-token").status_code == 404
    assert client.post("/reviews/some-token", data={"decision": "accept"}).status_code == 404
