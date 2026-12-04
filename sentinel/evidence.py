"""Classify generated tests by comparing their results on the base and head revisions.

A generated test is evidence only when it fails on base and passes on head (REGRESSION).
Everything else is either uninformative (CONTROL) or a problem with the test itself.
"""

from collections import Counter
from typing import Any

REGRESSION = "REGRESSION"
CONTROL = "CONTROL"
BAD_TEST_ERROR = "BAD_TEST_ERROR"
BAD_ASSERTION = "BAD_ASSERTION"
UNVERIFIED = "UNVERIFIED"

# Exit codes the sandbox uses for timeouts and infrastructure failures, not test results.
SANDBOX_FAILURE_CODES = frozenset({124, 125, 126})

_TEST_ERROR_MARKERS = ("NameError:", "ImportError", "ModuleNotFoundError", "SyntaxError", "ERROR collecting")
_CLASSIFY_ERROR_MARKERS = (*_TEST_ERROR_MARKERS, "Timeout")


def is_test_error_output(exit_code: int, output: str) -> bool:
    """True when the run failed because the test code is broken, not because an assertion failed."""
    return exit_code in SANDBOX_FAILURE_CODES or any(marker in output for marker in _TEST_ERROR_MARKERS)


def _looks_like_assertion_failure(output: str) -> bool:
    return "AssertionError" in output or "assert " in output or "FAILED" in output


def classify_generated_test(base_exit_code: int, head_exit_code: int, output: str = "") -> str:
    """Classify one test using base/head exit codes and pytest's combined output."""
    if (
        any(marker in output for marker in _CLASSIFY_ERROR_MARKERS)
        or base_exit_code in SANDBOX_FAILURE_CODES
        or head_exit_code in SANDBOX_FAILURE_CODES
    ):
        return BAD_TEST_ERROR
    assertion_failure = _looks_like_assertion_failure(output)
    if head_exit_code != 0:
        return BAD_ASSERTION if assertion_failure else BAD_TEST_ERROR
    if base_exit_code != 0:
        return REGRESSION if assertion_failure else BAD_TEST_ERROR
    return CONTROL


def classification_counts(evidence: list[Any]) -> Counter:
    """Count classifications for evidence given as models or dicts."""
    return Counter(item["classification"] if isinstance(item, dict) else item.classification for item in evidence)


def evidence_summary(evidence: list[Any]) -> str:
    counts = classification_counts(evidence)
    regressions = counts[REGRESSION]
    if regressions == 0:
        sentence = "0 generated tests qualified as regression evidence."
    else:
        sentence = f"{regressions} generated test(s) qualified as regression evidence."
    sentence += (
        f" {counts[CONTROL]} CONTROL, {counts[BAD_TEST_ERROR]} BAD_TEST_ERROR,"
        f" and {counts[BAD_ASSERTION]} BAD_ASSERTION."
    )
    if counts[UNVERIFIED]:
        sentence += f" {counts[UNVERIFIED]} test(s) were UNVERIFIED."
    return sentence
