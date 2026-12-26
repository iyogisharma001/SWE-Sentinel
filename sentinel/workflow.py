"""LangGraph pipeline: analyze a PR, synthesize tests, run them on head and base, report evidence.

analyst -> synthesize_tests -> run_sandbox -+-> verify_baseline -> finish
                                 ^          |
                                 |          +-> propose_patch (head tests failed)
                                 +---- retry -+
"""

import logging
import subprocess
import time
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from sentinel.agents import AgentEngine
from sentinel.analysis import (
    changed_lines_from_diff,
    changed_paths_from_diff,
    deterministic_findings,
    parse_context,
)
from sentinel.config import Settings
from sentinel.evidence import (  # noqa: F401 - re-exported for existing importers
    BAD_ASSERTION,
    BAD_TEST_ERROR,
    CONTROL,
    REGRESSION,
    classification_counts,
    classify_generated_test,
    evidence_summary,
    is_test_error_output,
)
from sentinel.findings import review_findings
from sentinel.generated_tests import GeneratedTestRunner, TestRun
from sentinel.models import AnalysisResult, CandidatePatch
from sentinel.observability import tracer
from sentinel.reporting import report_markdown  # noqa: F401 - re-exported for existing importers
from sentinel.sandbox import DockerSandbox

log = logging.getLogger("swe_sentinel.workflow")

MAX_PATCH_ATTEMPTS = 3
# Agent failure categories meaning the model produced nothing usable.
MODEL_FAILURES = frozenset({"llm_parse_failure", "llm_request_failure"})
# Failure categories after which retrying with a production patch cannot help.
_TERMINAL_FAILURES = frozenset({"sandbox_unavailable", "no_tests_generated", "test_code_errors"})


# Keep patched files byte-for-byte: Git for Windows defaults to core.autocrlf=true.
GIT = ["git", "-c", "core.autocrlf=false"]


class WorkflowState(TypedDict, total=False):
    owner: str
    repo: str
    number: int
    sha: str
    diff: str
    root: str
    base_root: str
    requirements: str
    context: dict[str, Any]
    findings: list[Any]
    tests: list[Any]
    output: str
    exit_code: int
    attempts: int
    patch: Any
    status: str
    base_exit_code: int
    delta_detected: bool
    failure_category: str
    sandbox_image_id: str
    existing_suite_exit_code: int
    existing_suite_output: str
    head_test_results: list[dict[str, Any]]
    test_evidence: list[dict[str, Any]]
    test_repair_attempts: list[int]
    harness_fixes_applied: list[str]


def _failure_category(evidence: list[dict[str, Any]]) -> str:
    counts = classification_counts(evidence)
    if counts[REGRESSION]:
        return "none"
    return "generated_tests_failed" if counts[BAD_TEST_ERROR] or counts[BAD_ASSERTION] else "test_not_discriminative"


def _baseline_summary(evidence: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "base_exit_code": 1 if any(item.get("base_exit_code") != 0 for item in evidence) else 0,
        "delta_detected": classification_counts(evidence)[REGRESSION] > 0,
        "failure_category": _failure_category(evidence),
    }


def _patch_paths(diff: str) -> list[str]:
    paths = []
    for line in diff.splitlines():
        if line.startswith(("--- ", "+++ ")):
            raw = line[4:].split("\t", 1)[0]
            if raw != "/dev/null":
                paths.append(raw[2:] if raw.startswith(("a/", "b/")) else raw)
    return paths


def _patch_rejection(paths: list[str], allowed: set[str]) -> str:
    """Return why a candidate patch is not allowed, or an empty string if it is."""
    if not paths or any(path not in allowed for path in paths):
        return "Candidate patch targeted a file outside the changed source files and was rejected."
    if any(
        path.startswith(".github/") or "tests" in Path(path).parts or Path(path).name.startswith("test_")
        for path in paths
    ):
        return "Candidate patch targeted tests or CI configuration and was rejected."
    return ""


