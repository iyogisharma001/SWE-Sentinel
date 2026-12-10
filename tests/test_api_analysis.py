import json
import time

from fastapi.testclient import TestClient

from sentinel import main


def _wait_for_terminal_status(client: TestClient, job_id: str) -> dict:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(f"/api/analyze/{job_id}")
        if response.status_code != 200:
            return response.json()
        job = response.json()
        if job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.01)
    raise AssertionError("analysis job did not reach a terminal state")


def test_post_analyze_validates_pr_url_and_queues_read_only_job(monkeypatch, tmp_path):
    calls = []

    def fake_analysis(owner, repo, number, output_dir=None, progress_callback=None):
        calls.append((owner, repo, number))
        progress_callback("Mock analysis stage")
        report_path = tmp_path / "report.json"
        report_path.write_text(json.dumps({
            "mode": "read_only",
            "pull_request": {"url": "https://github.com/example/project/pull/7", "title": "Example PR",
                             "base_sha": "base123", "head_sha": "head456"},
            "analysis": {"repository": "example/project", "pull_number": 7, "summary": "verified",
                         "tests": [], "test_evidence": [], "regression_count": 1, "control_count": 2,
                         "bad_test_error_count": 0, "bad_assertion_count": 0},
        }), encoding="utf-8")
        return report_path, tmp_path / "report.md"

    monkeypatch.setattr(main, "analyze_public_pr", fake_analysis)
    with main._analysis_jobs_lock:
        main._analysis_jobs.clear()
    with TestClient(main.app) as client:
        response = client.post("/api/analyze", json={"pr_url": "https://github.com/example/project/pull/7"})
        assert response.status_code == 202
        started = response.json()
        assert started["status"] == "queued"
        job = _wait_for_terminal_status(client, started["job_id"])
        assert job["status"] == "completed"
        assert "Mock analysis stage" in job["progress"]
        assert job["report"]["mode"] == "read_only"
        assert job["report"]["analysis"]["regression_count"] == 1
        assert client.get("/api/analyze/not-a-job").status_code == 404

    assert calls == [("example", "project", 7)]


def test_post_analyze_rejects_non_github_or_non_pr_urls():
    with TestClient(main.app) as client:
        response = client.post("/api/analyze", json={"pr_url": "https://example.com/org/repo/pull/1"})
    assert response.status_code == 422
    assert "public GitHub PR URL" in response.json()["detail"]


def test_dashboard_and_health_endpoints_are_available():
    with TestClient(main.app) as client:
        page = client.get("/")
        health = client.get("/health")

    assert page.status_code == 200
    assert "Inspect a pull request" in page.text
    assert "LIVE READ-ONLY RUN" in page.text
    assert health.json() == {"status": "ok", "service": "swe-sentinel"}


def test_readiness_endpoint_reports_database_and_queue_state(monkeypatch):
    monkeypatch.setattr(main, "database_ready", lambda: False)
    with TestClient(main.app) as client:
        unavailable = client.get("/ready")
    assert unavailable.status_code == 503
    assert unavailable.json()["database"] == "unavailable"

    monkeypatch.setattr(main, "database_ready", lambda: True)
    monkeypatch.setattr(main.settings, "redis_url", "redis://localhost:6379/0")
    with TestClient(main.app) as client:
        ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "database": "ok", "queue": "redis"}


def test_get_analyze_reports_clear_docker_failure(monkeypatch):
    def fail_analysis(*args, **kwargs):
        raise RuntimeError("Docker is unavailable: daemon is stopped")

    monkeypatch.setattr(main, "analyze_public_pr", fail_analysis)
    with main._analysis_jobs_lock:
        main._analysis_jobs.clear()
    with TestClient(main.app) as client:
        started = client.post("/api/analyze", json={"pr_url": "https://github.com/example/project/pull/8"}).json()
        job = _wait_for_terminal_status(client, started["job_id"])
    assert job["status"] == "failed"
    assert "Docker verification failed" in job["error"]
    assert "Docker Desktop" in job["error"]


def test_get_analyze_explains_github_rate_limit(monkeypatch):
    def fail_analysis(*args, **kwargs):
        raise RuntimeError("GitHub API request failed: HTTP 403: API rate limit exceeded")

    monkeypatch.setattr(main, "analyze_public_pr", fail_analysis)
    with main._analysis_jobs_lock:
        main._analysis_jobs.clear()
    with TestClient(main.app) as client:
        started = client.post("/api/analyze", json={"pr_url": "https://github.com/example/project/pull/9"}).json()
        job = _wait_for_terminal_status(client, started["job_id"])
    assert job["status"] == "failed"
    assert "GitHub rate limit reached" in job["error"]
