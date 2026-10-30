"""Model comparison harness: evaluate test synthesis against known base/head pairs."""
import argparse
import csv
import difflib
import json
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sentinel.agents import AgentEngine
from sentinel.analysis import parse_context
from sentinel.config import get_settings
from sentinel.sandbox import DockerSandbox

ROOT = Path(__file__).resolve().parents[1]


def _write_source(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def evaluate_model(model: str, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    settings = get_settings().model_copy(update={"llm_model": model})
    if not settings.openai_api_key:
        raise RuntimeError("Set OPENAI_API_KEY (and optional OPENAI_BASE_URL) before model evaluation")
    agent = AgentEngine(settings)
    sandbox = DockerSandbox(settings)
    rows = []
    for case in cases:
        before_prompt, before_completion = agent.prompt_tokens, agent.completion_tokens
        before_cost = agent.estimated_cost_usd
        started = time.perf_counter()
        case_dir = ROOT / ".sentinel-work" / "eval" / model.replace("/", "_") / case["id"]
        base_dir, head_dir = case_dir / "base", case_dir / "head"
        base_dir.mkdir(parents=True, exist_ok=True)
        head_dir.mkdir(parents=True, exist_ok=True)
        _write_source(base_dir, case["path"], case["base"])
        _write_source(head_dir, case["path"], case["head"])
        diff = "\n".join(difflib.unified_diff(case["base"].splitlines(), case["head"].splitlines(),
                                                fromfile=f"a/{case['path']}", tofile=f"b/{case['path']}", lineterm=""))
        context = parse_context(head_dir, [case["path"]])
        tests = agent.synthesize_tests(context, diff, case["requirement"])
        test_files = [test.model_dump() for test in tests]
        base_code = head_code = 126
        base_error = head_error = ""
        try:
            if not test_files:
                raise RuntimeError("No tests generated")
            base_result = sandbox.run(base_dir, test_files)
            base_code, base_error = base_result["exit_code"], base_result["output"][-2000:]
            head_result = sandbox.run(head_dir, test_files)
            head_code, head_error = head_result["exit_code"], head_result["output"][-2000:]
        except Exception as exc:
            base_error = head_error = str(exc)
        rows.append({"model": model, "case": case["id"], "tests_generated": len(tests),
                     "head_pass": head_code == 0, "base_failed": base_code != 0,
                     "regression_detected": base_code != 0 and head_code == 0,
                     "base_exit": base_code, "head_exit": head_code,
                     "prompt_tokens": agent.prompt_tokens - before_prompt, "completion_tokens": agent.completion_tokens - before_completion,
                     "estimated_cost_usd": (agent.estimated_cost_usd - before_cost) if agent.estimated_cost_usd is not None and before_cost is not None else None,
                     "duration_seconds": round(time.perf_counter() - started, 3),
                     "failure_category": "none" if head_code == 0 else ("no_tests_generated" if not tests else "test_or_sandbox_failure"),
                     "head_output": head_error, "base_output": base_error})
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    known_costs = [row["estimated_cost_usd"] for row in rows if row["estimated_cost_usd"] is not None]
    return {"cases": count, "tests_generated": sum(row["tests_generated"] > 0 for row in rows),
            "head_pass_rate": round(sum(row["head_pass"] for row in rows) / max(1, count), 3),
            "base_failure_rate": round(sum(row["base_failed"] for row in rows) / max(1, count), 3),
            "regression_detection_rate": round(sum(row["regression_detected"] for row in rows) / max(1, count), 3),
            "median_seconds": round(statistics.median(row["duration_seconds"] for row in rows), 3) if rows else 0,
            "total_estimated_cost_usd": round(sum(known_costs), 6) if known_costs else None,
            "total_prompt_tokens": sum(row["prompt_tokens"] for row in rows),
            "total_completion_tokens": sum(row["completion_tokens"] for row in rows)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", required=True, help="Comma-separated model IDs, evaluated with the same provider endpoint")
    parser.add_argument("--cases", type=Path, default=ROOT / "evals" / "cases.json")
    parser.add_argument("--output", type=Path, default=ROOT / "evals" / "results")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    all_rows, summary = [], {}
    for model in (item.strip() for item in args.models.split(",") if item.strip()):
        rows = evaluate_model(model, cases)
        all_rows.extend(rows)
        summary[model] = summarize(rows)
        print(f"{model}: {json.dumps(summary[model], sort_keys=True)}")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (args.output / f"{stamp}.json").write_text(json.dumps({"summary": summary, "runs": all_rows}, indent=2), encoding="utf-8")
    if all_rows:
        with (args.output / f"{stamp}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(all_rows[0]))
            writer.writeheader()
            writer.writerows(all_rows)


if __name__ == "__main__":
    main()
