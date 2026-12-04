"""Filter review findings down to ones a reviewer can act on.

Findings are model or heuristic opinions: nothing executes them, unlike generated tests. To keep the
signal-to-noise ratio useful, a model finding must quote code that exists in the new revision, and
style notes are dropped. Everything that survives is still reported as unverified.
"""

import re

from sentinel.models import Finding

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
MAX_FINDINGS = 10
_MIN_EVIDENCE_CHARS = 4

# Phrases that only describe style. Bare words such as "whitespace" or "format" are not enough, because real
# bugs use them too (for example a whitespace-only value that passes validation, or a format-string injection).
_STYLE_NOISE = re.compile(
    r"newline at (?:the )?end of (?:the )?file|trailing whitespace|indentation|code formatting|code style"
    r"|style issue|naming convention|missing docstring|typo|missing comment|pep ?8|line length",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return " ".join(text.split())


def new_revision_lines(diff: str) -> dict[str, list[str]]:
    """Added and unchanged context lines per file, i.e. code that exists after the change."""
    lines: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            current = None if path == "/dev/null" else lines.setdefault(path.removeprefix("b/"), [])
        elif line.startswith(("--- ", "diff --git", "@@", "\\")):
            continue
        elif current is not None and line[:1] in {"+", " "}:
            normalized = _normalize(line[1:])
            if normalized:
                current.append(normalized)
    return lines


def _quotes_new_code(finding: Finding, new_lines: dict[str, list[str]]) -> bool:
    candidates = new_lines.get(finding.file or "", []) if finding.file else sum(new_lines.values(), [])
    quoted = [_normalize(part) for part in finding.evidence.splitlines()]
    quoted = [part for part in quoted if len(part) >= _MIN_EVIDENCE_CHARS]
    return any(part in line for part in quoted for line in candidates)


def rejection_reason(finding: Finding, new_lines: dict[str, list[str]]) -> str:
    """Why a finding is not worth showing, or "" to keep it."""
    if _STYLE_NOISE.search(f"{finding.title} {finding.detail}"):
        return "style"
    if finding.file and finding.file.replace("\\", "/") not in new_lines:
        return "file not changed by this pull request"
    if finding.source == "model" and not _quotes_new_code(finding, new_lines):
        return "does not quote code from the new revision"
    return ""


def review_findings(findings: list[Finding], diff: str) -> list[Finding]:
    """Keep actionable findings, most severe first."""
    new_lines = new_revision_lines(diff)
    kept = [finding for finding in findings if not rejection_reason(finding, new_lines)]
    return sorted(kept, key=lambda finding: SEVERITY_ORDER[finding.severity])[:MAX_FINDINGS]
