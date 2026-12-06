"""Run a local, read-only SWE-Sentinel analysis for a public GitHub pull request."""

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from sentinel.config import Settings, get_settings
from sentinel.github import GitHubClient
from sentinel.workflow import SentinelWorkflow, report_markdown


def parse_github_pr_url(pr_url: str) -> tuple[str, str, int]:
    """Accept a canonical HTTPS GitHub pull request URL."""
    try:
        parsed = urlsplit(pr_url.strip())
    except ValueError as exc:
        raise ValueError("Enter a valid GitHub pull request URL, such as https://github.com/owner/repo/pull/1") from exc
    match = re.fullmatch(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?", parsed.path)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or parsed.query or parsed.fragment
            or not match):
        raise ValueError("Enter a public GitHub PR URL in the form https://github.com/owner/repo/pull/123")
    owner, repo, number = match.groups()
    return owner, repo, int(number)


def read_only_settings(settings: Settings) -> Settings:
    """Never send GitHub credentials from .env during this public-PR read-only run."""
    return settings.model_copy(update={
        "github_token": "",
        "github_app_id": "",
        "github_app_private_key": "",
        "enable_github_writes": False,
        "enable_sarif_upload": False,
    })


def analyze_public_pr(owner: str, repo: str, number: int, output_dir: Path | None = None,
                      progress_callback: Callable[[str], None] | None = None) -> tuple[Path, Path]:
    settings = get_settings()
    if not settings.openai_api_key:
        raise RuntimeError("Configure OPENAI_API_KEY and OPENAI_BASE_URL in .env for Ollama before running analysis")

    # This command is intentionally restricted to public, unauthenticated GET requests.
    settings = read_only_settings(settings)
    report_progress = progress_callback or (lambda _: None)
    github = GitHubClient(settings)
    report_progress("Fetching pull request metadata from GitHub")
    pull = github.pull_request(owner, repo, number)
    head = pull["head"]
    base = pull["base"]
    head_repo = head.get("repo")
    if not head_repo:
        raise RuntimeError("The pull request head repository is unavailable")
    head_owner, head_name = head_repo["full_name"].split("/", 1)
    head_sha, base_sha = head["sha"], base["sha"]
    report_progress("Fetching pull request diff")
    diff = github.get_diff(owner, repo, number)

    with tempfile.TemporaryDirectory(prefix="sentinel-readonly-head-") as head_tmp, \
         tempfile.TemporaryDirectory(prefix="sentinel-readonly-base-") as base_tmp:
        head_dir, base_dir = Path(head_tmp), Path(base_tmp)
        report_progress("Downloading base and head source archives")
        github.download_source(head_owner, head_name, head_sha, head_dir)
        github.download_source(owner, repo, base_sha, base_dir)
        requirements = f"Pull request title: {pull.get('title', '')}\n\nPull request description:\n{pull.get('body') or ''}"[:12_000]
        report_progress("Running analysis, test synthesis, and sandbox verification")
        result = SentinelWorkflow(settings).run(owner, repo, number, head_sha, diff, head_dir,
                                               base_dir=base_dir, requirements=requirements)

    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{owner}-{repo}-pr-{number}-{head_sha[:12]}")
    destination = output_dir or (Path(settings.work_dir) / "reports")
    destination.mkdir(parents=True, exist_ok=True)
    json_path, markdown_path = destination / f"{stem}.json", destination / f"{stem}.md"
    payload = {
        "mode": "read_only",
        "pull_request": {
            "url": pull["html_url"],
            "title": pull.get("title", ""),
            "head_sha": head_sha,
            "base_sha": base_sha,
        },
        "analysis": result.model_dump(mode="json"),
    }
    report_progress("Saving JSON and Markdown reports")
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    markdown = f"# Read-only SWE-Sentinel report\n\n**PR:** [{pull.get('title', '')}]({pull['html_url']})  \n**Base:** `{base_sha}`  \n**Head:** `{head_sha}`\n\n" + report_markdown(result)
    markdown_path.write_text(markdown, encoding="utf-8")
    return json_path, markdown_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="Public GitHub repository in owner/name form")
    parser.add_argument("--pr", required=True, type=int, help="Pull request number")
    parser.add_argument("--output-dir", type=Path, help="Report directory (default: .sentinel-work/reports)")
    args = parser.parse_args()
    try:
        owner, repo = args.repo.split("/", 1)
        if not owner or not repo or "/" in repo:
            raise ValueError
    except ValueError:
        parser.error("--repo must be exactly owner/name")
    try:
        json_path, markdown_path = analyze_public_pr(owner, repo, args.pr, args.output_dir)
    except Exception as exc:
        print(f"Read-only analysis failed: {exc}", file=sys.stderr)
        return 1
    print("Read-only analysis complete. No GitHub comments, checks, reviews, or branch changes were sent.")
    print(f"JSON:     {json_path.resolve()}")
    print(f"Markdown: {markdown_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
