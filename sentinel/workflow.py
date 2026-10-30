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
        generated_path = f"tests/test_sentinel_generated_{state['number']}.py"
        tests = [item.model_copy(update={"path": generated_path}) for item in tests]
        return {"tests": tests}

    def _run(self, state: WorkflowState) -> dict[str, Any]:
        try:
            # Run the project's existing suite without adding any generated files.
            suite = self.sandbox.run(Path(state["root"]), [])
            if not state.get("tests"):
                return {"exit_code": 126, "output": "No executable regression tests were generated.",
                        "failure_category": "no_tests_generated", "existing_suite_exit_code": suite["exit_code"],
                        "existing_suite_output": suite.get("output", "")}
            head_test_results = []
            generated_output = []
            for index, test in enumerate(state["tests"], start=1):
                result = self.sandbox.run(Path(state["root"]), [test.model_dump()], test_target=test.path)
                head_test_results.append({"test_index": index, "head_exit_code": result["exit_code"],
                                          "output": result.get("output", "")})
                generated_output.append(f"[GENERATED TEST {index}] exit={result['exit_code']}\n{result.get('output', '')}")
            failed = any(item["head_exit_code"] != 0 for item in head_test_results)
            code = 1 if failed else 0
            with tracer("sentinel.workflow").start_as_current_span("sandbox.head") as span:
                span.set_attribute("sandbox.exit_code", code)
                span.set_attribute("sandbox.existing_suite_exit_code", suite["exit_code"])
            failure = "none" if code == 0 else "generated_tests_failed"
            output = (f"[EXISTING SUITE] exit={suite['exit_code']}\n{suite.get('output', '')}\n\n" +
                      "\n\n".join(generated_output))
            updates = {"exit_code": code, "output": output, "failure_category": failure,
                       "sandbox_image_id": suite.get("image_id", self.settings.sandbox_image),
                       "existing_suite_exit_code": suite["exit_code"], "existing_suite_output": suite.get("output", ""),
                       "head_test_results": head_test_results}
            if state.get("test_evidence"):
                updates["test_evidence"] = state["test_evidence"]
                updates["base_exit_code"] = state.get("base_exit_code")
                updates["delta_detected"] = state.get("delta_detected")
            elif state.get("base_root"):
                updates.update(self._verify_baseline({**state, "head_test_results": head_test_results, "output": output}))
            return updates
        except Exception as exc:
            return {"exit_code": 125, "output": str(exc), "failure_category": "sandbox_unavailable"}

    def _after_run(self, state: WorkflowState) -> str:
        if state.get("exit_code") == 0:
            return "baseline" if state.get("base_root") else "finish"
        if state.get("failure_category") in {"sandbox_unavailable", "no_tests_generated"}:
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
            has_bad = any(item.get("classification") == "BAD" for item in evidence)
            detected = regressions > 0
            return {"base_exit_code": 1 if base_failed else 0, "delta_detected": detected,
                    "failure_category": "none" if detected else ("generated_tests_failed" if has_bad else "test_not_discriminative"),
                    "test_evidence": evidence}
        try:
            evidence = []
            base_outputs = []
            for index, test in enumerate(state.get("tests", []), start=1):
                base = self.sandbox.run(Path(state["base_root"]), [test.model_dump()], test_target=test.path)
                head = state.get("head_test_results", [])[index - 1]
                base_code, head_code = base["exit_code"], head["head_exit_code"]
                trace = f"{base.get('output', '')}\n{head.get('output', '')}"
                classification = classify_generated_test(base_code, head_code, trace)
                evidence.append(TestEvidence(test_index=index, path=test.path, rationale=test.rationale,
                                             base_exit_code=base_code, head_exit_code=head_code,
                                             classification=classification).model_dump())
                base_outputs.append(f"[BASE TEST {index}] exit={base_code}\n{base.get('output', '')}")
            regression_count = sum(item["classification"] == "REGRESSION" for item in evidence)
            detected = regression_count > 0
            base_failed = any(item["base_exit_code"] != 0 for item in evidence)
            has_bad_tests = any(item["classification"] == "BAD" for item in evidence)
            failure = "none" if detected else ("generated_tests_failed" if has_bad_tests else "test_not_discriminative")
            output = state.get("output", "") + "\n\n" + "\n\n".join(base_outputs)
            return {"base_exit_code": 1 if base_failed else 0, "delta_detected": detected, "failure_category": failure,
                    "output": output, "test_evidence": evidence}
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
        summary = {
            "passed": "Generated tests passed in the isolated Docker sandbox.",
            "failed": "The generated tests did not pass. Review the test output and findings.",
            "needs_review": "A candidate patch passed the generated tests and is ready for human review.",
        }.get(status, "Analysis could not be completed.")
        if status == "passed" and state.get("delta_detected") is False and state.get("base_exit_code") == 0:
            summary += " The generated tests also passed on the base revision, so they may not distinguish the change."
        return AnalysisResult(status=status, repository=f"{owner}/{repo}", pull_number=number, summary=summary,
                              findings=state.get("findings", []), tests=state.get("tests", []), patch=state.get("patch"),
                              attempts=state.get("attempts", 0), test_output=state.get("output", ""),
                              failure_category=(self.agents.failure_category if state.get("failure_category", "none") == "none" else state["failure_category"]), model=self.settings.llm_model if self.settings.openai_api_key else "deterministic-fallback",
                              prompt_tokens=self.agents.prompt_tokens, completion_tokens=self.agents.completion_tokens,
                              estimated_cost_usd=self.agents.estimated_cost_usd if self.settings.openai_api_key else None,
                              duration_seconds=round(time.perf_counter() - started, 3), sandbox_image=state.get("sandbox_image_id", self.settings.sandbox_image),
                              base_test_exit_code=state.get("base_exit_code"), test_delta_detected=state.get("delta_detected"),
                              existing_suite_exit_code=state.get("existing_suite_exit_code"),
                              existing_suite_output=state.get("existing_suite_output", ""),
                              test_evidence=state.get("test_evidence", []),
                              regression_count=sum(item.get("classification") == "REGRESSION" for item in state.get("test_evidence", [])),
                              control_count=sum(item.get("classification") == "CONTROL" for item in state.get("test_evidence", [])),
                              bad_test_count=sum(item.get("classification") == "BAD" for item in state.get("test_evidence", [])))


