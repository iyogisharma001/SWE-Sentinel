from sentinel.config import Settings
from sentinel.github import GitHubClient


def test_github_app_installation_can_create_check_without_pat(monkeypatch):
    settings = Settings(
        _env_file=None,
        github_app_id="app-id",
        github_app_private_key="private-key",
        github_token="",
    )
    monkeypatch.setattr(GitHubClient, "_installation_token", lambda self: "installation-token")
    client = GitHubClient(settings, installation_id="42")
    captured = {}

    class Response:
        def json(self):
            return {"id": 123}

    def fake_request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return Response()

    monkeypatch.setattr(client, "_request", fake_request)

    assert client.create_check("owner", "repo", "abc123") == 123
    assert captured["method"] == "POST"
    assert captured["json"]["head_sha"] == "abc123"
    assert captured["json"]["actions"][0]["identifier"] == "rerun_analysis"
