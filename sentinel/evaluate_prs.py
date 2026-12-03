"""Evaluate SWE-Sentinel on real, merged bug-fix pull requests from public GitHub repositories.

Each case is analyzed with the read-only CLI pipeline (no GitHub writes). The headline metric is
the share of bug-fix PRs for which at least one generated test is REGRESSION evidence: it fails
on the PR's base commit and passes on its head commit.

Results are written after every case, so a long run can be stopped and still leave a report.
"""

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any

from sentinel.analyze_pr import analyze_public_pr
from sentinel.evidence import BAD_ASSERTION, BAD_TEST_ERROR, CONTROL, REGRESSION

ROOT = Path(__file__).resolve().parents[1]
FIELDS = [
    "case",
    "expected",
    "regression_found",
    "model_failed",
    "tests_generated",
    REGRESSION,
    CONTROL,
    BAD_TEST_ERROR,
    BAD_ASSERTION,
    "duration_seconds",
    "tokens",
    "failure_category",
    "error",
]


def evaluate_pr(case: dict[str, Any], report_dir: Path) -> dict[str, Any]:
    owner, repo = case["repo"].split("/", 1)
    row: dict[str, Any] = {name: "" for name in FIELDS}
    row.update(case=f"{case['repo']}#{case['pr']}", expected=case.get("expected", "regression"))
    started = time.perf_counter()
    try:
        json_path, _ = analyze_public_pr(owner, repo, int(case["pr"]), report_dir)
        analysis = json.loads(json_path.read_text(encoding="utf-8"))["analysis"]
    except Exception as exc:  # one broken case must not stop the evaluation
        row.update(error=str(exc)[:300], duration_seconds=round(time.perf_counter() - started, 1))
        return row
    counts = {
        name: sum(item["classification"] == name for item in analysis["test_evidence"])
        for name in (REGRESSION, CONTROL, BAD_TEST_ERROR, BAD_ASSERTION)
    }
    fallback = any(test.get("origin") == "fallback" for test in analysis["tests"])
    row.update(
        regression_found=counts[REGRESSION] > 0,
        model_failed=fallback,
        # Only model-written tests count; the fallback smoke test is not synthesis output.
        tests_generated=sum(test.get("origin", "model") == "model" for test in analysis["tests"]),
        **counts,
        duration_seconds=analysis["duration_seconds"],
        tokens=analysis["prompt_tokens"] + analysis["completion_tokens"],
        failure_category=analysis["failure_category"],
    )
    return row


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [row for row in rows if not row["error"]]
    bug_fixes = [row for row in completed if row["expected"] == "regression"]
    controls = [row for row in completed if row["expected"] == "no_regression"]
    durations = [float(row["duration_seconds"]) for row in completed]
    return {
        "cases": len(rows),
        "errored": len(rows) - len(completed),
        "model_failed": sum(bool(row["model_failed"]) for row in completed),
        "bug_fix_prs": len(bug_fixes),
        "bug_fix_prs_with_evidence": sum(bool(row["regression_found"]) for row in bug_fixes),
        "control_prs": len(controls),
        "control_prs_with_false_evidence": sum(bool(row["regression_found"]) for row in controls),
        "generated_tests": sum(int(row["tests_generated"] or 0) for row in completed),
        "bad_tests": sum(int(row[BAD_TEST_ERROR] or 0) + int(row[BAD_ASSERTION] or 0) for row in completed),
        "median_duration_seconds": sorted(durations)[len(durations) // 2] if durations else None,
    }


def render_markdown(rows: list[dict[str, Any]], summary: dict[str, Any], model: str) -> str:
    found, total = summary["bug_fix_prs_with_evidence"], summary["bug_fix_prs"]
    lines = [
        f"# SWE-Sentinel on real bug-fix PRs (`{model}`)",
        "",
        f"**Regression evidence found in {found} of {total} completed bug-fix PRs.**"
        + (f" {summary['errored']} case(s) errored before analysis finished." if summary["errored"] else "")
        + (
            f" The model returned no usable tests for {summary['model_failed']} PR(s)."
            if summary["model_failed"]
            else ""
        ),
        "",
        f"Generated tests: {summary['generated_tests']} ({summary['bad_tests']} broken or wrong). "
        f"Median duration: {summary['median_duration_seconds']}s.",
        "",
        "| PR | Evidence | Tests | REGRESSION | CONTROL | BAD_TEST_ERROR | BAD_ASSERTION | Duration (s) | Notes |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in rows:
        evidence = "error" if row["error"] else ("yes" if row["regression_found"] else "no")
        if row["model_failed"]:
            evidence = "model failed"
        notes = (row["error"] or row["failure_category"]).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {row['case']} | {evidence} | {row['tests_generated']} | {row[REGRESSION]} | {row[CONTROL]} | "
            f"{row[BAD_TEST_ERROR]} | {row[BAD_ASSERTION]} | {row['duration_seconds']} | {notes} |"
        )
    lines += [
        "",
        "Evidence = at least one generated test failed on the PR's base commit and passed on its head commit.",
        "The model sees the full PR diff, including any tests the PR author added.",
    ]
    return "\n".join(lines) + "\n"


def write_results(rows: list[dict[str, Any]], output_dir: Path, model: str) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = summarize(rows)
    (output_dir / "results.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=2), "utf-8")
    with (output_dir / "results.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    (output_dir / "results.md").write_text(render_markdown(rows, summary, model), "utf-8")
    return summary


def main() -> int:
    from sentinel.config import get_settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path, default=ROOT / "evals" / "real_prs.json")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results" / "real-prs")
    parser.add_argument("--limit", type=int, default=0, help="Only run the first N cases")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if args.limit:
        cases = cases[: args.limit]
    model = get_settings().llm_model
    rows: list[dict[str, Any]] = []
    for number, case in enumerate(cases, start=1):
        print(f"[{number}/{len(cases)}] {case['repo']}#{case['pr']} ...", flush=True)
        rows.append(evaluate_pr(case, args.output_dir / "reports"))
        summary = write_results(rows, args.output_dir, model)
        print(
            f"    -> {rows[-1]['error'] or ('evidence' if rows[-1]['regression_found'] else 'no evidence')}", flush=True
        )
    print(f"Regression evidence in {summary['bug_fix_prs_with_evidence']} of {summary['bug_fix_prs']} bug-fix PRs.")
    print(f"Report: {(args.output_dir / 'results.md').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