def report_markdown(result: AnalysisResult, review_url: str = "") -> str:
    lines = ["## SWE-Sentinel analysis", "", f"**Status:** `{result.status}`", "", "### Summary", "", result.summary,
             "", "### Risk notes"]
    for item in result.findings:
        where = f" ({item.file}:{item.line})" if item.file else ""
        lines.append(f"- **{item.severity.upper()} — {item.title}**{where}: {item.detail}")
    if not result.findings:
        lines.append("- No risk findings were returned by the analysis.")
    lines += ["", "### Generated tests"]
    lines.extend([f"- `{test.path}` — {test.rationale}" for test in result.tests] or ["- No tests could be synthesized."])
    lines += ["", "### Existing project suite", "", f"Exit code: `{result.existing_suite_exit_code}`"]
    if result.existing_suite_output:
        lines += ["", "```text", result.existing_suite_output[-4_000:], "```"]
    lines += ["", "### Generated test evidence", "", "Only REGRESSION tests count as evidence.", "",
              "| Test | Base exit | Head exit | Classification |", "| --- | ---: | ---: | --- |"]
    lines.extend([f"| {item.test_index}: `{item.path}` | {item.base_exit_code} | {item.head_exit_code} | **{item.classification}** |"
                  for item in result.test_evidence] or ["| — | — | — | UNVERIFIED (no comparable tests) |"])
    lines.append("")
    lines.append(f"**Counts:** {result.regression_count} REGRESSION · {result.control_count} CONTROL · {result.bad_test_count} BAD")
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
              "- Target-project dependencies are not installed dynamically, so unsupported dependency setups can produce BAD tests."]
    lines += ["", "_SWE-Sentinel does not merge changes automatically._"]
    return "\n".join(lines)


def classify_generated_test(base_exit_code: int, head_exit_code: int, output: str = "") -> str:
    """Classify one generated artifact using its base/head executions."""
    error_markers = ("ImportError", "ModuleNotFoundError", "SyntaxError", "ERROR collecting", "Timeout")
    if (any(marker in output for marker in error_markers) or base_exit_code in {124, 125, 126}
            or head_exit_code in {124, 125, 126} or head_exit_code != 0):
        return "BAD"
    return "REGRESSION" if base_exit_code != 0 else "CONTROL"

