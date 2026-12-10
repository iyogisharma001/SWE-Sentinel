import logging
import subprocess
import time
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from sentinel.agents import AgentEngine
from sentinel.analysis import changed_paths_from_diff, deterministic_findings, parse_context
from sentinel.config import Settings
from sentinel.models import AnalysisResult, TestEvidence
from sentinel.observability import tracer
from sentinel.sandbox import DockerSandbox
from sentinel.test_harness import prepare_generated_test

log = logging.getLogger("swe_sentinel.workflow")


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


class SentinelWorkflow:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.agents = AgentEngine(settings)
        self.sandbox = DockerSandbox(settings)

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
        graph.add_conditional_edges("run_sandbox", self._after_run, {"repair": "propose_patch", "baseline": "verify_baseline", "finish": "finish"})
        graph.add_conditional_edges("propose_patch", self._after_patch, {"retry": "run_sandbox", "finish": "finish"})
        graph.add_edge("verify_baseline", "finish")
        graph.add_edge("finish", END)
        return graph.compile()

    def _analyst(self, state: WorkflowState) -> dict[str, Any]:
        paths = changed_paths_from_diff(state["diff"])
        context = parse_context(Path(state["root"]), paths)
        findings = self.agents.analyze(context, state["diff"], state.get("requirements", ""))
        if not findings:
            findings = deterministic_findings(state["diff"], context)
        return {"context": context, "findings": findings, "attempts": 0, "status": "failed", "failure_category": "none"}

    def _synthesize_tests(self, state: WorkflowState) -> dict[str, Any]:
        tests = self.agents.synthesize_tests(state["context"], state["diff"], state.get("requirements", ""))
        tests = [item.model_copy(update={"path": f"tests/test_sentinel_generated_{state['number']}_{index}.py"})
                 for index, item in enumerate(tests, start=1)]
        return {"tests": tests}

    @staticmethod
    def _sandbox_test(test: Any) -> dict[str, str]:
        return {"path": test.path, "content": test.content}

    def _repair_generated_test(self, test: Any, trace: str, source: Path, context: dict[str, Any],
                               test_index: int, attempt_start: int = 1,
                               initial_errors: list[str] | None = None) -> tuple[Any, int, list[str], list[str]]:
        limit = max(0, min(5, self.settings.max_test_repair_attempts))
        repair_attempts = 0
        all_fixes = list(test.harness_fixes_applied)
        errors: list[str] = list(initial_errors or [])
        current = test
        for attempt in range(attempt_start, limit + 1):
            repair_attempts += 1
            log.warning("TEST-REPAIR attempt %s/%s for generated test %s", attempt, limit, test_index)
            repaired = self.agents.repair_test(current, trace)
            if repaired is None:
                errors = ["The model did not return a corrected pytest test."]
                break
            current = current.model_copy(update={"imports": repaired.imports, "test_code": repaired.test_code})
            current, errors = prepare_generated_test(current, source, context)
            all_fixes.extend(fix for fix in current.harness_fixes_applied if fix not in all_fixes)
            if not errors:
                break
            trace = "Host pre-flight validation errors:\n" + "\n".join(errors) + "\n\nCorrected test code:\n" + current.content
        return current, repair_attempts, all_fixes, errors

    def _run(self, state: WorkflowState) -> dict[str, Any]:
        try:
            if not state.get("tests"):
                suite = self.sandbox.run(Path(state["root"]), [])
                return {"exit_code": 126, "output": "No executable regression tests were generated.",
                        "failure_category": "no_tests_generated", "existing_suite_exit_code": suite["exit_code"],
                        "existing_suite_output": suite.get("output", "")}
            source = Path(state["root"])
            context = state.get("context", {})
            tests = list(state["tests"])
            repair_attempts = [0] * len(tests)
            fixes_by_test: list[list[str]] = [[] for _ in tests]
            preflight_errors: dict[int, list[str]] = {}
            # Validate every generated test before the first Docker invocation, including the existing suite.
            for index, test in enumerate(tests):
                tests[index], errors = prepare_generated_test(test, source, context)
                fixes_by_test[index] = list(tests[index].harness_fixes_applied)
                if errors:
                    tests[index], repair_attempts[index], fixes_by_test[index], errors = self._repair_generated_test(
                        tests[index], "Host pre-flight validation errors:\n" + "\n".join(errors) +
                        "\n\nGenerated test code:\n" + tests[index].content,
                        source, context, index + 1, initial_errors=errors,
                    )
                if errors:
                    preflight_errors[index] = errors
            if preflight_errors:
                evidence = []
                for index, test in enumerate(tests):
                    category = "BAD_TEST_ERROR" if index in preflight_errors else "UNVERIFIED"
                    evidence.append(TestEvidence(
                        test_index=index + 1, path=test.path, rationale=test.rationale,
                        classification=category, harness_fixes_applied=fixes_by_test[index],
                        test_repair_attempts=repair_attempts[index],
                        detail="; ".join(preflight_errors.get(index, ["Skipped because another test failed pre-flight validation."])),
                    ).model_dump())
                error_lines = [f"test {index + 1}: {'; '.join(errors)}" for index, errors in preflight_errors.items()]
                return {"exit_code": 1, "output": "Host-side generated-test pre-flight failed:\n" + "\n".join(error_lines),
                        "failure_category": "test_code_errors", "tests": tests, "test_evidence": evidence,
                        "test_repair_attempts": repair_attempts, "harness_fixes_applied": [fix for group in fixes_by_test for fix in group]}

            # Only after all generated tests pass host validation do we start Docker.
            suite = self.sandbox.run(source, [])
            head_test_results = []
            generated_output = []
            for index, test in enumerate(tests):
                result = self.sandbox.run(source, [self._sandbox_test(test)], test_target=test.path)
                while is_test_error_output(result["exit_code"], result.get("output", "")):
                    if repair_attempts[index] >= max(0, min(5, self.settings.max_test_repair_attempts)):
                        break
                    trace = result.get("output", "")
                    tests[index], repair_count, repair_fixes, errors = self._repair_generated_test(
                        test, trace, source, context, index + 1,
                        attempt_start=repair_attempts[index] + 1,
                    )
                    repair_attempts[index] += repair_count
                    fixes_by_test[index] = list(dict.fromkeys([*fixes_by_test[index], *repair_fixes]))
                    if errors:
                        result = {"exit_code": 1, "output": "Host-side test-repair validation failed:\n" + "\n".join(errors)}
                        break
                    test = tests[index]
                    result = self.sandbox.run(source, [self._sandbox_test(test)], test_target=test.path)
                head_test_results.append({"test_index": index, "head_exit_code": result["exit_code"],
                                          "output": result.get("output", ""),
                                          "test_repair_attempts": repair_attempts[index],
                                          "harness_fixes_applied": fixes_by_test[index]})
                generated_output.append(f"[GENERATED TEST {index}] exit={result['exit_code']}\n{result.get('output', '')}")
            failed = any(item["head_exit_code"] != 0 for item in head_test_results)
            code = 1 if failed else 0
            dependency_setup_failed = any(
                "[DEPENDENCY_SETUP_ERROR]" in item.get("output", "") for item in head_test_results
            )
            test_errors_remain = any(is_test_error_output(item["head_exit_code"], item.get("output", ""))
                                     for item in head_test_results)
            with tracer("sentinel.workflow").start_as_current_span("sandbox.head") as span:
                span.set_attribute("sandbox.exit_code", code)
                span.set_attribute("sandbox.existing_suite_exit_code", suite["exit_code"])
            failure = ("none" if code == 0 else "sandbox_unavailable" if dependency_setup_failed else
                       "test_code_errors" if test_errors_remain else "generated_tests_failed")
            output = (f"[EXISTING SUITE] exit={suite['exit_code']}\n{suite.get('output', '')}\n\n" +
                      "\n\n".join(generated_output))
            updates = {"exit_code": code, "output": output, "failure_category": failure, "tests": tests,
                       "sandbox_image_id": suite.get("image_id", self.settings.sandbox_image),
                       "existing_suite_exit_code": suite["exit_code"], "existing_suite_output": suite.get("output", ""),
                       "head_test_results": head_test_results, "test_repair_attempts": repair_attempts,
                       "harness_fixes_applied": [fix for group in fixes_by_test for fix in group]}
            if state.get("test_evidence"):
                updates["test_evidence"] = state["test_evidence"]
                updates["base_exit_code"] = state.get("base_exit_code")
                updates["delta_detected"] = state.get("delta_detected")
            elif state.get("base_root"):
                updates.update(self._verify_baseline({**state, "tests": tests,
                                                      "head_test_results": head_test_results, "output": output}))
            if test_errors_remain:
                updates["failure_category"] = "test_code_errors"
            return updates
        except Exception as exc:
            return {"exit_code": 125, "output": str(exc), "failure_category": "sandbox_unavailable"}

    def _after_run(self, state: WorkflowState) -> str:
        if state.get("exit_code") == 0:
            return "baseline" if state.get("base_root") else "finish"
        if state.get("failure_category") in {"sandbox_unavailable", "no_tests_generated", "test_code_errors"}:
            return "finish"
        if state.get("attempts", 0) >= max(0, min(3, self.settings.max_repair_attempts)):
            return "finish"
        return "repair"

    @staticmethod
    def _after_patch(state: WorkflowState) -> str:
        return "retry" if state.get("patch") else "finish"

    def _verify_baseline(self, state: WorkflowState) -> dict[str, Any]:
        if state.get("test_evidence"):
            evidence = state["test_evidence"]
            regressions = sum(item.get("classification") == "REGRESSION" for item in evidence)
            base_failed = any(item.get("base_exit_code") != 0 for item in evidence)
            has_bad = any(item.get("classification", "").startswith("BAD_") for item in evidence)
            detected = regressions > 0
            return {"base_exit_code": 1 if base_failed else 0, "delta_detected": detected,
                    "failure_category": "none" if detected else ("generated_tests_failed" if has_bad else "test_not_discriminative"),
                    "test_evidence": evidence}
        try:
            evidence = []
            base_outputs = []
            tests = list(state.get("tests", []))
            head_results = [dict(item) for item in state.get("head_test_results", [])]
            repair_attempts = list(state.get("test_repair_attempts", []))
            while len(repair_attempts) < len(tests):
                position = len(repair_attempts)
                saved = head_results[position] if position < len(head_results) else {}
                repair_attempts.append(saved.get("test_repair_attempts", 0))
            for index, test in enumerate(tests, start=1):
                base = self.sandbox.run(Path(state["base_root"]), [self._sandbox_test(test)], test_target=test.path)
                head = head_results[index - 1]
                head_code = head.get("head_exit_code", head.get("exit_code", 125))
                attempts = repair_attempts[index - 1] if index <= len(repair_attempts) else head.get("test_repair_attempts", 0)
                fixes = list(head.get("harness_fixes_applied", []))
                limit = max(0, min(5, self.settings.max_test_repair_attempts))
                while (attempts < limit and (
                        is_test_error_output(base["exit_code"], base.get("output", ""))
                        or is_test_error_output(head_code, head.get("output", "")))):
                    trace = (head.get("output", "") if is_test_error_output(head_code, head.get("output", ""))
                             else base.get("output", ""))
                    repaired, count, repair_fixes, errors = self._repair_generated_test(
                        test, trace, Path(state["root"]), state.get("context", {}), index,
                        attempt_start=attempts + 1,
                    )
                    attempts += count
                    fixes = list(dict.fromkeys([*fixes, *repair_fixes]))
                    if errors:
                        break
                    test = repaired
                    tests[index - 1] = test
                    head = self.sandbox.run(Path(state["root"]), [self._sandbox_test(test)], test_target=test.path)
                    base = self.sandbox.run(Path(state["base_root"]), [self._sandbox_test(test)], test_target=test.path)
                    head_code = head["exit_code"]
                    head = {**head, "head_exit_code": head_code}
                if index <= len(head_results):
                    head_results[index - 1] = {
                        **head, "test_index": index - 1, "head_exit_code": head_code,
                        "output": head.get("output", ""), "test_repair_attempts": attempts,
                        "harness_fixes_applied": fixes,
                    }
                    head = head_results[index - 1]
                repair_attempts[index - 1] = attempts
                base_code, head_code = base["exit_code"], head.get("head_exit_code", head.get("exit_code", 125))
                trace = f"{base.get('output', '')}\n{head.get('output', '')}"
                classification = classify_generated_test(base_code, head_code, trace)
                evidence.append(TestEvidence(test_index=index, path=test.path, rationale=test.rationale,
                                             base_exit_code=base_code, head_exit_code=head_code,
                                             classification=classification,
                                             harness_fixes_applied=head.get("harness_fixes_applied", []),
                                             test_repair_attempts=head.get("test_repair_attempts", 0),
                                             detail=trace[-2000:] if classification.startswith("BAD_") else "",
                                             base_output=base.get("output", ""),
                                             head_output=head.get("output", "")).model_dump())
                base_outputs.append(f"[BASE TEST {index}] exit={base_code}\n{base.get('output', '')}")
            regression_count = sum(item["classification"] == "REGRESSION" for item in evidence)
            detected = regression_count > 0
            base_failed = any(item["base_exit_code"] != 0 for item in evidence)
            has_bad_tests = any(item["classification"].startswith("BAD_") for item in evidence)
            failure = "none" if detected else ("generated_tests_failed" if has_bad_tests else "test_not_discriminative")
            output = state.get("output", "") + "\n\n" + "\n\n".join(base_outputs)
            return {"base_exit_code": 1 if base_failed else 0, "delta_detected": detected, "failure_category": failure,
                    "output": output, "test_evidence": evidence, "tests": tests,
                    "head_test_results": head_results, "test_repair_attempts": repair_attempts}
        except Exception as exc:
            return {"base_exit_code": 125, "delta_detected": False, "failure_category": "baseline_unavailable", "output": state.get("output", "") + f"\n\n[BASELINE ERROR] {exc}"}

    def _patch(self, state: WorkflowState) -> dict[str, Any]:
        attempt = state.get("attempts", 0) + 1
        limit = max(0, min(3, self.settings.max_repair_attempts))
        if attempt > limit:
            log.warning("Repair limit reached for %s#%s (%s/%s)", state.get("repo"), state.get("number"), limit, limit)
            return {"patch": None}
        log.info("Repair attempt %s/%s for %s#%s", attempt, limit, state.get("repo"), state.get("number"))
        candidate = self.agents.propose_patch(state["context"], state["diff"], state.get("output", ""))
        if not candidate:
            return {"attempts": attempt, "patch": None}
        allowed = {item["path"] for item in state.get("context", {}).get("files", [])}
        patch_paths = []
        for line in candidate.diff.splitlines():
            if line.startswith(("--- ", "+++ ")):
                raw = line[4:].split("\t", 1)[0]
                if raw == "/dev/null":
                    continue
                raw = raw[2:] if raw.startswith(("a/", "b/")) else raw
                patch_paths.append(raw)
        if not patch_paths or any(path not in allowed for path in patch_paths):
            return {"attempts": attempt, "output": "Candidate patch targeted a file outside the changed source files and was rejected.", "patch": None}
        if any(path.startswith(".github/") or "tests" in Path(path).parts or Path(path).name.startswith("test_") for path in patch_paths):
            return {"attempts": attempt, "output": "Candidate patch targeted tests or CI configuration and was rejected.", "patch": None}
        root = Path(state["root"])
        patch_file = root / ".sentinel-candidate.patch"
        patch_file.write_text(candidate.diff, encoding="utf-8")
        try:
            applied = subprocess.run(["git", "apply", "--check", str(patch_file)], cwd=root, capture_output=True, text=True, timeout=10)
            if applied.returncode:
                return {"attempts": attempt, "output": f"Patch did not apply cleanly: {applied.stderr}", "patch": None}
            subprocess.run(["git", "apply", str(patch_file)], cwd=root, check=True, capture_output=True, text=True, timeout=10)
            patch_file.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"attempts": attempt, "output": f"Patch application failed: {exc}", "patch": None}
        return {"attempts": attempt, "patch": candidate}

    def _finish(self, state: WorkflowState) -> dict[str, Any]:
        if state.get("base_root") and state.get("head_test_results") and not state.get("test_evidence"):
            evidence = self._verify_baseline(state)
        else:
            evidence = {}
        if state.get("exit_code") == 0 and state.get("patch"):
            return {**evidence, "status": "needs_review"}
        return {**evidence, "status": "passed" if state.get("exit_code") == 0 else "failed"}

    def run(self, owner: str, repo: str, number: int, sha: str, diff: str, source_dir: Path, *, base_dir: Path | None = None, requirements: str = "") -> AnalysisResult:
        started = time.perf_counter()
        initial = {"owner": owner, "repo": repo, "number": number, "sha": sha, "diff": diff, "root": str(source_dir), "requirements": requirements}
        if base_dir:
            initial["base_root"] = str(base_dir)
        state = self._build_graph().invoke(initial)
        status = state.get("status", "error")
        failure_category = state.get("failure_category", "none")
        if (self.agents.failure_category != "none" and
                failure_category in {"none", "test_not_discriminative"}):
            failure_category = self.agents.failure_category
        result = AnalysisResult(status=status, repository=f"{owner}/{repo}", pull_number=number, summary="",
                              findings=state.get("findings", []), tests=state.get("tests", []), patch=state.get("patch"),
                              attempts=state.get("attempts", 0), test_output=state.get("output", ""),
                              failure_category=failure_category, model=self.settings.llm_model if self.settings.openai_api_key else "deterministic-fallback",
                              prompt_tokens=self.agents.prompt_tokens, completion_tokens=self.agents.completion_tokens,
                              estimated_cost_usd=self.agents.estimated_cost_usd if self.settings.openai_api_key else None,
                              duration_seconds=round(time.perf_counter() - started, 3), sandbox_image=state.get("sandbox_image_id", self.settings.sandbox_image),
                              base_test_exit_code=state.get("base_exit_code"), test_delta_detected=state.get("delta_detected"),
                              existing_suite_exit_code=state.get("existing_suite_exit_code"),
                              existing_suite_output=state.get("existing_suite_output", ""),
                              test_evidence=state.get("test_evidence", []),
                              regression_count=sum(item.get("classification") == "REGRESSION" for item in state.get("test_evidence", [])),
                              control_count=sum(item.get("classification") == "CONTROL" for item in state.get("test_evidence", [])),
                              bad_test_count=sum(item.get("classification", "").startswith("BAD_") for item in state.get("test_evidence", [])),
                              bad_test_error_count=sum(item.get("classification") == "BAD_TEST_ERROR" for item in state.get("test_evidence", [])),
                              bad_assertion_count=sum(item.get("classification") == "BAD_ASSERTION" for item in state.get("test_evidence", [])))
        result.summary = evidence_summary(result.test_evidence)
        return result


