"""Validate, repair, and run generated tests on the head and base revisions.

Lifecycle of one generated test:

1. Host pre-flight: syntax, undefined names, and imports are checked without Docker.
   Failures go to the model's test-repair loop.
2. Head run: the test runs in the sandbox against the PR head. Test-code errors
   (import/name/syntax/collection) go to the repair loop and the test is re-run.
3. Base run: the same (possibly repaired) test runs against the base revision. If either
   side still shows a test-code error, the test is repaired and both sides are re-run.
4. Classification: see `sentinel.evidence`.

All repairs for one test share a single attempt budget (`MAX_TEST_REPAIR_ATTEMPTS`, max 5).
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sentinel.agents import AgentEngine
from sentinel.config import Settings
from sentinel.evidence import (
    BAD_TEST_ERROR,
    UNVERIFIED,
    classify_generated_test,
    is_test_error_output,
)
from sentinel.models import GeneratedTest, TestEvidence
from sentinel.sandbox import DockerSandbox
from sentinel.test_harness import import_hint, prepare_generated_test

log = logging.getLogger("swe_sentinel.workflow")

MAX_TEST_REPAIR_ATTEMPTS = 5


@dataclass
class TestRun:
    """Mutable record of one generated test as it moves through the lifecycle."""

    test: GeneratedTest
    attempts: int = 0
    fixes: list[str] = field(default_factory=list)
    head_exit_code: int = 125
    head_output: str = ""

    def add_fixes(self, fixes: list[str]) -> None:
        self.fixes = list(dict.fromkeys([*self.fixes, *fixes]))

    def head_result(self, index: int) -> dict[str, Any]:
        """Serialized form stored in workflow state as `head_test_results[index]`."""
        return {
            "test_index": index,
            "head_exit_code": self.head_exit_code,
            "output": self.head_output,
            "test_repair_attempts": self.attempts,
            "harness_fixes_applied": self.fixes,
        }

    @classmethod
    def from_state(cls, test: GeneratedTest, head: dict[str, Any], attempts: int | None) -> "TestRun":
        return cls(
            test=test,
            attempts=head.get("test_repair_attempts", 0) if attempts is None else attempts,
            fixes=list(head.get("harness_fixes_applied", [])),
            head_exit_code=head.get("head_exit_code", head.get("exit_code", 125)),
            head_output=head.get("output", ""),
        )


@dataclass
class RepairOutcome:
    test: GeneratedTest
    attempts: int
    fixes: list[str]
    errors: list[str]


class GeneratedTestRunner:
    def __init__(self, settings: Settings, agents: AgentEngine, sandbox: DockerSandbox):
        self.settings = settings
        self.agents = agents
        self.sandbox = sandbox

    @property
    def repair_limit(self) -> int:
        return max(0, min(MAX_TEST_REPAIR_ATTEMPTS, self.settings.max_test_repair_attempts))

    def _sandbox_run(self, source: Path, test: GeneratedTest) -> dict[str, Any]:
        return self.sandbox.run(source, [{"path": test.path, "content": test.content}], test_target=test.path)

    def repair(
        self,
        test: GeneratedTest,
        trace: str,
        source: Path,
        context: dict[str, Any],
        test_index: int,
        attempt_start: int = 1,
        initial_errors: list[str] | None = None,
    ) -> RepairOutcome:
        """Ask the model to fix a broken test until it passes host pre-flight or the budget runs out."""
        hint = import_hint(source, context)
        attempts = 0
        fixes = list(test.harness_fixes_applied)
        errors = list(initial_errors or [])
        current = test
        for attempt in range(attempt_start, self.repair_limit + 1):
            attempts += 1
            log.warning("TEST-REPAIR attempt %s/%s for generated test %s", attempt, self.repair_limit, test_index)
            repaired = self.agents.repair_test(current, trace, import_hint=hint)
            if repaired is None:
                errors = ["The model did not return a corrected pytest test."]
                break
            current = current.model_copy(update={"imports": repaired.imports, "test_code": repaired.test_code})
            current, errors = prepare_generated_test(current, source, context)
            fixes.extend(fix for fix in current.harness_fixes_applied if fix not in fixes)
            if not errors:
                break
            trace = (
                "Host pre-flight validation errors:\n"
                + "\n".join(errors)
                + "\n\nCorrected test code:\n"
                + current.content
            )
        return RepairOutcome(current, attempts, fixes, errors)

    def preflight(
        self, tests: list[GeneratedTest], source: Path, context: dict[str, Any]
    ) -> tuple[list[TestRun], dict[int, list[str]]]:
        """Validate (and if needed repair) every test on the host. Returns runs and errors by index."""
        runs: list[TestRun] = []
        failures: dict[int, list[str]] = {}
        for index, original in enumerate(tests):
            test, errors = prepare_generated_test(original, source, context)
            run = TestRun(test=test, fixes=list(test.harness_fixes_applied))
            if errors:
                trace = (
                    "Host pre-flight validation errors:\n"
                    + "\n".join(errors)
                    + "\n\nGenerated test code:\n"
                    + test.content
                )
                outcome = self.repair(test, trace, source, context, index + 1, initial_errors=errors)
                run.test, run.attempts, run.fixes, errors = (
                    outcome.test,
                    outcome.attempts,
                    outcome.fixes,
                    outcome.errors,
                )
            if errors:
                failures[index] = errors
            runs.append(run)
        return runs, failures

    @staticmethod
    def preflight_evidence(runs: list[TestRun], failures: dict[int, list[str]]) -> list[dict[str, Any]]:
        """Evidence rows when pre-flight failed: failing tests are BAD, the rest were never run."""
        skipped = ["Skipped because another test failed pre-flight validation."]
        return [
            TestEvidence(
                test_index=index + 1,
                path=run.test.path,
                rationale=run.test.rationale,
                classification=BAD_TEST_ERROR if index in failures else UNVERIFIED,
                harness_fixes_applied=run.fixes,
                test_repair_attempts=run.attempts,
                detail="; ".join(failures.get(index, skipped)),
            ).model_dump()
            for index, run in enumerate(runs)
        ]

    def run_head(self, run: TestRun, source: Path, context: dict[str, Any], index: int) -> None:
        """Run on head, repairing test-code errors within the remaining budget."""
        result = self._sandbox_run(source, run.test)
        while is_test_error_output(result["exit_code"], result.get("output", "")):
            if run.attempts >= self.repair_limit:
                break
            outcome = self.repair(
                run.test, result.get("output", ""), source, context, index + 1, attempt_start=run.attempts + 1
            )
            run.test = outcome.test
            run.attempts += outcome.attempts
            run.add_fixes(outcome.fixes)
            if outcome.errors:
                result = {
                    "exit_code": 1,
                    "output": "Host-side test-repair validation failed:\n" + "\n".join(outcome.errors),
                }
                break
            result = self._sandbox_run(source, run.test)
        run.head_exit_code = result["exit_code"]
        run.head_output = result.get("output", "")

    def compare_with_base(
        self, run: TestRun, head_source: Path | None, base_source: Path, context: dict[str, Any], index: int
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run on base; repair and re-run both sides while either shows a test-code error.

        Without `head_source` the head result is taken as given and no repair is attempted.
        Returns the evidence row and the final base result.
        """
        base = self._sandbox_run(base_source, run.test)
        while head_source is not None and run.attempts < self.repair_limit:
            head_broken = is_test_error_output(run.head_exit_code, run.head_output)
            if not head_broken and not is_test_error_output(base["exit_code"], base.get("output", "")):
                break
            trace = run.head_output if head_broken else base.get("output", "")
            outcome = self.repair(run.test, trace, head_source, context, index, attempt_start=run.attempts + 1)
            run.attempts += outcome.attempts
            run.add_fixes(outcome.fixes)
            if outcome.errors:
                break
            run.test = outcome.test
            head = self._sandbox_run(head_source, run.test)
            base = self._sandbox_run(base_source, run.test)
            run.head_exit_code, run.head_output = head["exit_code"], head.get("output", "")
        trace = f"{base.get('output', '')}\n{run.head_output}"
        classification = classify_generated_test(base["exit_code"], run.head_exit_code, trace)
        evidence = TestEvidence(
            test_index=index,
            path=run.test.path,
            rationale=run.test.rationale,
            base_exit_code=base["exit_code"],
            head_exit_code=run.head_exit_code,
            classification=classification,
            harness_fixes_applied=run.fixes,
            test_repair_attempts=run.attempts,
            detail=trace[-2000:] if classification.startswith("BAD_") else "",
        )
        return evidence.model_dump(), base