class SentinelWorkflow:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.agents = AgentEngine(settings)
        self.sandbox = DockerSandbox(settings)

    @property
    def runner(self) -> GeneratedTestRunner:
        # Built on access so tests can monkeypatch `self.agents` / `self.sandbox` methods.
        return GeneratedTestRunner(self.settings, self.agents, self.sandbox)

    def _build_graph(self):
        graph = StateGraph(WorkflowState)
        graph.add_node("analyst", self._analyst)
        graph.add_node("synthesize_tests", self._synthesize_tests)
        graph.add_node("run_sandbox", self._run)
        graph.add_node("verify_baseline", self._verify_baseline)
        graph.add_node("propose_patch", self._patch)
        graph.add_node("finish", self._finish)
        graph.add_edge(START, "analyst")
        graph.add_edge("analyst", "synthesize_tests")
        graph.add_edge("synthesize_tests", "run_sandbox")
        graph.add_conditional_edges(
            "run_sandbox",
            self._after_run,
            {"repair": "propose_patch", "baseline": "verify_baseline", "finish": "finish"},
        )
        graph.add_conditional_edges("propose_patch", self._after_patch, {"retry": "run_sandbox", "finish": "finish"})
        graph.add_edge("verify_baseline", "finish")
        graph.add_edge("finish", END)
        return graph.compile()

    # --- graph nodes -------------------------------------------------------------------

    def _analyst(self, state: WorkflowState) -> dict[str, Any]:
        paths = changed_paths_from_diff(state["diff"])
        context = parse_context(Path(state["root"]), paths, changed_lines_from_diff(state["diff"]))
        diff = state["diff"]
        findings = review_findings(self.agents.analyze(context, diff, state.get("requirements", "")), diff)
        if not findings:
            findings = review_findings(deterministic_findings(diff, context), diff)
        return {"context": context, "findings": findings, "attempts": 0, "status": "failed", "failure_category": "none"}

    def _synthesize_tests(self, state: WorkflowState) -> dict[str, Any]:
        tests = self.agents.synthesize_tests(state["context"], state["diff"], state.get("requirements", ""))
        return {
            "tests": [
                item.model_copy(update={"path": f"tests/test_sentinel_generated_{state['number']}_{index}.py"})
                for index, item in enumerate(tests, start=1)
            ]
        }

    def _run(self, state: WorkflowState) -> dict[str, Any]:
        """Pre-flight every test, run the existing suite and each test on head, then compare with base."""
        try:
            source = Path(state["root"])
            if not state.get("tests"):
                suite = self.sandbox.run(source, [])
                return {
                    "exit_code": 126,
                    "output": "No executable regression tests were generated.",
                    "failure_category": "no_tests_generated",
                    "existing_suite_exit_code": suite["exit_code"],
                    "existing_suite_output": suite.get("output", ""),
                }
            runner = self.runner
            context = state.get("context", {})
            runs, preflight_failures = runner.preflight(list(state["tests"]), source, context)
            if preflight_failures:
                # Docker is never started unless every generated test passes host validation.
                return self._preflight_failed(runs, preflight_failures)

            suite = self.sandbox.run(source, [])
            for index, run in enumerate(runs):
                runner.run_head(run, source, context, index)
            return self._after_head_runs(state, runs, suite)
        except Exception as exc:
            return {"exit_code": 125, "output": str(exc), "failure_category": "sandbox_unavailable"}

    @staticmethod
    def _preflight_failed(runs: list[TestRun], failures: dict[int, list[str]]) -> dict[str, Any]:
        error_lines = [f"test {index + 1}: {'; '.join(errors)}" for index, errors in failures.items()]
        return {
            "exit_code": 1,
            "output": "Host-side generated-test pre-flight failed:\n" + "\n".join(error_lines),
            "failure_category": "test_code_errors",
            "tests": [run.test for run in runs],
            "test_evidence": GeneratedTestRunner.preflight_evidence(runs, failures),
            "test_repair_attempts": [run.attempts for run in runs],
            "harness_fixes_applied": [fix for run in runs for fix in run.fixes],
        }

    def _after_head_runs(self, state: WorkflowState, runs: list[TestRun], suite: dict[str, Any]) -> dict[str, Any]:
        head_results = [run.head_result(index) for index, run in enumerate(runs)]
        code = 1 if any(run.head_exit_code != 0 for run in runs) else 0
        test_errors_remain = any(is_test_error_output(run.head_exit_code, run.head_output) for run in runs)
        with tracer("sentinel.workflow").start_as_current_span("sandbox.head") as span:
            span.set_attribute("sandbox.exit_code", code)
            span.set_attribute("sandbox.existing_suite_exit_code", suite["exit_code"])
        generated_output = [
            f"[GENERATED TEST {index}] exit={run.head_exit_code}\n{run.head_output}" for index, run in enumerate(runs)
        ]
        output = f"[EXISTING SUITE] exit={suite['exit_code']}\n{suite.get('output', '')}\n\n" + "\n\n".join(
            generated_output
        )
        tests = [run.test for run in runs]
        updates: dict[str, Any] = {
            "exit_code": code,
            "output": output,
            "tests": tests,
            "failure_category": "none" if code == 0 else "generated_tests_failed",
            "sandbox_image_id": suite.get("image_id", self.settings.sandbox_image),
            "existing_suite_exit_code": suite["exit_code"],
            "existing_suite_output": suite.get("output", ""),
            "head_test_results": head_results,
            "test_repair_attempts": [run.attempts for run in runs],
            "harness_fixes_applied": [fix for run in runs for fix in run.fixes],
        }
        if state.get("test_evidence"):
            # A patch retry re-runs head; keep the evidence from the original head/base comparison.
            updates.update(
                test_evidence=state["test_evidence"],
                base_exit_code=state.get("base_exit_code"),
                delta_detected=state.get("delta_detected"),
            )
        elif state.get("base_root"):
            # Compare the repaired tests (not the model's originals) against base.
            updates.update(
                self._verify_baseline({**state, "tests": tests, "head_test_results": head_results, "output": output})
            )
        if test_errors_remain:
            updates["failure_category"] = "test_code_errors"
        return updates

    def _verify_baseline(self, state: WorkflowState) -> dict[str, Any]:
        """Run each generated test on the base revision and classify it against its head result."""
        if state.get("test_evidence"):
            return {**_baseline_summary(state["test_evidence"]), "test_evidence": state["test_evidence"]}
        try:
            runner = self.runner
            tests = list(state.get("tests", []))
            heads = state.get("head_test_results", [])
            saved_attempts = list(state.get("test_repair_attempts", []))
            runs = [
                TestRun.from_state(test, heads[index], saved_attempts[index] if index < len(saved_attempts) else None)
                for index, test in enumerate(tests)
            ]
            head_source = Path(state["root"]) if state.get("root") else None
            evidence, base_outputs = [], []
            for index, run in enumerate(runs, start=1):
                row, base = runner.compare_with_base(
                    run, head_source, Path(state["base_root"]), state.get("context", {}), index
                )
                evidence.append(row)
                base_outputs.append(f"[BASE TEST {index}] exit={base['exit_code']}\n{base.get('output', '')}")
            return {
                **_baseline_summary(evidence),
                "test_evidence": evidence,
                "output": state.get("output", "") + "\n\n" + "\n\n".join(base_outputs),
                "tests": [run.test for run in runs],
                "head_test_results": [run.head_result(index) for index, run in enumerate(runs)],
                "test_repair_attempts": [run.attempts for run in runs],
            }
        except Exception as exc:
            return {
                "base_exit_code": 125,
                "delta_detected": False,
                "failure_category": "baseline_unavailable",
                "output": state.get("output", "") + f"\n\n[BASELINE ERROR] {exc}",
            }

    def _patch(self, state: WorkflowState) -> dict[str, Any]:
        """Ask for a production patch that makes failing head tests pass, and apply it to the temp checkout."""
        attempt = state.get("attempts", 0) + 1
        limit = max(0, min(MAX_PATCH_ATTEMPTS, self.settings.max_repair_attempts))
        if attempt > limit:
            log.warning("Repair limit reached for %s#%s (%s/%s)", state.get("repo"), state.get("number"), limit, limit)
            return {"patch": None}
        log.info("Repair attempt %s/%s for %s#%s", attempt, limit, state.get("repo"), state.get("number"))
        candidate = self.agents.propose_patch(state["context"], state["diff"], state.get("output", ""))
        if not candidate:
            return {"attempts": attempt, "patch": None}
        allowed = {item["path"] for item in state.get("context", {}).get("files", [])}
        if rejection := _patch_rejection(_patch_paths(candidate.diff), allowed):
            return {"attempts": attempt, "output": rejection, "patch": None}
        if error := self._apply_patch(Path(state["root"]), candidate):
            return {"attempts": attempt, "output": error, "patch": None}
        return {"attempts": attempt, "patch": candidate}

    @staticmethod
    def _apply_patch(root: Path, candidate: CandidatePatch) -> str:
        patch_file = root / ".sentinel-candidate.patch"
        # LF only: on Windows, text mode would write CRLF and `git apply` would reject the patch.
        patch_file.write_text(candidate.diff, encoding="utf-8", newline="\n")
        try:
            check = subprocess.run(
                [*GIT, "apply", "--check", str(patch_file)], cwd=root, capture_output=True, text=True, timeout=10
            )
            if check.returncode:
                return f"Patch did not apply cleanly: {check.stderr}"
            subprocess.run(
                [*GIT, "apply", str(patch_file)], cwd=root, check=True, capture_output=True, text=True, timeout=10
            )
            patch_file.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Patch application failed: {exc}"
        return ""

    def _finish(self, state: WorkflowState) -> dict[str, Any]:
        needs_baseline = state.get("base_root") and state.get("head_test_results") and not state.get("test_evidence")
        evidence = self._verify_baseline(state) if needs_baseline else {}
        if state.get("exit_code") == 0 and state.get("patch"):
            return {**evidence, "status": "needs_review"}
        return {**evidence, "status": "passed" if state.get("exit_code") == 0 else "failed"}

    # --- routing -------------------------------------------------------------------------

    def _after_run(self, state: WorkflowState) -> str:
        if state.get("exit_code") == 0:
            return "baseline" if state.get("base_root") else "finish"
        if state.get("failure_category") in _TERMINAL_FAILURES:
            return "finish"
        if state.get("attempts", 0) >= max(0, min(MAX_PATCH_ATTEMPTS, self.settings.max_repair_attempts)):
            return "finish"
        return "repair"

    @staticmethod
    def _after_patch(state: WorkflowState) -> str:
        return "retry" if state.get("patch") else "finish"

    # --- entry point ---------------------------------------------------------------------

    def run(
        self,
        owner: str,
        repo: str,
        number: int,
        sha: str,
        diff: str,
        source_dir: Path,
        *,
        base_dir: Path | None = None,
        requirements: str = "",
    ) -> AnalysisResult:
        started = time.perf_counter()
        initial = {
            "owner": owner,
            "repo": repo,
            "number": number,
            "sha": sha,
            "diff": diff,
            "root": str(source_dir),
            "requirements": requirements,
        }
        if base_dir:
            initial["base_root"] = str(base_dir)
        state = self._build_graph().invoke(initial)
        return self._result(state, owner, repo, number, time.perf_counter() - started)

    def _result(self, state: dict[str, Any], owner: str, repo: str, number: int, elapsed: float) -> AnalysisResult:
        evidence = state.get("test_evidence", [])
        counts = classification_counts(evidence)
        has_model = bool(self.settings.openai_api_key)
        category = state.get("failure_category", "none")
        # A model failure is the root cause even when the fallback smoke test then ran cleanly.
        if self.agents.failure_category in MODEL_FAILURES or category == "none":
            category = self.agents.failure_category
        result = AnalysisResult(
            status=state.get("status", "error"),
            repository=f"{owner}/{repo}",
            pull_number=number,
            summary="",
            findings=state.get("findings", []),
            tests=state.get("tests", []),
            patch=state.get("patch"),
            attempts=state.get("attempts", 0),
            test_output=state.get("output", ""),
            failure_category=category,
            model=self.settings.llm_model if has_model else "deterministic-fallback",
            prompt_tokens=self.agents.prompt_tokens,
            completion_tokens=self.agents.completion_tokens,
            estimated_cost_usd=self.agents.estimated_cost_usd if has_model else None,
            duration_seconds=round(elapsed, 3),
            sandbox_image=state.get("sandbox_image_id", self.settings.sandbox_image),
            base_test_exit_code=state.get("base_exit_code"),
            test_delta_detected=state.get("delta_detected"),
            existing_suite_exit_code=state.get("existing_suite_exit_code"),
            existing_suite_output=state.get("existing_suite_output", ""),
            test_evidence=evidence,
            regression_count=counts[REGRESSION],
            control_count=counts[CONTROL],
            bad_test_count=counts[BAD_TEST_ERROR] + counts[BAD_ASSERTION],
            bad_test_error_count=counts[BAD_TEST_ERROR],
            bad_assertion_count=counts[BAD_ASSERTION],
        )
        result.summary = evidence_summary(result.test_evidence)
        return result
