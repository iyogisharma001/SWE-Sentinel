import base64
import hashlib
import hmac
import io
import json
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from sentinel.config import Settings
from sentinel.observability import tracer

# Keep patched files byte-for-byte: Git for Windows defaults to core.autocrlf=true.
GIT = ["git", "-c", "core.autocrlf=false"]


class GitHubError(RuntimeError):
    pass


def verify_signature(body: bytes, signature: str | None, secret: str) -> bool:
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class GitHubClient:
    _installation_tokens: dict[str, tuple[str, float]] = {}

    def __init__(self, settings: Settings, installation_id: str = ""):
        self.settings = settings
        self.installation_id = str(installation_id or "")
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": settings.github_app_user_agent,
        }
        token = (
            self._installation_token()
            if self.installation_id and settings.github_app_id and settings.github_app_private_key
            else settings.github_token
        )
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def _installation_token(self) -> str:
        cached = self._installation_tokens.get(self.installation_id)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        now = int(time.time())
        private_key = self.settings.github_app_private_key.replace("\\n", "\n")
        app_jwt = jwt.encode(
            {"iat": now - 30, "exp": now + 540, "iss": self.settings.github_app_id}, private_key, algorithm="RS256"
        )
        response = self._request(
            "POST",
            f"{self.settings.github_api_url}/app/installations/{self.installation_id}/access_tokens",
            headers={**self.headers, "Authorization": f"Bearer {app_jwt}"},
            json={},
        )
        body = response.json()
        expires = time.time() + 3000
        self._installation_tokens[self.installation_id] = body["token"], expires
        return body["token"]

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            with tracer("sentinel.github").start_as_current_span("github.api_request") as span:
                span.set_attribute("http.request.method", method)
                span.set_attribute("server.address", url.split("/", 3)[2] if "://" in url else "github")
                response = httpx.request(method, url, headers=kwargs.pop("headers", self.headers), timeout=30, **kwargs)
                span.set_attribute("http.response.status_code", response.status_code)
                response.raise_for_status()
                return response
        except httpx.HTTPError as exc:
            raise GitHubError(f"GitHub API request failed: {exc}") from exc

    def create_check(self, owner: str, repo: str, sha: str, name: str = "SWE-Sentinel") -> int | None:
        if "Authorization" not in self.headers:
            return None
        body: dict[str, Any] = {
            "name": name,
            "head_sha": sha,
            "status": "in_progress",
            "output": {"title": "Analysis running", "summary": "SWE-Sentinel is inspecting this change."},
        }
        if self.settings.github_app_id and self.installation_id:
            body["actions"] = [
                {"label": "Run again", "description": "Re-run SWE-Sentinel analysis", "identifier": "rerun_analysis"},
                {
                    "label": "Apply verified patch",
                    "description": "Apply the passing candidate patch to the PR branch",
                    "identifier": "apply_candidate",
                },
            ]
        response = self._request(
            "POST",
            f"{self.settings.github_api_url}/repos/{owner}/{repo}/check-runs",
            json=body,
        )
        return response.json()["id"]

    def finish_check(
        self,
        owner: str,
        repo: str,
        check_id: int | None,
        conclusion: str,
        title: str,
        summary: str,
        annotations: list[dict[str, Any]] | None = None,
    ) -> None:
        if check_id is None:
            return
        self._request(
            "PATCH",
            f"{self.settings.github_api_url}/repos/{owner}/{repo}/check-runs/{check_id}",
            json={
                "status": "completed",
                "conclusion": conclusion,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "output": {"title": title, "summary": summary, "annotations": (annotations or [])[:50]},
            },
        )

    def upload_sarif(self, owner: str, repo: str, sha: str, ref: str, sarif: dict[str, Any]) -> None:
        if "Authorization" not in self.headers:
            return
        encoded = base64.b64encode(json.dumps(sarif).encode()).decode("ascii")
        self._request(
            "POST",
            f"{self.settings.github_api_url}/repos/{owner}/{repo}/code-scanning/sarifs",
            json={"commit_sha": sha, "ref": ref, "sarif": encoded},
        )

    def get_diff(self, owner: str, repo: str, number: int) -> str:
        response = self._request(
            "GET",
            f"{self.settings.github_api_url}/repos/{owner}/{repo}/pulls/{number}",
            headers={**self.headers, "Accept": "application/vnd.github.v3.diff"},
        )
        return response.text[:200_000]

    def download_source(self, owner: str, repo: str, sha: str, destination: Path) -> None:
        url = f"{self.settings.github_api_url}/repos/{owner}/{repo}/tarball/{sha}"
        response = self._request("GET", url, follow_redirects=True)
        if len(response.content) > self.settings.max_archive_bytes:
            raise GitHubError("Source archive exceeds configured size limit")
        root = destination.resolve()
        try:
            with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
                members = archive.getmembers()
                if sum(member.size for member in members) > self.settings.max_archive_bytes or len(members) > 20_000:
                    raise GitHubError("Source archive expands beyond configured safety limits")
                for member in members:
                    clean = PurePosixPath(member.name)
                    if clean.is_absolute() or ".." in clean.parts or member.issym() or member.islnk():
                        raise GitHubError("Unsafe path in source archive")
                    target = (root / Path(*clean.parts[1:])).resolve()
                    if target != root and root not in target.parents:
                        raise GitHubError("Archive path escapes extraction directory")
                # Extract regular files/directories only; reject special files.
                for member in members:
                    if not (member.isdir() or member.isfile()):
                        continue
                    parts = PurePosixPath(member.name).parts[1:]
                    if not parts:
                        continue
                    target = root.joinpath(*parts)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        source = archive.extractfile(member)
                        if source is not None:
                            target.write_bytes(source.read())
        except (tarfile.TarError, OSError) as exc:
            raise GitHubError(f"Could not unpack source archive: {exc}") from exc

    def comment(self, owner: str, repo: str, number: int, body: str) -> None:
        if "Authorization" not in self.headers:  # PAT or GitHub App installation token
            return
        self._request(
            "POST", f"{self.settings.github_api_url}/repos/{owner}/{repo}/issues/{number}/comments", json={"body": body}
        )

    def pull_request(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        return self._request("GET", f"{self.settings.github_api_url}/repos/{owner}/{repo}/pulls/{number}").json()

    def submit_review(self, owner: str, repo: str, number: int, commit: str, body: str, event: str) -> None:
        if event not in {"APPROVE", "REQUEST_CHANGES", "COMMENT"}:
            raise ValueError("Invalid review event")
        self._request(
            "POST",
            f"{self.settings.github_api_url}/repos/{owner}/{repo}/pulls/{number}/reviews",
            json={"commit_id": commit, "body": body, "event": event},
        )

    def apply_verified_patch(self, owner: str, repo: str, number: int, expected_sha: str, diff: str) -> str:
        """Commit a reviewer-approved, already-tested patch to the PR head branch."""
        pull = self.pull_request(owner, repo, number)
        head = pull["head"]
        if head["sha"] != expected_sha:
            raise GitHubError("Pull request head changed since analysis; rerun SWE-Sentinel before applying the patch")
        head_owner, head_repo = head["repo"]["full_name"].split("/", 1)
        branch = head["ref"]
        with tempfile.TemporaryDirectory(prefix="sentinel-approved-patch-") as directory:
            root = Path(directory)
            self.download_source(head_owner, head_repo, expected_sha, root)
            subprocess.run([*GIT, "init", "--quiet"], cwd=root, check=True, capture_output=True, timeout=10)
            patch_path = root / ".sentinel-approved.patch"
            # LF only: on Windows, text mode would write CRLF and `git apply` would reject the patch.
            patch_path.write_text(diff, encoding="utf-8", newline="\n")
            check = subprocess.run(
                [*GIT, "apply", "--check", str(patch_path)], cwd=root, capture_output=True, text=True, timeout=10
            )
            if check.returncode:
                raise GitHubError(f"Approved patch no longer applies cleanly: {check.stderr}")
            subprocess.run([*GIT, "apply", str(patch_path)], cwd=root, check=True, capture_output=True, timeout=10)
            patch_path.unlink(missing_ok=True)
            paths = []
            for line in diff.splitlines():
                if line.startswith("+++ b/"):
                    path = line[6:].strip()
                    if path == "/dev/null" or path.startswith("/") or ".." in PurePosixPath(path).parts:
                        raise GitHubError("Approved patch contains an unsafe or unsupported file path")
                    paths.append(path)
            if not paths:
                raise GitHubError("Approved patch does not contain a changed file")
            commit_data = self._request(
                "GET", f"{self.settings.github_api_url}/repos/{head_owner}/{head_repo}/git/commits/{expected_sha}"
            ).json()
            entries = []
            for path in dict.fromkeys(paths):
                file_path = root / Path(*PurePosixPath(path).parts)
                if not file_path.is_file():
                    raise GitHubError("Approved patch may not delete source files")
                blob = self._request(
                    "POST",
                    f"{self.settings.github_api_url}/repos/{head_owner}/{head_repo}/git/blobs",
                    json={"content": base64.b64encode(file_path.read_bytes()).decode("ascii"), "encoding": "base64"},
                ).json()
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
            tree = self._request(
                "POST",
                f"{self.settings.github_api_url}/repos/{head_owner}/{head_repo}/git/trees",
                json={"base_tree": commit_data["tree"]["sha"], "tree": entries},
            ).json()
            new_commit = self._request(
                "POST",
                f"{self.settings.github_api_url}/repos/{head_owner}/{head_repo}/git/commits",
                json={"message": "Apply SWE-Sentinel verified patch", "tree": tree["sha"], "parents": [expected_sha]},
            ).json()
            self._request(
                "PATCH",
                f"{self.settings.github_api_url}/repos/{head_owner}/{head_repo}/git/refs/heads/"
                + quote(branch, safe=""),
                json={"sha": new_commit["sha"], "force": False},
            )
            return new_commit["sha"]
