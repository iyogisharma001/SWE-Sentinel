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
    assert "### Summary" in text and "### Risk notes" in text
    assert "### Limitations" in text


def test_generated_test_classification_marks_errors_bad():
    from sentinel.workflow import classify_generated_test

    assert classify_generated_test(1, 0) == "REGRESSION"
    assert classify_generated_test(0, 0) == "CONTROL"
    assert classify_generated_test(1, 1) == "BAD"
    assert classify_generated_test(124, 0) == "BAD"
    assert classify_generated_test(1, 0, "ModuleNotFoundError") == "BAD"
