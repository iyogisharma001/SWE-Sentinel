from sentinel.models import AnalysisResult, Finding
from sentinel.sarif import findings_to_check_annotations, findings_to_sarif


def test_findings_render_as_sarif_and_check_annotations():
    result = AnalysisResult(status="failed", repository="org/repo", pull_number=1, summary="review",
                            findings=[Finding(severity="high", title="Unsafe eval", detail="Avoid eval.", file="src/app.py", line=8)])
    sarif = findings_to_sarif(result)
    annotation = findings_to_check_annotations(result)[0]
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 8
    assert annotation["annotation_level"] == "failure"
    assert annotation["path"] == "src/app.py"


def test_report_cost_and_base_comparison_are_visible():
    result = AnalysisResult(status="passed", repository="org/repo", pull_number=1, summary="pass",
                            test_delta_detected=True, base_test_exit_code=1, estimated_cost_usd=0.004,
                            model="test-model", duration_seconds=1.2)
    from sentinel.workflow import report_markdown
    text = report_markdown(result)
    assert "test distinguishes change: `True`" in text
    assert "test-model" in text


def test_report_shows_suite_separately_and_only_regressions_as_evidence():
    from sentinel.models import TestEvidence
    from sentinel.workflow import report_markdown

    result = AnalysisResult(
        status="passed", repository="org/repo", pull_number=2, summary="pass",
        existing_suite_exit_code=0, existing_suite_output="12 passed",
        test_evidence=[TestEvidence(test_index=1, path="tests/test_sentinel_generated_2.py",
                                    rationale="edge case", base_exit_code=1, head_exit_code=0,
                                    classification="REGRESSION")],
        regression_count=1,
    )
    text = report_markdown(result)
    assert "Existing project suite" in text
    assert "Base exit" in text and "REGRESSION" in text
    assert "1 REGRESSION" in text
    assert "### Evidence summary" in text and "### Risk notes" not in text
    assert "### Limitations" in text


def test_generated_test_classification_marks_errors_bad():
    from sentinel.workflow import classify_generated_test, is_test_error_output

    assert classify_generated_test(1, 0, "AssertionError: expected") == "REGRESSION"
    assert classify_generated_test(0, 0) == "CONTROL"
    assert classify_generated_test(0, 1, "AssertionError: expected") == "BAD_ASSERTION"
    assert classify_generated_test(124, 0) == "BAD_TEST_ERROR"
    assert classify_generated_test(1, 0, "ModuleNotFoundError") == "BAD_TEST_ERROR"
    assert classify_generated_test(125, 0, "[DEPENDENCY_SETUP_ERROR] no wheel") == "BAD_TEST_ERROR"
    assert not is_test_error_output(125, "[DEPENDENCY_SETUP_ERROR] no wheel")


def test_report_says_zero_tests_qualified_as_evidence():
    from sentinel.models import GeneratedTest, TestEvidence
    from sentinel.workflow import report_markdown

    result = AnalysisResult(
        status="failed", repository="org/repo", pull_number=3,
        summary="0 generated tests qualified as regression evidence. 0 CONTROL, 1 BAD_TEST_ERROR, and 0 BAD_ASSERTION.",
        tests=[GeneratedTest(path="tests/test_sentinel_generated_3_1.py", rationale="bad import",
                             harness_fixes_applied=["Added `import pytest` because the test references pytest without importing it."])],
        test_evidence=[TestEvidence(test_index=1, path="tests/test_sentinel_generated_3_1.py", rationale="bad import",
                                   classification="BAD_TEST_ERROR", harness_fixes_applied=[
                                       "Added `import pytest` because the test references pytest without importing it."])],
        bad_test_count=1, bad_test_error_count=1,
    )

    text = report_markdown(result)

    assert "0 generated tests qualified as regression evidence." in text
    assert "### Harness fixes applied" in text
    assert text.count("Added `import pytest`") == 1
    assert "0 REGRESSION · 0 CONTROL · 1 BAD_TEST_ERROR · 0 BAD_ASSERTION" in text


