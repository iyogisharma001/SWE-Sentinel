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
    "case",
    "tests_generated",
    "REGRESSION",
    "CONTROL",
    "BAD_TEST_ERROR",
    "BAD_ASSERTION",
    "duration_seconds",
    "tokens",
    "notes",
]


def _write_source(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def evaluate_case(case: dict[str, Any], model: str, case_number: int) -> dict[str, Any]:
    settings = get_settings().model_copy(update={"llm_model": model})
    workflow = SentinelWorkflow(settings)
    started = time.perf_counter()
    try:
        with TemporaryDirectory(prefix="sentinel-eval-") as directory:
            root = Path(directory)
            base_dir, head_dir = root / "base", root / "head"
            _write_source(base_dir, case["path"], case["base"])
            _write_source(head_dir, case["path"], case["head"])
            diff = "\n".join(
                difflib.unified_diff(
                    case["base"].splitlines(),
                    case["head"].splitlines(),
                    fromfile=f"a/{case['path']}",
                    tofile=f"b/{case['path']}",
                    lineterm="",
                )
            )
            result = workflow.run(
                "local",
                "fixture",
                case_number,
                case["id"],
                diff,
                head_dir,
                base_dir=base_dir,
                requirements=case["requirement"],
            )
        counts = {
            name: sum(item.classification == name for item in result.test_evidence)
            for name in ("REGRESSION", "CONTROL", "BAD_TEST_ERROR", "BAD_ASSERTION")
        }
        elapsed = round(time.perf_counter() - started, 3)
        return {
            "case": case["id"],
            "kind": case.get("kind", "local_fixture"),
            "tests_generated": sum(test.origin == "model" for test in result.tests),
            **counts,
            "duration_seconds": elapsed,
            "tokens": result.prompt_tokens + result.completion_tokens,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "failure_category": result.failure_category,
            "notes": result.summary,
        }
    except Exception as exc:
        return {
            "case": case["id"],
            "kind": case.get("kind", "local_fixture"),
            "tests_generated": 0,
            "REGRESSION": 0,
            "CONTROL": 0,
            "BAD_TEST_ERROR": 0,
            "BAD_ASSERTION": 0,
            "duration_seconds": round(time.perf_counter() - started, 3),
            "tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "failure_category": "evaluation_error",
            "notes": f"Evaluation error: {exc}",
        }


def render_markdown(rows: list[dict[str, Any]], model: str) -> str:
    lines = [
        f"# SWE-Sentinel evaluation: `{model}`",
        "",
        "| Case | Tests generated | REGRESSION | CONTROL | BAD_TEST_ERROR | BAD_ASSERTION "
        "| Duration (s) | Tokens | Notes |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in rows:
        notes = str(row["notes"]).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {row['case']} | {row['tests_generated']} | {row['REGRESSION']} | {row['CONTROL']} | "
            f"{row['BAD_TEST_ERROR']} | {row['BAD_ASSERTION']} | {row['duration_seconds']} | "
            f"{row['tokens']} | {notes} |"
        )
    lines += [
        "",
        "## Metric definitions",
        "",
        "- **Tests generated:** number of generated test artifacts returned for the case.",
        "- **REGRESSION:** generated test fails on base and passes on head; the only category counted as evidence.",
        "- **CONTROL:** generated test passes on both base and head; it does not demonstrate a behavior change.",
        "- **BAD_TEST_ERROR:** generated test has a syntax, import/name, collection, sandbox, or timeout error.",
        "- **BAD_ASSERTION:** an assertion fails on head; these are separate from test-code errors.",
        "- **Duration:** measured wall time for the local analysis, including model and sandbox work.",
        "- **Tokens:** prompt plus completion tokens reported by the configured model API; "
        "zero means usage was not returned or the run failed.",
        "- **Notes:** workflow summary; inspect the JSON report for full per-test evidence and outputs.",
    ]
    return "\n".join(lines) + "\n"


def write_results(rows: list[dict[str, Any]], model: str, output_dir: Path) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path, markdown_path, json_path = (
        output_dir / "results.csv",
        output_dir / "results.md",
        output_dir / "results.json",
    )
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in RESULT_FIELDS} for row in rows)
    markdown_path.write_text(render_markdown(rows, model), encoding="utf-8")
    json_path.write_text(json.dumps({"model": model, "runs": rows}, indent=2), encoding="utf-8")
    return csv_path, markdown_path, json_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", help="Comma-separated model IDs; defaults to LLM_MODEL from settings")
    parser.add_argument("--cases", type=Path, default=ROOT / "evals" / "cases.json")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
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
            rows.append(evaluate_case(case, model, index))
            csv_path, markdown_path, json_path = write_results(rows, model, model_output)
        all_rows.extend(rows)
        print(f"{model}: {len(rows)} fixture cases")
        print(f"CSV: {csv_path.resolve()}")
        print(f"Markdown: {markdown_path.resolve()}")
        print(f"JSON: {json_path.resolve()}")


if __name__ == "__main__":
    main()
