from sentinel.evaluate import summarize


def test_evaluation_summary_reports_discrimination_cost_and_latency():
    rows = [
        {"tests_generated": 1, "head_pass": True, "base_failed": True, "regression_detected": True,
         "duration_seconds": 2.0, "estimated_cost_usd": 0.01, "prompt_tokens": 100, "completion_tokens": 40},
        {"tests_generated": 0, "head_pass": False, "base_failed": False, "regression_detected": False,
         "duration_seconds": 4.0, "estimated_cost_usd": None, "prompt_tokens": 50, "completion_tokens": 10},
    ]
    summary = summarize(rows)
    assert summary["regression_detection_rate"] == 0.5
    assert summary["head_pass_rate"] == 0.5
    assert summary["total_estimated_cost_usd"] == 0.01
    assert summary["median_seconds"] == 3.0
