from sentinel.analyze_pr import read_only_settings
from sentinel.config import Settings


def test_read_only_settings_remove_github_credentials_but_keep_ollama_config():
    settings = Settings(
        _env_file=None,
        github_token="github_pat_test",
        github_app_id="app-id",
        github_app_private_key="private-key",
        openai_api_key="ollama",
        openai_base_url="http://localhost:11434/v1",
        llm_model="qwen3.5:4b",
    )

    readonly = read_only_settings(settings)

    assert readonly.github_token == ""
    assert readonly.github_app_id == ""
    assert readonly.github_app_private_key == ""
    assert readonly.openai_api_key == "ollama"
    assert readonly.openai_base_url == "http://localhost:11434/v1"
    assert readonly.llm_model == "qwen3.5:4b"


def _public_pr_mocks(respx_mock, head_repo=None, head_tarball_owner="fork"):
    import io
    import tarfile

    import httpx

    def tarball():
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("o-r-sha/app.py")
            info.size = 6
            archive.addfile(info, io.BytesIO(b"x = 1\n"))
        return buffer.getvalue()

    pull = {
        "html_url": "https://github.com/o/r/pull/5",
        "title": "Fix it",
        "body": "details",
        "head": {"sha": "headsha123456789", "repo": head_repo},
        "base": {"sha": "basesha"},
    }
    api = "https://api.github.com"
    respx_mock.get(f"{api}/repos/o/r/pulls/5").mock(
        side_effect=lambda request: (
            httpx.Response(200, text="diff --git a/app.py b/app.py")
            if "diff" in request.headers["Accept"]
            else httpx.Response(200, json=pull)
        )
    )
    respx_mock.get(f"{api}/repos/{head_tarball_owner}/r/tarball/headsha123456789").mock(
        return_value=httpx.Response(200, content=tarball())
    )
    respx_mock.get(f"{api}/repos/o/r/tarball/basesha").mock(return_value=httpx.Response(200, content=tarball()))


def test_public_pr_analysis_is_read_only_and_writes_both_reports(monkeypatch, tmp_path):
    import json

    import respx

    from sentinel import analyze_pr
    from sentinel.models import AnalysisResult

    settings = Settings(_env_file=None, github_token="must-not-be-sent", openai_api_key="ollama")
    monkeypatch.setattr(analyze_pr, "get_settings", lambda: settings)
    seen = {}

    def fake_run(self, owner, repo, number, sha, diff, source_dir, *, base_dir=None, requirements=""):
        seen.update(
            sha=sha,
            diff=diff,
            head=(source_dir / "app.py").read_text(),
            base=base_dir is not None,
            requirements=requirements,
        )
        return AnalysisResult(status="passed", repository=f"{owner}/{repo}", pull_number=number, summary="ok")

    monkeypatch.setattr(analyze_pr.SentinelWorkflow, "run", fake_run)
    with respx.mock(assert_all_called=True) as mock:
        _public_pr_mocks(mock, head_repo={"full_name": "fork/r"})
        json_path, markdown_path = analyze_pr.analyze_public_pr("o", "r", 5, tmp_path)
        methods = {call.request.method for call in mock.calls}
        auth_headers = [call.request.headers.get("Authorization") for call in mock.calls]

    assert methods == {"GET"}
    assert auth_headers == [None] * len(auth_headers)
    assert seen == {
        "sha": "headsha123456789",
        "diff": "diff --git a/app.py b/app.py",
        "head": "x = 1\n",
        "base": True,
        "requirements": "Pull request title: Fix it\n\nPull request description:\ndetails",
    }
    assert json_path.name == "o-r-pr-5-headsha12345.json"
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["mode"] == "read_only" and report["pull_request"]["base_sha"] == "basesha"
    assert markdown_path.read_text(encoding="utf-8").startswith("# Read-only SWE-Sentinel report")


def test_public_pr_analysis_requires_model_configuration(monkeypatch):
    import pytest

    from sentinel import analyze_pr

    monkeypatch.setattr(analyze_pr, "get_settings", lambda: Settings(_env_file=None, openai_api_key=""))
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        analyze_pr.analyze_public_pr("o", "r", 1)


def test_cli_validates_repo_and_reports_failures(monkeypatch, capsys):
    import pytest

    from sentinel import analyze_pr

    monkeypatch.setattr("sys.argv", ["analyze_pr", "--repo", "not-a-repo", "--pr", "1"])
    with pytest.raises(SystemExit):
        analyze_pr.main()
    assert "owner/name" in capsys.readouterr().err

    def boom(*args):
        raise RuntimeError("network down")

    monkeypatch.setattr(analyze_pr, "analyze_public_pr", boom)
    monkeypatch.setattr("sys.argv", ["analyze_pr", "--repo", "o/r", "--pr", "1"])
    assert analyze_pr.main() == 1
    assert "Read-only analysis failed: network down" in capsys.readouterr().err


def test_deleted_fork_falls_back_to_base_repository_for_head_source(monkeypatch, tmp_path):
    import respx

    from sentinel import analyze_pr
    from sentinel.models import AnalysisResult

    monkeypatch.setattr(analyze_pr, "get_settings", lambda: Settings(_env_file=None, openai_api_key="ollama"))
    monkeypatch.setattr(
        analyze_pr.SentinelWorkflow,
        "run",
        lambda self, owner, repo, number, *a, **k: AnalysisResult(
            status="passed", repository=f"{owner}/{repo}", pull_number=number, summary=""
        ),
    )
    with respx.mock(assert_all_called=True) as mock:
        # head.repo is null and the head commit is served from the base repository o/r.
        _public_pr_mocks(mock, head_repo=None, head_tarball_owner="o")
        analyze_pr.analyze_public_pr("o", "r", 5, tmp_path)
