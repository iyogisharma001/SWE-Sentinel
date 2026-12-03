"""End-to-end runs of the LangGraph pipeline with a fake model and a fake sandbox."""

import shutil
from pathlib import Path

import pytest

from sentinel.config import Settings
from sentinel.models import CandidatePatch, GeneratedTest
from sentinel.workflow import SentinelWorkflow

DIFF = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
    " def double(x):\n-    return x + x + 1\n+    return x + x\n"
)
TEST = GeneratedTest(
    path="tests/test_anything.py",
    imports=["from app import double"],
    test_code="def test_double():\n    assert double(2) == 4\n",
    rationale="double is exact",
)


def _project(root: Path, body: str) -> Path:
    root.mkdir()
    # Raw bytes, like a downloaded tarball (write_text would use CRLF on Windows).
    (root / "app.py").write_bytes(f"def double(x):\n    return {body}\n".encode())
    return root


class FakeSandbox:
    """Executes nothing; answers from the source file contents like a real pytest run would."""

    def __init__(self):
        self.calls: list[tuple[str, list[str]]] = []

    def run(self, source: Path, tests, test_target=""):
        self.calls.append((source.name, [item["content"] for item in tests]))
        if not tests:
            return {"exit_code": 0, "output": "existing suite: 1 passed", "image_id": "sha256:fake"}
        correct = "return x + x\n" in (source / "app.py").read_text(encoding="utf-8")
        if correct:
            return {"exit_code": 0, "output": "1 passed"}
        return {"exit_code": 1, "output": "FAILED tests/test_anything.py::test_double - AssertionError: assert 5 == 4"}


def _workflow(monkeypatch, tests, patch=None, **settings):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=0, **settings))
    workflow.sandbox = FakeSandbox()
    monkeypatch.setattr(workflow.agents, "analyze", lambda *a, **k: [])
    monkeypatch.setattr(workflow.agents, "synthesize_tests", lambda *a, **k: list(tests))
    monkeypatch.setattr(workflow.agents, "propose_patch", lambda *a, **k: patch)
    return workflow


def test_test_that_fails_on_base_and_passes_on_head_is_regression_evidence(monkeypatch, tmp_path):
    head, base = _project(tmp_path / "head", "x + x"), _project(tmp_path / "base", "x + x + 1")
    workflow = _workflow(monkeypatch, [TEST])

    result = workflow.run("o", "r", 7, "sha", DIFF, head, base_dir=base)

    assert result.status == "passed"
    assert (result.regression_count, result.control_count, result.bad_test_count) == (1, 0, 0)
    assert result.test_delta_detected is True
    assert result.failure_category == "none"
    assert result.tests[0].path == "tests/test_sentinel_generated_7_1.py"
    assert result.existing_suite_exit_code == 0
    assert "1 generated test(s) qualified as regression evidence" in result.summary
    # Existing suite on head, generated test on head, then on base.
    assert [name for name, _ in workflow.sandbox.calls] == ["head", "head", "base"]


def test_test_that_passes_on_both_revisions_is_only_a_control(monkeypatch, tmp_path):
    head, base = _project(tmp_path / "head", "x + x"), _project(tmp_path / "base", "x + x")
    result = _workflow(monkeypatch, [TEST]).run("o", "r", 7, "sha", DIFF, head, base_dir=base)

    assert (result.regression_count, result.control_count) == (0, 1)
    assert result.failure_category == "test_not_discriminative"
    assert "0 generated tests qualified as regression evidence" in result.summary


def test_no_generated_tests_finishes_without_evidence(monkeypatch, tmp_path):
    head = _project(tmp_path / "head", "x + x")
    result = _workflow(monkeypatch, []).run("o", "r", 7, "sha", DIFF, head)

    assert result.status == "failed"
    assert result.failure_category == "no_tests_generated"
    assert result.test_evidence == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required to apply patches")
def test_failing_head_gets_a_verified_patch_that_needs_human_review(monkeypatch, tmp_path):
    head, base = _project(tmp_path / "head", "x + x + 1"), _project(tmp_path / "base", "x + x + 1")
    patch = CandidatePatch(
        path="app.py",
        rationale="remove off-by-one",
        diff="--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def double(x):\n-    return x + x + 1\n+    return x + x\n",
    )
    workflow = _workflow(monkeypatch, [TEST], patch=patch, max_repair_attempts=1)

    result = workflow.run("o", "r", 7, "sha", DIFF, head, base_dir=base)

    assert result.status == "needs_review"
    assert result.patch == patch
    assert result.attempts == 1
    # Byte-exact: line endings must survive `git apply` even where core.autocrlf=true.
    assert (head / "app.py").read_bytes() == b"def double(x):\n    return x + x\n"
    # Evidence comes from the original head (before the patch): the test failed there.
    assert result.test_evidence[0].classification == "BAD_ASSERTION"


def test_patch_touching_tests_is_rejected_and_run_stops(monkeypatch, tmp_path):
    head = _project(tmp_path / "head", "x + x + 1")
    patch = CandidatePatch(
        path="tests/test_x.py", rationale="cheat", diff="--- a/tests/test_x.py\n+++ b/tests/test_x.py\n"
    )
    result = _workflow(monkeypatch, [TEST], patch=patch, max_repair_attempts=3).run("o", "r", 7, "sha", DIFF, head)

    assert result.status == "failed"
    assert result.patch is None
    assert "outside the changed source files" in result.test_output


def test_model_failure_stays_the_failure_category_when_fallback_test_passes(monkeypatch, tmp_path):
    head, base = _project(tmp_path / "head", "x + x"), _project(tmp_path / "base", "x + x")
    fallback = GeneratedTest(
        path="tests/t.py",
        imports=["from app import double"],
        test_code="def test_import():\n    assert double\n",
        rationale="smoke",
        origin="fallback",
    )
    workflow = _workflow(monkeypatch, [fallback])
    workflow.agents.failure_category = "llm_parse_failure"

    result = workflow.run("o", "r", 7, "sha", DIFF, head, base_dir=base)

    assert result.control_count == 1
    assert result.failure_category == "llm_parse_failure"
    assert result.tests[0].origin == "fallback"
