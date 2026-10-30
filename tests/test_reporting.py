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