def report_markdown(result: AnalysisResult, review_url: str = "") -> str:
    lines = ["## SWE-Sentinel analysis", "", f"**Status:** `{result.status}`", "", "### Evidence summary", "",
             evidence_summary(result.test_evidence)]
    lines += ["", "### Generated tests"]
    lines.extend([f"- `{test.path}` — {test.rationale}" for test in result.tests] or ["- No tests could be synthesized."])
    lines += ["", "### Existing project suite", "", f"Exit code: `{result.existing_suite_exit_code}`"]
    if result.existing_suite_output:
        lines += ["", "```text", result.existing_suite_output[-4_000:], "```"]
    lines += ["", "### Generated test evidence", "", "Only REGRESSION tests count as evidence.", "",
              "| Test | Base exit | Head exit | Classification | Test repairs | Detail |", "| --- | ---: | ---: | --- | ---: | --- |"]
    for item in result.test_evidence:
        detail = item.detail.replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(f"| {item.test_index}: `{item.path}` | {item.base_exit_code} | {item.head_exit_code} | "
                     f"**{item.classification}** | {item.test_repair_attempts} | {detail} |")
    if not result.test_evidence:
        lines.append("| — | — | — | UNVERIFIED | 0 | No comparable tests. |")
    lines.append("")
    lines.append(f"**Counts:** {result.regression_count} REGRESSION · {result.control_count} CONTROL · "
                 f"{result.bad_test_error_count} BAD_TEST_ERROR · {result.bad_assertion_count} BAD_ASSERTION")
    fixes = list(dict.fromkeys(
        fix for source in [*result.tests, *result.test_evidence] for fix in source.harness_fixes_applied
    ))
    lines += ["", "### Harness fixes applied", ""]
    lines.extend([f"- {fix}" for fix in fixes] or ["- None."])
    lines += ["", "### TEST-REPAIR attempts", ""]
    lines.extend([f"- Test {item.test_index}: {item.test_repair_attempts} attempt(s)"
                  for item in result.test_evidence] or ["- No generated tests were repaired."])
    lines += ["", f"### Sandbox verification ({result.attempts} repair attempt(s))", "", "```text", result.test_output[-6_000:], "```"]
    cost = f" · **Estimated LLM cost:** ${result.estimated_cost_usd:.6f}" if result.estimated_cost_usd is not None else " · **Estimated LLM cost:** unavailable (configure model rates)"
    lines += ["", f"**Failure category:** `{result.failure_category}` · **Model:** `{result.model}` · **Elapsed:** {result.duration_seconds}s · **Tokens:** {result.prompt_tokens} in / {result.completion_tokens} out{cost}", f"**Sandbox image ID:** `{result.sandbox_image}`"]
    if result.base_test_exit_code is not None:
        lines.append(f"**Base revision comparison:** exit `{result.base_test_exit_code}` · test distinguishes change: `{result.test_delta_detected}`")
    if result.patch:
        lines += ["", "### Candidate patch (human review required)", "", result.patch.rationale, "", "```diff", result.patch.diff[:10_000], "```"]
        if review_url:
            lines += ["", f"[Review patch and record a decision]({review_url})"]
    lines += ["", "### Limitations", "",
              "- Synthesized tests sample the behavior described by the diff and requirements; passing tests do not prove the change correct.",
              "- A REGRESSION classification means this test failed on the selected base revision and passed on the tested head revision.",
              "- Tree-sitter context is limited to supported Python, JavaScript, and TypeScript syntax and changed-file slices.",
              "- The sandbox uses Docker controls configured by the host; it is not a substitute for a dedicated hardened VM.",
              "- Target-project dependencies are not installed dynamically, so unsupported dependency setups can produce BAD_TEST_ERROR outcomes."]
    lines += ["", "_SWE-Sentinel does not merge changes automatically._"]
    return "\n".join(lines)


