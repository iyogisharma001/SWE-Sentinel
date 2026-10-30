import subprocess
import time
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from sentinel.agents import AgentEngine
from sentinel.analysis import changed_paths_from_diff, deterministic_findings, parse_context
from sentinel.config import Settings
from sentinel.models import AnalysisResult
from sentinel.observability import tracer
from sentinel.sandbox import DockerSandbox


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
        graph.add_edge("propose_patch", "run_sandbox")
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
        return {"tests": tests}

    def _run(self, state: WorkflowState) -> dict[str, Any]:
        if not state.get("tests"):
            return {"exit_code": 126, "output": "No executable regression tests were generated.", "failure_category": "no_tests_generated"}
        try:
            with tracer("sentinel.workflow").start_as_current_span("sandbox.head") as span:
                result = self.sandbox.run(Path(state["root"]), [item.model_dump() for item in state.get("tests", [])])
                span.set_attribute("sandbox.exit_code", result["exit_code"])
            failure = "none" if result["exit_code"] == 0 else ("sandbox_timeout" if result["exit_code"] == 124 else "generated_tests_failed")
            return {"exit_code": result["exit_code"], "output": f"$ {' '.join(result.get('command', []))}\n{result['output']}",
                    "failure_category": failure, "sandbox_image_id": result.get("image_id", self.settings.sandbox_image)}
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

    def _verify_baseline(self, state: WorkflowState) -> dict[str, Any]:
        try:
            with tracer("sentinel.workflow").start_as_current_span("sandbox.base") as span:
                result = self.sandbox.run(Path(state["base_root"]), [item.model_dump() for item in state.get("tests", [])])
                span.set_attribute("sandbox.exit_code", result["exit_code"])
            detected = result["exit_code"] != 0
            failure = "none" if detected else "test_not_discriminative"
            output = state.get("output", "") + f"\n\n[BASE SHA] exit={result['exit_code']}\n{result['output']}"
            return {"base_exit_code": result["exit_code"], "delta_detected": detected, "failure_category": failure,
                    "output": output, "sandbox_image_id": result.get("image_id", self.settings.sandbox_image)}
        except Exception as exc:
            return {"base_exit_code": 125, "delta_detected": False, "failure_category": "baseline_unavailable", "output": state.get("output", "") + f"\n\n[BASELINE ERROR] {exc}"}

    def _patch(self, state: WorkflowState) -> dict[str, Any]:
        candidate = self.agents.propose_patch(state["context"], state["diff"], state.get("output", ""))
        if not candidate:
            return {"attempts": max(0, min(3, self.settings.max_repair_attempts)), "patch": None}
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
            return {"attempts": state.get("attempts", 0) + 1, "output": "Candidate patch targeted a file outside the changed source files and was rejected.", "patch": None}
        if any(path.startswith(".github/") or "tests" in Path(path).parts or Path(path).name.startswith("test_") for path in patch_paths):
            return {"attempts": state.get("attempts", 0) + 1, "output": "Candidate patch targeted tests or CI configuration and was rejected.", "patch": None}
        root = Path(state["root"])
        patch_file = root / ".sentinel-candidate.patch"
        patch_file.write_text(candidate.diff, encoding="utf-8")
        try:
            applied = subprocess.run(["git", "apply", "--check", str(patch_file)], cwd=root, capture_output=True, text=True, timeout=10)
            if applied.returncode:
                return {"attempts": state.get("attempts", 0) + 1, "output": f"Patch did not apply cleanly: {applied.stderr}", "patch": None}
            subprocess.run(["git", "apply", str(patch_file)], cwd=root, check=True, capture_output=True, text=True, timeout=10)
            patch_file.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"attempts": state.get("attempts", 0) + 1, "output": f"Patch application failed: {exc}", "patch": None}
        return {"attempts": state.get("attempts", 0) + 1, "patch": candidate}

    def _finish(self, state: WorkflowState) -> dict[str, Any]:
        if state.get("exit_code") == 0 and state.get("patch"):
            return {"status": "needs_review"}
        return {"status": "passed" if state.get("exit_code") == 0 else "failed"}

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
        if state.get("delta_detected") is False and state.get("base_exit_code") == 0:
            summary += " The generated tests also passed on the base revision, so they may not distinguish the change."
        return AnalysisResult(status=status, repository=f"{owner}/{repo}", pull_number=number, summary=summary,
                              findings=state.get("findings", []), tests=state.get("tests", []), patch=state.get("patch"),
                              attempts=state.get("attempts", 0), test_output=state.get("output", ""),
                              failure_category=state.get("failure_category", "none"), model=self.settings.llm_model if self.settings.openai_api_key else "deterministic-fallback",
                              prompt_tokens=self.agents.prompt_tokens, completion_tokens=self.agents.completion_tokens,
                              estimated_cost_usd=self.agents.estimated_cost_usd if self.settings.openai_api_key else None,
                              duration_seconds=round(time.perf_counter() - started, 3), sandbox_image=state.get("sandbox_image_id", self.settings.sandbox_image),
                              base_test_exit_code=state.get("base_exit_code"), test_delta_detected=state.get("delta_detected"))


def report_markdown(result: AnalysisResult, review_url: str = "") -> str:
    lines = ["## SWE-Sentinel analysis", "", f"**Status:** `{result.status}`", "", result.summary, "", "### Impact assessment"]
    for item in result.findings:
        where = f" ({item.file}:{item.line})" if item.file else ""
        lines.append(f"- **{item.severity.upper()} — {item.title}**{where}: {item.detail}")
    lines += ["", "### Generated tests"]
    lines.extend([f"- `{test.path}` — {test.rationale}" for test in result.tests] or ["- No tests could be synthesized."])
    lines += ["", f"### Sandbox verification ({result.attempts} repair attempt(s))", "", "```text", result.test_output[-6_000:], "```"]
    cost = f" · **Estimated LLM cost:** ${result.estimated_cost_usd:.6f}" if result.estimated_cost_usd is not None else " · **Estimated LLM cost:** unavailable (configure model rates)"
    lines += ["", f"**Failure category:** `{result.failure_category}` · **Model:** `{result.model}` · **Elapsed:** {result.duration_seconds}s · **Tokens:** {result.prompt_tokens} in / {result.completion_tokens} out{cost}", f"**Sandbox image ID:** `{result.sandbox_image}`"]
    if result.base_test_exit_code is not None:
        lines.append(f"**Base revision comparison:** exit `{result.base_test_exit_code}` · test distinguishes change: `{result.test_delta_detected}`")
    if result.patch:
        lines += ["", "### Candidate patch (human review required)", "", result.patch.rationale, "", "```diff", result.patch.diff[:10_000], "```"]
        if review_url:
            lines += ["", f"[Review patch and record a decision]({review_url})"]
    lines += ["", "_SWE-Sentinel does not merge changes automatically._"]
    return "\n".join(lines)

