"""Review findings are opinions: only ones that quote the new code and are not style notes are shown."""

from sentinel.findings import new_revision_lines, review_findings
from sentinel.models import AnalysisResult, Finding
from sentinel.reporting import report_markdown
from sentinel.sarif import findings_to_check_annotations, findings_to_sarif

# The sentinel-demo PR #1 diff.
DIFF = (
    "diff --git a/src/auth/claims.py b/src/auth/claims.py\n"
    "--- a/src/auth/claims.py\n+++ b/src/auth/claims.py\n"
    "@@ -3,4 +3,7 @@ class InvalidToken(Exception):\n \n \n def get_subject(payload):\n"
    '-    return payload["sub"].strip()\n'
    '+    subject = payload.get("sub")\n'
    "+    if not subject or not subject.strip():\n"
    '+        raise InvalidToken("subject is required")\n'
    "+    return subject.strip()\n"
    "\\ No newline at end of file\n"
)
FILE = "src/auth/claims.py"


def _finding(title, severity="medium", evidence="", file=FILE, source="model"):
    return Finding(severity=severity, title=title, detail="detail", file=file, line=6, evidence=evidence, source=source)


def test_new_revision_lines_keep_added_and_context_lines_but_not_removed_ones():
    lines = new_revision_lines(DIFF)[FILE]

    assert 'subject = payload.get("sub")' in lines
    assert "def get_subject(payload):" in lines
    assert 'return payload["sub"].strip()' not in lines


def test_noise_from_the_live_demo_run_is_dropped():
    findings = [
        # Wrong claim about the old code: it quotes a line the PR removed.
        _finding("Missing validation for payload structure", "high", 'return payload["sub"].strip()'),
        _finding("No newline at end of file", "info", "return subject.strip()"),
        _finding("Unquoted claim", "high"),
        _finding("Wrong file", evidence="subject = payload.get('sub')", file="src/other.py"),
    ]

    assert review_findings(findings, DIFF) == []


def test_findings_quoting_new_code_are_kept_most_severe_first():
    low = _finding("Whitespace-only subjects are stripped twice", "low", "return subject.strip()")
    high = _finding("Non-string subject raises AttributeError", "high", "if not subject or not subject.strip():")

    assert review_findings([low, high], DIFF) == [high, low]


def test_heuristic_findings_need_no_quote_but_must_be_in_a_changed_file():
    inside = _finding("Potential risk: eval", source="heuristic")
    outside = _finding("Potential risk: eval", source="heuristic", file="src/untouched.py")

    assert review_findings([inside, outside], DIFF) == [inside]


def test_unverified_findings_never_fail_a_check():
    finding = _finding("Non-string subject raises AttributeError", "critical", "subject.strip()")
    result = AnalysisResult(status="passed", repository="o/r", pull_number=1, summary="", findings=[finding])

    annotation = findings_to_check_annotations(result)[0]
    sarif_result = findings_to_sarif(result)["runs"][0]["results"][0]

    assert annotation["annotation_level"] == "warning" and sarif_result["level"] == "warning"
    assert annotation["title"].startswith("Unverified: ")
    assert (
        "not checked by running code" in annotation["message"] and "Evidence: subject.strip()" in annotation["message"]
    )


def test_report_lists_review_notes_as_unverified_after_the_evidence():
    finding = _finding("Non-string subject raises AttributeError", "high", "if not subject or not subject.strip():")
    with_notes = report_markdown(
        AnalysisResult(status="passed", repository="o/r", pull_number=1, summary="", findings=[finding])
    )
    without = report_markdown(AnalysisResult(status="passed", repository="o/r", pull_number=1, summary=""))

    assert with_notes.index("### Generated test evidence") < with_notes.index("### Review notes (unverified)")
    assert "- **high** `src/auth/claims.py:6` — Non-string subject raises AttributeError: detail" in with_notes
    assert "  - Evidence: `if not subject or not subject.strip():`" in with_notes
    assert "- None worth reporting." in without
