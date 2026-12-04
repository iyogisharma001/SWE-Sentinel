"""Render an AnalysisResult as a Markdown report for humans."""

from sentinel.evidence import evidence_summary
from sentinel.models import AnalysisResult

_LIMITATIONS = [
    "- Synthesized tests sample the behavior described by the diff and requirements; "
    "passing tests do not prove the change correct.",
    "- A REGRESSION classification means this test failed on the selected base revision "
    "and passed on the tested head revision.",
    "- Tree-sitter context is limited to supported Python, JavaScript, and TypeScript syntax and changed-file slices.",
    "- The sandbox uses Docker controls configured by the host; it is not a substitute for a dedicated hardened VM.",
    "- Target-project dependencies are not installed dynamically, "
    "so unsupported dependency setups can produce BAD_TEST_ERROR outcomes.",
]


def _evidence_table(result: AnalysisResult) -> list[str]:
    lines = [
        "",
        "### Generated test evidence",
        "",
        "Only REGRESSION tests count as evidence.",
        "",
        "| Test | Base exit | Head exit | Classification | Test repairs | Detail |",
        "| --- | ---: | ---: | --- | ---: | --- |",
    ]
    for item in result.test_evidence:
        detail = item.detail.replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(
            f"| {item.test_index}: `{item.path}` | {item.base_exit_code} | {item.head_exit_code} | "
            f"**{item.classification}** | {item.test_repair_attempts} | {detail} |"
        )
    if not result.test_evidence:
        lines.append("| — | — | — | UNVERIFIED | 0 | No comparable tests. |")
    lines += [
        "",
        f"**Counts:** {result.regression_count} REGRESSION · {result.control_count} CONTROL · "
        f"{result.bad_test_error_count} BAD_TEST_ERROR · {result.bad_assertion_count} BAD_ASSERTION",
    ]
    return lines


def _review_notes(result: AnalysisResult) -> list[str]:
    lines = [
        "",
        "### Review notes (unverified)",
        "",
        "Model or heuristic opinions. Nothing ran to check them, unlike the test evidence above; "
        "style notes and claims that do not quote the new code were dropped.",
        "",
    ]
    for finding in result.findings:
        location = f" `{finding.file}{f':{finding.line}' if finding.line else ''}`" if finding.file else ""
        lines.append(f"- **{finding.severity}**{location} — {finding.title}: {finding.detail}")
        if finding.evidence:
            evidence = finding.evidence.strip().splitlines()[0][:200].replace("`", "'")
            lines.append(f"  - Evidence: `{evidence}`")
    if not result.findings:
        lines.append("- None worth reporting.")
    return lines


def _harness_and_repair_sections(result: AnalysisResult) -> list[str]:
    fixes = list(
        dict.fromkeys(fix for source in [*result.tests, *result.test_evidence] for fix in source.harness_fixes_applied)
    )
    lines = ["", "### Harness fixes applied", ""]
    lines.extend([f"- {fix}" for fix in fixes] or ["- None."])
    lines += ["", "### TEST-REPAIR attempts", ""]
    lines.extend(
        [f"- Test {item.test_index}: {item.test_repair_attempts} attempt(s)" for item in result.test_evidence]
        or ["- No generated tests were repaired."]
    )
    return lines


def _run_metadata(result: AnalysisResult) -> list[str]:
    if result.estimated_cost_usd is not None:
        cost = f" · **Estimated LLM cost:** ${result.estimated_cost_usd:.6f}"
    else:
        cost = " · **Estimated LLM cost:** unavailable (configure model rates)"
    lines = [
        "",
        f"**Failure category:** `{result.failure_category}` · **Model:** `{result.model}` · "
        f"**Elapsed:** {result.duration_seconds}s · "
        f"**Tokens:** {result.prompt_tokens} in / {result.completion_tokens} out{cost}",
        f"**Sandbox image ID:** `{result.sandbox_image}`",
    ]
    if result.base_test_exit_code is not None:
        lines.append(
            f"**Base revision comparison:** exit `{result.base_test_exit_code}` · "
            f"test distinguishes change: `{result.test_delta_detected}`"
        )
    return lines


def report_markdown(result: AnalysisResult, review_url: str = "") -> str:
    lines = [
        "## SWE-Sentinel analysis",
        "",
        f"**Status:** `{result.status}`",
        "",
        "### Evidence summary",
        "",
        evidence_summary(result.test_evidence),
    ]
    lines += ["", "### Generated tests"]
    if any(test.origin == "fallback" for test in result.tests):
        lines += [
            "",
            "> **The model returned no usable tests** "
            f"(`{result.failure_category}`). Sentinel ran its fallback import smoke test instead; "
            "it only checks that the changed module imports and is never regression evidence.",
            "",
        ]
    lines.extend(
        [f"- `{test.path}` — {test.rationale}" for test in result.tests] or ["- No tests could be synthesized."]
    )
    lines += ["", "### Existing project suite", "", f"Exit code: `{result.existing_suite_exit_code}`"]
    if result.existing_suite_output:
        lines += ["", "```text", result.existing_suite_output[-4_000:], "```"]
    lines += _evidence_table(result)
    lines += _review_notes(result)
    lines += _harness_and_repair_sections(result)
    lines += [
        "",
        f"### Sandbox verification ({result.attempts} repair attempt(s))",
        "",
        "```text",
        result.test_output[-6_000:],
        "```",
    ]
    lines += _run_metadata(result)
    if result.patch:
        lines += [
            "",
            "### Candidate patch (human review required)",
            "",
            result.patch.rationale,
            "",
            "```diff",
            result.patch.diff[:10_000],
            "```",
        ]
        if review_url:
            lines += ["", f"[Review patch and record a decision]({review_url})"]
    lines += ["", "### Limitations", "", *_LIMITATIONS]
    lines += ["", "_SWE-Sentinel does not merge changes automatically._"]
    return "\n".join(lines)
