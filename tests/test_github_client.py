import hashlib
import hmac
import io
import json
import shutil
import tarfile

import httpx
import pytest
import respx

from sentinel.config import Settings
from sentinel.github import GitHubClient, GitHubError, verify_signature

API = "https://api.github.com"


def _settings(**overrides):
    return Settings(_env_file=None, github_token="test-token", **overrides)


def _tarball(files: dict[str, bytes] | None = None, *, symlink: str = "", raw_names: list[str] | None = None) -> bytes:
    """Build a GitHub-style tarball whose entries live under one top-level folder."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in (files or {}).items():
            info = tarfile.TarInfo(f"owner-repo-abc123/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        for name in raw_names or []:
            info = tarfile.TarInfo(name)
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
        if symlink:
            info = tarfile.TarInfo(f"owner-repo-abc123/{symlink}")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
    return buffer.getvalue()


def test_verify_signature_accepts_only_matching_hmac():
    body, secret = b'{"action": "opened"}', "webhook-secret"
    good = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_signature(body, good, secret)
    assert not verify_signature(body + b" ", good, secret)
    assert not verify_signature(body, good, "other-secret")
    assert not verify_signature(body, None, secret)
    assert not verify_signature(body, good.removeprefix("sha256="), secret)
    assert not verify_signature(body, good, "")  # an unset secret never validates


@respx.mock
def test_download_source_strips_top_folder_and_extracts_files(tmp_path):
    files = {"src/app.py": b"print('hi')\n", "README.md": b"# demo\n"}
    respx.get(f"{API}/repos/o/r/tarball/abc123").mock(return_value=httpx.Response(200, content=_tarball(files)))

    GitHubClient(_settings()).download_source("o", "r", "abc123", tmp_path)

    assert (tmp_path / "src" / "app.py").read_bytes() == b"print('hi')\n"
    assert (tmp_path / "README.md").read_text() == "# demo\n"
    assert not (tmp_path / "owner-repo-abc123").exists()


@pytest.mark.parametrize(
    "archive",
    [
        _tarball(raw_names=["owner-repo-abc123/../../escape.py"]),
        _tarball(raw_names=["/etc/cron.d/evil"]),
        _tarball({"ok.py": b"x"}, symlink="link"),
    ],
    ids=["parent-traversal", "absolute-path", "symlink"],
)
@respx.mock
def test_download_source_rejects_unsafe_archive_entries(tmp_path, archive):
    respx.get(f"{API}/repos/o/r/tarball/abc123").mock(return_value=httpx.Response(200, content=archive))

    with pytest.raises(GitHubError, match="Unsafe path|escapes"):
        GitHubClient(_settings()).download_source("o", "r", "abc123", tmp_path / "out")
    assert not (tmp_path / "escape.py").exists()


@respx.mock
def test_download_source_enforces_size_limits(tmp_path):
    archive = _tarball({"big.bin": b"0" * 5_000})
    respx.get(f"{API}/repos/o/r/tarball/abc123").mock(return_value=httpx.Response(200, content=archive))

    with pytest.raises(GitHubError, match="size limit|safety limits"):
        GitHubClient(_settings(max_archive_bytes=len(archive) + 100)).download_source("o", "r", "abc123", tmp_path)
    with pytest.raises(GitHubError, match="size limit"):
        GitHubClient(_settings(max_archive_bytes=10)).download_source("o", "r", "abc123", tmp_path)


@respx.mock
def test_get_diff_requests_diff_media_type_and_truncates():
    route = respx.get(f"{API}/repos/o/r/pulls/7").mock(return_value=httpx.Response(200, text="d" * 250_000))

    diff = GitHubClient(_settings()).get_diff("o", "r", 7)

    assert len(diff) == 200_000
    assert route.calls.last.request.headers["Accept"] == "application/vnd.github.v3.diff"
    assert route.calls.last.request.headers["Authorization"] == "Bearer test-token"


@respx.mock
def test_http_errors_are_wrapped_in_github_error():
    respx.get(f"{API}/repos/o/r/pulls/1").mock(return_value=httpx.Response(404))

    with pytest.raises(GitHubError, match="GitHub API request failed"):
        GitHubClient(_settings()).pull_request("o", "r", 1)


@respx.mock
def test_comment_is_posted_with_github_app_installation_token(monkeypatch):
    monkeypatch.setattr(GitHubClient, "_installation_token", lambda self: "installation-token")
    route = respx.post(f"{API}/repos/o/r/issues/3/comments").mock(return_value=httpx.Response(201))
    settings = Settings(_env_file=None, github_token="", github_app_id="1", github_app_private_key="k")

    GitHubClient(settings, installation_id="42").comment("o", "r", 3, "report")

    assert route.called
    assert route.calls.last.request.headers["Authorization"] == "Bearer installation-token"
    assert json.loads(route.calls.last.request.content) == {"body": "report"}


def test_unauthenticated_client_skips_write_calls(monkeypatch):
    client = GitHubClient(Settings(_env_file=None, github_token=""))
    monkeypatch.setattr(client, "_request", lambda *a, **k: pytest.fail("no request expected"))

    client.comment("o", "r", 1, "body")
    client.upload_sarif("o", "r", "sha", "ref", {})
    assert client.create_check("o", "r", "sha") is None
    client.finish_check("o", "r", None, "success", "t", "s")


def test_submit_review_rejects_unknown_event():
    with pytest.raises(ValueError):
        GitHubClient(_settings()).submit_review("o", "r", 1, "sha", "body", "MERGE")


@respx.mock
def test_apply_verified_patch_refuses_when_head_moved():
    respx.get(f"{API}/repos/o/r/pulls/1").mock(
        return_value=httpx.Response(200, json={"head": {"sha": "new", "ref": "b", "repo": {"full_name": "o/r"}}})
    )

    with pytest.raises(GitHubError, match="head changed"):
        GitHubClient(_settings()).apply_verified_patch("o", "r", 1, "old", "diff")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required to apply patches")
@respx.mock
def test_apply_verified_patch_commits_patched_file_without_force_push():
    respx.get(f"{API}/repos/o/r/pulls/1").mock(
        return_value=httpx.Response(
            200, json={"head": {"sha": "abc123", "ref": "feature/x", "repo": {"full_name": "o/r"}}}
        )
    )
    respx.get(f"{API}/repos/o/r/tarball/abc123").mock(
        return_value=httpx.Response(200, content=_tarball({"app.py": b"value = 1\n"}))
    )
    respx.get(f"{API}/repos/o/r/git/commits/abc123").mock(
        return_value=httpx.Response(200, json={"tree": {"sha": "tree0"}})
    )
    blob = respx.post(f"{API}/repos/o/r/git/blobs").mock(return_value=httpx.Response(201, json={"sha": "blob1"}))
    respx.post(f"{API}/repos/o/r/git/trees").mock(return_value=httpx.Response(201, json={"sha": "tree1"}))
    respx.post(f"{API}/repos/o/r/git/commits").mock(return_value=httpx.Response(201, json={"sha": "commit1"}))
    ref = respx.patch(f"{API}/repos/o/r/git/refs/heads/feature%2Fx").mock(return_value=httpx.Response(200))
    diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"

    commit = GitHubClient(_settings()).apply_verified_patch("o", "r", 1, "abc123", diff)

    assert commit == "commit1"
    uploaded = json.loads(blob.calls.last.request.content)
    assert __import__("base64").b64decode(uploaded["content"]) == b"value = 2\n"
    assert json.loads(ref.calls.last.request.content) == {"sha": "commit1", "force": False}
