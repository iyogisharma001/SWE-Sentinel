import csv
import json
from pathlib import Path
from types import SimpleNamespace

from sentinel.evaluate import evaluate_case, render_markdown, score_rows, write_results


def test_fixture_list_has_expected_regression_labels_and_diverse_scenarios():
    cases = json.loads((Path(__file__).parents[1] / "evals" / "cases.json").read_text())
    assert len(cases) >= 12
    assert all(isinstance(case.get("expected_regression"), bool) for case in cases)
    assert any(case["expected_regression"] for case in cases)
    assert any(not case["expected_regression"] for case in cases)


def test_evaluation_table_has_requested_fields_and_metric_definitions():
    row = {"case": "example", "tests_generated": 2, "REGRESSION": 1, "CONTROL": 1,
           "BAD_TEST_ERROR": 0, "BAD_ASSERTION": 0,
           "duration_seconds": 1.25, "tokens": 42, "notes": "two tests", "kind": "fixture"}
    markdown = render_markdown([row], "local-model")
    assert "REGRESSION" in markdown and "CONTROL" in markdown and "BAD_TEST_ERROR" in markdown and "BAD_ASSERTION" in markdown
    assert "only category counted as evidence" in markdown
    assert "Tokens" in markdown
    assert "Precision" in markdown and "Case-level" in markdown


def test_evaluation_writes_csv_markdown_and_json(tmp_path):
    row = {"case": "example", "tests_generated": 1, "REGRESSION": 1, "CONTROL": 0,
           "BAD_TEST_ERROR": 0, "BAD_ASSERTION": 0,
           "duration_seconds": 1.0, "tokens": 20, "notes": "ok"}
    csv_path, markdown_path, json_path = write_results([row], "local", tmp_path)
    with csv_path.open(newline="", encoding="utf-8") as handle:
        saved = next(csv.DictReader(handle))
    assert saved["REGRESSION"] == "1"
    assert saved["BAD_TEST_ERROR"] == "0" and saved["BAD_ASSERTION"] == "0"
    assert "| example |" in markdown_path.read_text(encoding="utf-8")
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved["runs"][0]["tokens"] == 20
    assert saved["summary"]["cases"] == 1


def test_case_level_benchmark_scores_detection_and_false_alarms():
    score = score_rows([
        {"expected_regression": True, "detected_regression": True, "tests_generated": 1, "REGRESSION": 1},
        {"expected_regression": True, "detected_regression": False, "tests_generated": 1, "BAD_TEST_ERROR": 1},
        {"expected_regression": False, "detected_regression": True, "tests_generated": 1, "REGRESSION": 1},
        {"expected_regression": False, "detected_regression": False, "tests_generated": 0},
    ])
    assert (score["true_positive"], score["false_positive"], score["false_negative"], score["true_negative"]) == (1, 1, 1, 1)
    assert score["precision"] == 0.5
    assert score["recall"] == 0.5
    assert score["bad_test_rate"] == 1 / 3


def test_benchmark_summary_counts_model_and_evaluation_failures():
    score = score_rows([
        {"expected_regression": True, "detected_regression": False, "failure_category": "llm_request_failure"},
        {"expected_regression": False, "detected_regression": False, "failure_category": "evaluation_error"},
    ])
    assert score["llm_failure_cases"] == 1
    assert score["evaluation_error_cases"] == 1


def test_evaluate_case_maps_workflow_evidence_to_count_metrics(monkeypatch):
    from sentinel import evaluate
    from sentinel.models import AnalysisResult, GeneratedTest, TestEvidence

    class FakeWorkflow:
        def __init__(self, settings):
            pass

        def run(self, *args, **kwargs):
            return AnalysisResult(
                status="passed", repository="local/fixture", pull_number=1, summary="verified",
                tests=[GeneratedTest(path="tests/generated.py", content="", rationale="case")],
                test_evidence=[
                    TestEvidence(test_index=1, path="tests/generated.py", rationale="case", base_exit_code=1,
                                 head_exit_code=0, classification="REGRESSION"),
                    TestEvidence(test_index=2, path="tests/generated.py", rationale="control", base_exit_code=0,
                                 head_exit_code=0, classification="CONTROL"),
                ], prompt_tokens=10, completion_tokens=5,
            )

    monkeypatch.setattr(evaluate, "get_settings", lambda: SimpleNamespace(model_copy=lambda update: update))
    monkeypatch.setattr(evaluate, "SentinelWorkflow", FakeWorkflow)
    row = evaluate_case({"id": "case", "path": "source.py", "base": "x=1", "head": "x=2",
                         "expected_regression": True,
                         "requirement": "sample"}, "local", 1)
    assert row["tests_generated"] == 1
    assert row["expected_regression"] is True and row["detected_regression"] is True
    assert row["test_repair_limit"] == 0
    assert row["REGRESSION"] == 1 and row["CONTROL"] == 1
    assert row["BAD_TEST_ERROR"] == 0 and row["BAD_ASSERTION"] == 0
    assert row["tokens"] == 15
