import json

from sentinel import evaluate_prs


def _row(case, expected="regression", found=False, error="", model_failed=False, **counts):
    row = {name: "" for name in evaluate_prs.FIELDS}
    row.update(case=case, expected=expected, error=error)
    if not error:
        row.update(
            regression_found=found,
            model_failed=model_failed,
            tests_generated=counts.get("tests", 1),
            duration_seconds=counts.get("s", 10),
            REGRESSION=int(found),
            CONTROL=0,
            BAD_TEST_ERROR=counts.get("bad", 0),
            BAD_ASSERTION=0,
            failure_category="none" if found else "test_not_discriminative",
        )
    return row


def test_summary_counts_only_completed_bug_fix_prs_and_flags_false_evidence():
    rows = [
        _row("a#1", found=True, s=30),
        _row("a#2", found=False, bad=2, s=10),
        _row("a#4", found=False, model_failed=True, tests=0, s=40),
        _row("a#3", error="network down"),
        _row("b#1", expected="no_regression", found=True, s=20),
    ]

    summary = evaluate_prs.summarize(rows)

    assert summary["bug_fix_prs"] == 3 and summary["bug_fix_prs_with_evidence"] == 1
    assert summary["model_failed"] == 1
    assert summary["errored"] == 1
    assert summary["control_prs_with_false_evidence"] == 1
    assert summary["bad_tests"] == 2
    assert summary["median_duration_seconds"] == 30.0


def test_failed_case_is_recorded_and_results_are_written(monkeypatch, tmp_path):
    def analyze(owner, repo, number, report_dir):
        if number == 2:
            raise RuntimeError("archive too large")
        path = tmp_path / f"{number}.json"
        evidence = [{"classification": "REGRESSION"}, {"classification": "CONTROL"}]
        tests = [{"origin": "model"}, {}]
        path.write_text(
            json.dumps(
                {
                    "analysis": {
                        "test_evidence": evidence,
                        "tests": tests,
                        "duration_seconds": 5,
                        "prompt_tokens": 3,
                        "completion_tokens": 4,
                        "failure_category": "none",
                    }
                }
            )
        )
        return path, None

    monkeypatch.setattr(evaluate_prs, "analyze_public_pr", analyze)
    rows = [evaluate_prs.evaluate_pr({"repo": "o/r", "pr": n}, tmp_path) for n in (1, 2)]
    summary = evaluate_prs.write_results(rows, tmp_path / "out", "test-model")

    assert rows[0]["regression_found"] is True and rows[0]["tokens"] == 7
    assert rows[1]["error"] == "archive too large"
    report = (tmp_path / "out" / "results.md").read_text(encoding="utf-8")
    assert "**Regression evidence found in 1 of 1 completed bug-fix PRs.** 1 case(s) errored" in report
    assert summary["cases"] == 2
    assert (tmp_path / "out" / "results.csv").read_text(encoding="utf-8").startswith("case,expected,")
