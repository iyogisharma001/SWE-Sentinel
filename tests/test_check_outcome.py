"""The GitHub check conclusion must never claim more than the evidence shows."""

from pathlib import Path

import pytest

from sentinel import main
from sentinel.config import Settings
from sentinel.models import AnalysisResult, GeneratedTest
from sentinel.workflow import SentinelWorkflow


def _result(status: str, **fields) -> AnalysisResult:
    return AnalysisResult(status=status, repository="o/r", pull_number=7, summary="", **fields)


PROVEN = {"existing_suite_exit_code": 0, "regression_count": 1}


@pytest.mark.parametrize(
    ("status", "fields", "expected"),
    [
        # passed: green only with a passing (or empty) suite AND regression evidence.
        ("passed", PROVEN, ("success", "Passed")),
        ("passed", {"existing_suite_exit_code": 5, "regression_count": 1}, ("success", "Passed")),
        (
            "passed",
            {"existing_suite_exit_code": 1, "regression_count": 1},
            ("neutral", "Existing test suite did not pass"),
        ),
        (
            "passed",
            {"existing_suite_exit_code": None, "regression_count": 1},
            ("neutral", "Existing test suite did not pass"),
        ),
        (
            "passed",
            {"existing_suite_exit_code": 2, "regression_count": 0},
            ("neutral", "Existing test suite did not pass"),
        ),
        ("passed", {"existing_suite_exit_code": 0, "regression_count": 0}, ("neutral", "No regression evidence")),
        # failed: never red, a generated test that fails on head may simply be wrong.
        (
            "failed",
            {"failure_category": "sandbox_unavailable", "bad_assertion_count": 1},
            ("neutral", "Sandbox unavailable"),
        ),
        ("failed", {"failure_category": "no_tests_generated"}, ("neutral", "No tests were generated")),
        (
            "failed",
            {"failure_category": "none", "bad_assertion_count": 1, "bad_test_error_count": 1},
            ("neutral", "Generated tests disagree with the PR"),
        ),
        ("failed", {"failure_category": "none", "bad_test_error_count": 1}, ("neutral", "Generated tests are broken")),
        ("failed", {"failure_category": "test_code_errors"}, ("neutral", "Generated tests are broken")),
        ("failed", {"failure_category": "generated_tests_failed"}, ("neutral", "Generated tests disagree with the PR")),
        ("failed", {"failure_category": "baseline_unavailable"}, ("neutral", "Analysis inconclusive")),
        ("failed", {"failure_category": "llm_parse_failure"}, ("neutral", "Analysis inconclusive")),
        ("needs_review", PROVEN, ("neutral", "Needs Review")),
        ("error", {}, ("failure", "Error")),
    ],
)
def test_check_outcome(status, fields, expected):
    assert main.check_outcome(_result(status, **fields)) == expected


# --- a correct PR with one REGRESSION and one wrong (BAD_ASSERTION) test, through the real workflow ---

DIFF = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
    " def double(x):\n-    return x + x + 1\n+    return x + x\n"
)
GOOD = GeneratedTest(
    path="tests/test_good.py",
    imports=["from app import double"],
    test_code="def test_double():\n    assert double(2) == 4\n",
    rationale="double is exact",
)
WRONG = GeneratedTest(
    path="tests/test_wrong.py",
    imports=["from app import double"],
    test_code="def test_double_wrong():\n    assert double(2) == 5\n",
    rationale="the model misread the fix",
)


class FakeSandbox:
    """Answers like pytest would: the good test tracks the fix, the wrong test always fails."""

    def run(self, source: Path, tests, test_target=""):
        if not tests:
            return {"exit_code": 0, "output": "existing suite: 1 passed", "image_id": "sha256:fake"}
        if "test_double_wrong" in tests[0]["content"]:
            return {"exit_code": 1, "output": "FAILED test_double_wrong - AssertionError: assert 4 == 5"}
        if "return x + x\n" in (source / "app.py").read_text(encoding="utf-8"):
            return {"exit_code": 0, "output": "1 passed"}
        return {"exit_code": 1, "output": "FAILED test_double - AssertionError: assert 5 == 4"}


def _project(root: Path, body: str) -> Path:
    root.mkdir()
    (root / "app.py").write_bytes(f"def double(x):\n    return {body}\n".encode())
    return root


def test_correct_pr_with_one_wrong_generated_test_is_not_a_red_check(monkeypatch, tmp_path):
    head, base = _project(tmp_path / "head", "x + x"), _project(tmp_path / "base", "x + x + 1")
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=0))
    workflow.sandbox = FakeSandbox()
    monkeypatch.setattr(workflow.agents, "analyze", lambda *a, **k: [])
    monkeypatch.setattr(workflow.agents, "synthesize_tests", lambda *a, **k: [GOOD, WRONG])
    monkeypatch.setattr(workflow.agents, "propose_patch", lambda *a, **k: None)

    result = workflow.run("o", "r", 7, "sha", DIFF, head, base_dir=base)

    assert (result.status, result.failure_category) == ("failed", "none")
    assert (result.regression_count, result.bad_assertion_count) == (1, 1)
    assert main.check_outcome(result) == ("neutral", "Generated tests disagree with the PR")


# --- _publish_result sends the helper's answer to GitHub ---


class FakeGitHub:
    def __init__(self):
        self.finished = None

    def comment(self, *args):
        pass

    def finish_check(self, owner, repo, check_id, conclusion, title, summary, annotations=None):
        self.finished = (conclusion, title)


def test_publish_result_does_not_post_success_without_regression_evidence(monkeypatch):
    monkeypatch.setattr(main.settings, "enable_github_writes", True)
    monkeypatch.setattr(main.settings, "enable_sarif_upload", False)
    gh = FakeGitHub()

    main._publish_result(gh, _result("passed", existing_suite_exit_code=0), "o", "r", 7, "sha", 555, "")

    assert gh.finished == ("neutral", "No regression evidence")
