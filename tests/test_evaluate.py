import csv
import json
from pathlib import Path
from types import SimpleNamespace

from sentinel.evaluate import evaluate_case, render_markdown, write_results


def test_fixture_list_has_the_five_requested_local_scenarios():
    cases = json.loads((Path(__file__).parents[1] / "evals" / "cases.json").read_text())
    assert len(cases) == 5
    assert [case["kind"] for case in cases] == [
        "simple_bug_fix",
        "simple_bug_fix",
        "incomplete_fix",
        "refactor_no_behavior_change",
        "no_regression_expected",
    ]


def test_evaluation_table_has_requested_fields_and_metric_definitions():
    row = {
        "case": "example",
        "tests_generated": 2,
        "REGRESSION": 1,
        "CONTROL": 1,
        "BAD_TEST_ERROR": 0,
        "BAD_ASSERTION": 0,
        "duration_seconds": 1.25,
        "tokens": 42,
        "notes": "two tests",
        "kind": "fixture",
    }
    markdown = render_markdown([row], "local-model")
    assert (
        "REGRESSION" in markdown
        and "CONTROL" in markdown
        and "BAD_TEST_ERROR" in markdown
        and "BAD_ASSERTION" in markdown
    )
    assert "only category counted as evidence" in markdown
    assert "Tokens" in markdown


def test_evaluation_writes_csv_markdown_and_json(tmp_path):
    row = {
        "case": "example",
        "tests_generated": 1,
        "REGRESSION": 1,
        "CONTROL": 0,
        "BAD_TEST_ERROR": 0,
        "BAD_ASSERTION": 0,
        "duration_seconds": 1.0,
        "tokens": 20,
        "notes": "ok",
    }
    csv_path, markdown_path, json_path = write_results([row], "local", tmp_path)
    with csv_path.open(newline="", encoding="utf-8") as handle:
        saved = next(csv.DictReader(handle))
    assert saved["REGRESSION"] == "1"
    assert saved["BAD_TEST_ERROR"] == "0" and saved["BAD_ASSERTION"] == "0"
    assert "| example |" in markdown_path.read_text(encoding="utf-8")
    assert json.loads(json_path.read_text(encoding="utf-8"))["runs"][0]["tokens"] == 20


def test_evaluate_case_maps_workflow_evidence_to_count_metrics(monkeypatch):
    from sentinel import evaluate
    from sentinel.models import AnalysisResult, GeneratedTest, TestEvidence

    class FakeWorkflow:
        def __init__(self, settings):
            pass

        def run(self, *args, **kwargs):
            return AnalysisResult(
                status="passed",
                repository="local/fixture",
                pull_number=1,
                summary="verified",
                tests=[GeneratedTest(path="tests/generated.py", content="", rationale="case")],
                test_evidence=[
                    TestEvidence(
                        test_index=1,
                        path="tests/generated.py",
                        rationale="case",
                        base_exit_code=1,
                        head_exit_code=0,
                        classification="REGRESSION",
                    ),
                    TestEvidence(
                        test_index=2,
                        path="tests/generated.py",
                        rationale="control",
                        base_exit_code=0,
                        head_exit_code=0,
                        classification="CONTROL",
                    ),
                ],
                prompt_tokens=10,
                completion_tokens=5,
            )

    monkeypatch.setattr(evaluate, "get_settings", lambda: SimpleNamespace(model_copy=lambda update: update))
    monkeypatch.setattr(evaluate, "SentinelWorkflow", FakeWorkflow)
    row = evaluate_case(
        {"id": "case", "path": "source.py", "base": "x=1", "head": "x=2", "requirement": "sample"}, "local", 1
    )
    assert row["tests_generated"] == 1
    assert row["REGRESSION"] == 1 and row["CONTROL"] == 1
    assert row["BAD_TEST_ERROR"] == 0 and row["BAD_ASSERTION"] == 0
    assert row["tokens"] == 15