def test_failed_head_test_is_still_classified_bad_against_base(monkeypatch, tmp_path):
    from sentinel.config import Settings
    from sentinel.models import GeneratedTest
    from sentinel.workflow import SentinelWorkflow

    workflow = SentinelWorkflow(Settings(_env_file=None))
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: {"exit_code": 0, "output": "1 passed"})
    test = GeneratedTest(path="tests/test_sentinel_generated_1.py", content="", rationale="edge")
    state = {
        "base_root": str(tmp_path), "tests": [test], "head_test_results": [{"head_exit_code": 1, "output": "AssertionError: assert 1 == 2"}],
        "exit_code": 1, "status": "failed", "test_evidence": [], "output": "head failed",
    }

    result = workflow._finish(state)

    assert result["status"] == "failed"
    assert result["test_evidence"][0]["classification"] == "BAD_ASSERTION"
    assert result["failure_category"] == "generated_tests_failed"


def test_original_head_and_base_are_compared_before_any_patch_retry(monkeypatch, tmp_path):
    from sentinel.config import Settings
    from sentinel.models import GeneratedTest
    from sentinel.workflow import SentinelWorkflow

    workflow = SentinelWorkflow(Settings(_env_file=None))
    results = iter([
        {"exit_code": 0, "output": "existing suite passed"},
        {"exit_code": 1, "output": "AssertionError: assert 1 == 2"},
        {"exit_code": 0, "output": "base test passed"},
    ])
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    test = GeneratedTest(path="tests/test_sentinel_generated_1.py", content="", rationale="edge")

    updates = workflow._run({"root": str(tmp_path), "base_root": str(tmp_path), "number": 1,
                             "tests": [test], "attempts": 0})

    assert updates["head_test_results"][0]["head_exit_code"] == 1
    assert updates["test_evidence"][0]["classification"] == "BAD_ASSERTION"
    assert updates["delta_detected"] is False


def test_prepared_imports_are_used_for_immediate_base_comparison(tmp_path):
    from pathlib import Path

    from sentinel.config import Settings
    from sentinel.models import GeneratedTest
    from sentinel.workflow import SentinelWorkflow

    head = tmp_path / "head"
    base = tmp_path / "base"
    head.mkdir()
    base.mkdir()
    (head / "calculator.py").write_text("def divide(a, b):\n    if b == 0:\n        raise ValueError()\n    return a / b\n")
    (base / "calculator.py").write_text("def divide(a, b):\n    return a / b\n")
    workflow = SentinelWorkflow(Settings(_env_file=None))
    executed = []

    def run(source_dir, tests, **kwargs):
        content = tests[0]["content"] if tests else ""
        executed.append((Path(source_dir), content))
        if source_dir == base and tests:
            return {"exit_code": 1, "output": "AssertionError: expected ValueError"}
        return {"exit_code": 0, "output": "1 passed"}

    workflow.sandbox.run = run
    test = GeneratedTest(path="tests/test_generated.py", test_code=(
        "def test_zero_divisor():\n    with pytest.raises(ValueError):\n        divide(10, 0)"), rationale="zero divisor")

    result = workflow._run({
        "root": str(head), "base_root": str(base), "number": 8, "tests": [test], "attempts": 0,
        "context": {"files": [{"path": "calculator.py"}]},
    })

    base_test = next(content for source, content in executed if source == base)
    assert "from calculator import divide" in base_test
    assert "import pytest" in base_test
    assert result["test_evidence"][0]["classification"] == "REGRESSION"


def test_llm_request_failure_is_preserved_when_fallback_is_not_discriminative(tmp_path):
    from sentinel.config import Settings
    from sentinel.workflow import SentinelWorkflow

    workflow = SentinelWorkflow(Settings(_env_file=None))
    workflow.agents.failure_category = "llm_request_failure"

    class FakeGraph:
        @staticmethod
        def invoke(state):
            return {"status": "failed", "failure_category": "test_not_discriminative"}

    workflow._build_graph = lambda: FakeGraph()
    result = workflow.run("org", "repo", 1, "sha", "diff", tmp_path)

    assert result.failure_category == "llm_request_failure"
