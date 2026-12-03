import hashlib
import hmac

from fastapi.testclient import TestClient

from sentinel import main
from sentinel.config import Settings
from sentinel.models import AnalysisResult


def test_github_writes_are_disabled_by_default():
    assert Settings(_env_file=None).enable_github_writes is False


def test_read_only_webhook_analysis_does_not_call_github_write_methods(monkeypatch, tmp_path):
    calls = []

    class FakeGitHub:
        def __init__(self, settings, installation_id=""):
            pass

        def get_diff(self, owner, repo, number):
            return "diff --git a/app.py b/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a=1\n+b=2"

        def download_source(self, owner, repo, sha, destination):
            (destination / "app.py").write_text("value = 2")

        def create_check(self, *args, **kwargs):
            calls.append("create_check")

        def comment(self, *args, **kwargs):
            calls.append("comment")

        def finish_check(self, *args, **kwargs):
            calls.append("finish_check")

        def upload_sarif(self, *args, **kwargs):
            calls.append("upload_sarif")

    class FakeWorkflow:
        def __init__(self, settings):
            pass

        def run(self, *args, **kwargs):
            return AnalysisResult(status="passed", repository="org/repo", pull_number=1, summary="verified")

    monkeypatch.setattr(main, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(main, "SentinelWorkflow", FakeWorkflow)
    monkeypatch.setattr(main.settings, "enable_github_writes", False)
    monkeypatch.setattr(main.settings, "enable_sarif_upload", True)

    main._run_pull_request("org", "repo", 1, "head-sha", base_sha="")

    assert calls == []


def test_signed_check_run_action_is_ignored_when_writes_are_disabled(monkeypatch):
    secret = "unit-test-webhook-secret"
    monkeypatch.setattr(main.settings, "github_webhook_secret", secret)
    monkeypatch.setattr(main.settings, "enable_github_writes", False)
    body = b'{"action":"requested_action"}'
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    with TestClient(main.app) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-Hub-Signature-256": signature,
                "X-GitHub-Event": "check_run",
            },
        )

    assert response.status_code == 202
    assert response.json()["reason"] == "GitHub writes are disabled"


def test_log_redaction_removes_configured_credentials_and_bearer_tokens(monkeypatch):
    monkeypatch.setattr(main.settings, "github_token", "configured-github-secret")
    monkeypatch.setattr(main.settings, "github_webhook_secret", "configured-webhook-secret")
    message = "configured-github-secret configured-webhook-secret Bearer abc123token"

    redacted = main.redact_secrets(message)

    assert "configured-github-secret" not in redacted
    assert "configured-webhook-secret" not in redacted
    assert "abc123token" not in redacted
