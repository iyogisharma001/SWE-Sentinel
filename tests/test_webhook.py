import hashlib
import hmac

from fastapi.testclient import TestClient

from sentinel.main import app, settings


def signature(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_webhook_rejects_invalid_signature():
    with TestClient(app) as client:
        response = client.post(
            "/webhooks/github",
            content=b"{}",
            headers={"X-Hub-Signature-256": "sha256=wrong", "X-GitHub-Event": "pull_request"},
        )
    assert response.status_code == 401


def test_signed_unhandled_event_is_ignored(monkeypatch):
    monkeypatch.setattr(settings, "github_webhook_secret", "unit-test-secret")
    body = b"{}"
    with TestClient(app) as client:
        response = client.post(
            "/webhooks/github",
            content=body,
            headers={"X-Hub-Signature-256": signature(body, "unit-test-secret"), "X-GitHub-Event": "push"},
        )
    assert response.status_code == 202
    assert response.json()["status"] == "ignored"