def classify_generated_test(base_exit_code: int, head_exit_code: int, output: str = "") -> str:
    """Classify one test using base/head exits and pytest's failure output."""
    error_markers = ("NameError:", "ImportError", "ModuleNotFoundError", "SyntaxError", "ERROR collecting", "Timeout")
    if (any(marker in output for marker in error_markers) or base_exit_code in {124, 125, 126}
            or head_exit_code in {124, 125, 126}):
        return "BAD_TEST_ERROR"
    assertion_failure = "AssertionError" in output or "assert " in output or "FAILED" in output
    if head_exit_code != 0:
        return "BAD_ASSERTION" if assertion_failure else "BAD_TEST_ERROR"
    if base_exit_code != 0:
        return "REGRESSION" if assertion_failure else "BAD_TEST_ERROR"
    return "CONTROL"


def is_test_error_output(exit_code: int, output: str) -> bool:
    if "[DEPENDENCY_SETUP_ERROR]" in output:
        return False
    markers = ("NameError:", "ImportError", "ModuleNotFoundError", "SyntaxError", "ERROR collecting")
    return exit_code in {124, 125, 126} or any(marker in output for marker in markers)


def evidence_summary(evidence: list[Any]) -> str:
    regressions = sum(item.classification == "REGRESSION" for item in evidence)
    controls = sum(item.classification == "CONTROL" for item in evidence)
    test_errors = sum(item.classification == "BAD_TEST_ERROR" for item in evidence)
    assertions = sum(item.classification == "BAD_ASSERTION" for item in evidence)
    unverified = sum(item.classification == "UNVERIFIED" for item in evidence)
    if regressions == 0:
        sentence = "0 generated tests qualified as regression evidence."
    else:
        sentence = f"{regressions} generated test(s) qualified as regression evidence."
    sentence += f" {controls} CONTROL, {test_errors} BAD_TEST_ERROR, and {assertions} BAD_ASSERTION."
    if unverified:
        sentence += f" {unverified} test(s) were UNVERIFIED."
    return sentence

