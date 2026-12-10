"""Run local base/head fixtures through SWE-Sentinel and write a compact evaluation report."""

import argparse
import csv
import difflib
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from sentinel.config import get_settings
from sentinel.workflow import SentinelWorkflow

ROOT = Path(__file__).resolve().parents[1]
RESULT_FIELDS = [
    "model", "failure_category", "test_repair_limit",
    "case", "expected_regression", "detected_regression", "tests_generated",
    "REGRESSION", "CONTROL", "BAD_TEST_ERROR", "BAD_ASSERTION",
    "duration_seconds", "tokens", "prompt_tokens", "completion_tokens", "notes",
]


def _write_source(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def evaluate_case(case: dict[str, Any], model: str, case_number: int,
                  test_repair_limit: int | None = None) -> dict[str, Any]:
    updates = {"llm_model": model, "max_repair_attempts": 0}
    if test_repair_limit is not None:
        updates["max_test_repair_attempts"] = max(0, min(5, test_repair_limit))
    settings = get_settings().model_copy(update=updates)
    active_test_repair_limit = getattr(settings, "max_test_repair_attempts", 0)
    workflow = SentinelWorkflow(settings)
    started = time.perf_counter()
    try:
        with TemporaryDirectory(prefix="sentinel-eval-") as directory:
            root = Path(directory)
            base_dir, head_dir = root / "base", root / "head"
            _write_source(base_dir, case["path"], case["base"])
            _write_source(head_dir, case["path"], case["head"])
            diff = "\n".join(difflib.unified_diff(
                case["base"].splitlines(), case["head"].splitlines(),
                fromfile=f"a/{case['path']}", tofile=f"b/{case['path']}", lineterm="",
            ))
            result = workflow.run("local", "fixture", case_number, case["id"], diff, head_dir,
                                  base_dir=base_dir, requirements=case["requirement"])
        counts = {name: sum(item.classification == name for item in result.test_evidence)
                  for name in ("REGRESSION", "CONTROL", "BAD_TEST_ERROR", "BAD_ASSERTION")}
        expected = bool(case["expected_regression"])
        detected = counts["REGRESSION"] > 0
        elapsed = round(time.perf_counter() - started, 3)
        return {
            "model": model, "case": case["id"], "kind": case.get("kind", "local_fixture"),
            "test_repair_limit": active_test_repair_limit,
            "expected_regression": expected, "detected_regression": detected,
            "tests_generated": len(result.tests), **counts,
            "duration_seconds": elapsed,
            "tokens": result.prompt_tokens + result.completion_tokens,
            "prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens,
            "failure_category": result.failure_category,
            "test_output": result.test_output[-30_000:],
            "generated_tests": [item.model_dump(mode="json") for item in result.tests],
            "test_evidence": [item.model_dump(mode="json") for item in result.test_evidence],
            "notes": result.summary,
        }
    except Exception as exc:
        return {
            "model": model, "case": case["id"], "kind": case.get("kind", "local_fixture"),
            "test_repair_limit": active_test_repair_limit,
            "expected_regression": bool(case.get("expected_regression", False)),
            "detected_regression": False,
            "tests_generated": 0, "REGRESSION": 0, "CONTROL": 0, "BAD_TEST_ERROR": 0, "BAD_ASSERTION": 0,
            "duration_seconds": round(time.perf_counter() - started, 3), "tokens": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "failure_category": "evaluation_error",
            "notes": f"Evaluation error: {exc}",
        }


def score_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Score case-level regression decisions and generated-test execution quality."""
    tp = sum(bool(row.get("expected_regression")) and bool(row.get("detected_regression")) for row in rows)
    fp = sum(not bool(row.get("expected_regression")) and bool(row.get("detected_regression")) for row in rows)
    fn = sum(bool(row.get("expected_regression")) and not bool(row.get("detected_regression")) for row in rows)
    tn = sum(not bool(row.get("expected_regression")) and not bool(row.get("detected_regression")) for row in rows)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    specificity = tn / (tn + fp) if tn + fp else None
    f1 = (2 * precision * recall / (precision + recall)) if precision is not None and recall is not None and precision + recall else None
    total_tests = sum(int(row.get("tests_generated", 0)) for row in rows)
    bad_tests = sum(int(row.get("BAD_TEST_ERROR", 0)) + int(row.get("BAD_ASSERTION", 0)) for row in rows)
    return {
        "cases": len(rows), "true_positive": tp, "false_positive": fp,
        "false_negative": fn, "true_negative": tn,
        "precision": precision, "recall": recall, "specificity": specificity, "f1": f1,
        "tests_generated": total_tests,
        "bad_test_rate": bad_tests / total_tests if total_tests else None,
        "regression_evidence_tests": sum(int(row.get("REGRESSION", 0)) for row in rows),
        "evaluation_error_cases": sum(row.get("failure_category") == "evaluation_error" for row in rows),
        "llm_request_failure_cases": sum(row.get("failure_category") == "llm_request_failure" for row in rows),
        "llm_failure_cases": sum(row.get("failure_category") in {"llm_request_failure", "llm_parse_failure"} for row in rows),
    }


def _percentage(value: Any) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def render_markdown(rows: list[dict[str, Any]], model: str) -> str:
    score = score_rows(rows)
    lines = [f"# SWE-Sentinel evaluation: `{model}`", "",
             "## Case-level score", "",
             "| Cases | Precision | Recall | Specificity | F1 | Bad-test rate | TP | FP | FN | TN |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
             f"| {score['cases']} | {_percentage(score['precision'])} | {_percentage(score['recall'])} | "
             f"{_percentage(score['specificity'])} | {_percentage(score['f1'])} | {_percentage(score['bad_test_rate'])} | "
             f"{score['true_positive']} | {score['false_positive']} | {score['false_negative']} | {score['true_negative']} |",
             "", "## Per-case results", "",
             "| Case | Expected regression | Detected | Failure category | Tests generated | REGRESSION | CONTROL | BAD_TEST_ERROR | BAD_ASSERTION | Duration (s) | Tokens | Notes |",
             "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for row in rows:
        notes = str(row["notes"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {row['case']} | {row.get('expected_regression', 'unknown')} | "
                     f"{row.get('detected_regression', False)} | {row.get('failure_category', '')} | "
                     f"{row['tests_generated']} | {row['REGRESSION']} | {row['CONTROL']} | "
                     f"{row['BAD_TEST_ERROR']} | {row['BAD_ASSERTION']} | {row['duration_seconds']} | {row['tokens']} | {notes} |")
    lines += ["", "## Metric definitions", "",
              "- **Tests generated:** number of generated test artifacts returned for the case.",
              "- **REGRESSION:** generated test fails on base and passes on head; the only category counted as evidence.",
              "- **CONTROL:** generated test passes on both base and head; it does not demonstrate a behavior change.",
              "- **BAD_TEST_ERROR:** generated test has a syntax, import/name, collection, sandbox, or timeout error.",
              "- **BAD_ASSERTION:** an assertion fails on head; these are separate from test-code errors.",
              "- **Duration:** measured wall time for the local analysis, including model and sandbox work.",
              "- **Tokens:** prompt plus completion tokens reported by the configured model API; zero means usage was not returned or the run failed.",
              "- **Case-level metrics:** a case is detected when at least one generated test is classified REGRESSION; expected labels are maintained with the fixture.",
              "- **Precision/recall/F1:** compare case-level detections with fixture labels; these scores describe this fixture set only.",
              "- **Bad-test rate:** (BAD_TEST_ERROR + BAD_ASSERTION) divided by generated tests; zero generated tests yields n/a.",
              "- **LLM request failures:** cases where the model did not return usable artifacts before its configured timeout.",
              "- **Notes:** workflow summary; inspect the JSON report for full per-test evidence and outputs."]
    return "\n".join(lines) + "\n"


def write_results(rows: list[dict[str, Any]], model: str, output_dir: Path) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path, markdown_path, json_path = (output_dir / "results.csv", output_dir / "results.md", output_dir / "results.json")
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in RESULT_FIELDS} for row in rows)
    markdown_path.write_text(render_markdown(rows, model), encoding="utf-8")
    json_path.write_text(json.dumps({"model": model, "summary": score_rows(rows), "runs": rows}, indent=2), encoding="utf-8")
    return csv_path, markdown_path, json_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", help="Comma-separated model IDs; defaults to LLM_MODEL from settings")
    parser.add_argument("--cases", type=Path, default=ROOT / "evals" / "cases.json")
    parser.add_argument("--limit", type=int, help="Run only the first N cases (useful for a quick smoke evaluation)")
    parser.add_argument("--test-repair-attempts", type=int,
                        help="Override the per-test repair cap for a generation-focused benchmark")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        parser.error("--cases must contain a non-empty JSON array")
    for case in cases:
        if not isinstance(case.get("expected_regression"), bool):
            parser.error(f"Case {case.get('id', '<unknown>')!r} must set boolean expected_regression")
    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit must be greater than zero")
        cases = cases[:args.limit]
    if args.test_repair_attempts is not None and args.test_repair_attempts < 0:
        parser.error("--test-repair-attempts cannot be negative")
    settings = get_settings()
    models = [item.strip() for item in args.models.split(",") if item.strip()] if args.models else [settings.llm_model]
    all_rows = []
    for model in models:
        model_output = args.output_dir
        if len(models) > 1:
            safe_model = "".join(character if character.isalnum() or character in "-_" else "_" for character in model)
            model_output = args.output_dir / safe_model
        rows = []
        for index, case in enumerate(cases, start=1):
            rows.append(evaluate_case(case, model, index, args.test_repair_attempts))
            csv_path, markdown_path, json_path = write_results(rows, model, model_output)
        all_rows.extend(rows)
        print(f"{model}: {len(rows)} fixture cases")
        score = score_rows(rows)
        print(f"Case-level precision={_percentage(score['precision'])}, recall={_percentage(score['recall'])}, "
              f"F1={_percentage(score['f1'])}, bad-test rate={_percentage(score['bad_test_rate'])}")
        print(f"CSV: {csv_path.resolve()}")
        print(f"Markdown: {markdown_path.resolve()}")
        print(f"JSON: {json_path.resolve()}")


if __name__ == "__main__":
    main()
