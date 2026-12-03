import re
from pathlib import Path
from typing import Any

from sentinel.models import Finding

SUPPORTED = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "tsx"}


_FUNCTION_TYPES = {"function_definition", "function_declaration", "method_definition"}
_CLASS_TYPES = {"class_definition", "class_declaration", "interface_declaration"}
_MAX_CLASS_SNIPPET_LINES = 80
_CONTEXT_WINDOW = 8
_MAX_SNIPPET_CHARS = 6_000


def changed_lines_from_diff(diff: str) -> dict[str, set[int]]:
    """Line numbers on the new (head) side touched by each file's hunks."""
    changed: dict[str, set[int]] = {}
    current: set[int] | None = None
    line_no = 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            current = None if path == "/dev/null" else changed.setdefault(path.removeprefix("b/"), set())
        elif line.startswith("@@") and current is not None:
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            line_no = int(match.group(1)) if match else 0
        elif current is None or line.startswith("--- "):
            continue
        elif line.startswith("+"):
            current.add(line_no)
            line_no += 1
        elif line.startswith("-"):
            current.add(line_no)  # deletion: mark where the removed lines were
        elif not line.startswith("\\"):
            line_no += 1
    return changed


def _changed_snippets(source: str, spans: list[tuple[int, int, str]], lines: set[int]) -> str:
    """Source of the innermost function (or small class) around each changed line, with line numbers."""
    text = source.splitlines()
    ranges: list[tuple[int, int]] = []
    for line in sorted(lines):
        enclosing = [span for span in spans if span[0] <= line <= span[1]]
        functions = [span for span in enclosing if span[2] in _FUNCTION_TYPES]
        classes = [
            span for span in enclosing if span[2] in _CLASS_TYPES and span[1] - span[0] <= _MAX_CLASS_SNIPPET_LINES
        ]
        best = min(functions or classes, key=lambda span: span[1] - span[0], default=None)
        start, end = (best[0], best[1]) if best else (line - _CONTEXT_WINDOW, line + _CONTEXT_WINDOW)
        ranges.append((max(1, start), min(len(text), end)))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts = [f"# lines {start}-{end}\n" + "\n".join(text[start - 1 : end]) for start, end in merged]
    return "\n\n".join(parts)[:_MAX_SNIPPET_CHARS]


def parse_context(
    root: Path, changed_paths: list[str], changed_lines: dict[str, set[int]] | None = None
) -> dict[str, Any]:
    """Parse changed files with Tree-sitter and collect declarations, calls, and changed-code snippets.

    `source` (whole file, capped) is kept for local heuristics; the model receives `snippets`.
    """
    try:
        from tree_sitter_language_pack import get_parser
    except ImportError:
        return {"files": [], "warning": "Tree-sitter language pack is unavailable"}
    files: list[dict[str, Any]] = []
    for relative in changed_paths[:40]:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or path.suffix not in SUPPORTED:
            continue
        source_path = root / path
        try:
            source = source_path.read_bytes()
            if len(source) > 250_000:
                continue
            tree = get_parser(SUPPORTED[path.suffix]).parse(source)
            symbols: list[dict[str, Any]] = []
            calls: set[str] = set()
            call_graph: list[dict[str, Any]] = []
            spans: list[tuple[int, int, str]] = []
            stack = [(tree.root_node, "<module>")]
            while stack:
                node, caller = stack.pop()
                typ = node.type
                next_caller = caller
                if typ in {
                    "function_definition",
                    "function_declaration",
                    "method_definition",
                    "class_definition",
                    "class_declaration",
                    "interface_declaration",
                }:
                    name_node = node.child_by_field_name("name")
                    name = (
                        source[name_node.start_byte : name_node.end_byte].decode("utf-8", "replace")
                        if name_node
                        else "<anonymous>"
                    )
                    body = node.child_by_field_name("body")
                    signature_end = body.start_byte if body else node.end_byte
                    symbols.append(
                        {
                            "kind": typ,
                            "name": name,
                            "line": node.start_point.row + 1,
                            "signature": source[node.start_byte : signature_end].decode("utf-8", "replace")[:500],
                        }
                    )
                    spans.append((node.start_point.row + 1, node.end_point.row + 1, typ))
                    if typ in _FUNCTION_TYPES:
                        next_caller = name
                if typ == "export_statement":
                    symbols.append(
                        {
                            "kind": typ,
                            "name": source[node.start_byte : node.end_byte].decode("utf-8", "replace")[:200],
                            "line": node.start_point.row + 1,
                        }
                    )
                if typ in {"call", "call_expression", "new_expression"}:
                    fn = node.child_by_field_name("function") or node.child_by_field_name("name")
                    if fn:
                        callee = source[fn.start_byte : fn.end_byte].decode("utf-8", "replace")[:100]
                        calls.add(callee)
                        call_graph.append({"caller": caller, "callee": callee, "line": node.start_point.row + 1})
                stack.extend((child, next_caller) for child in reversed(node.children))
            text = source.decode("utf-8", "replace")
            files.append(
                {
                    "path": relative,
                    "symbols": symbols[:100],
                    "calls": sorted(calls)[:150],
                    "call_graph": call_graph[:300],
                    "source": text[:20_000],
                    "snippets": _changed_snippets(text, spans, (changed_lines or {}).get(relative, set()))
                    if changed_lines
                    else text[:_MAX_SNIPPET_CHARS],
                }
            )
        except (OSError, ValueError, RuntimeError):
            continue
    return {"files": files}


def changed_paths_from_diff(diff: str) -> list[str]:
    result = []
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].strip()
            if path != "/dev/null":
                result.append(path)
    return list(dict.fromkeys(result))


# (compiled pattern, severity, explanation, title). Literal indicators are escaped so that
# text such as "eval(" is matched as written instead of being parsed as a regex.
_RISK_INDICATORS = [
    (re.compile(re.escape(text), re.IGNORECASE), severity, explanation, text)
    for text, severity, explanation in [
        ("eval(", "high", "Dynamic code evaluation can execute untrusted input."),
        ("shell=True", "high", "Shell execution can expose command injection risks."),
        ("pickle.loads", "high", "Deserializing untrusted pickle data can execute code."),
        ("verify=False", "medium", "TLS certificate verification is disabled."),
        ("except:", "low", "A bare exception handler can hide failures."),
    ]
] + [
    (
        re.compile(r"password\s*=\s*['\"]", re.IGNORECASE),
        "high",
        "A credential-like literal appears in the change.",
        r"password\s*=\s*['\"]",
    ),
]


def deterministic_findings(diff: str, context: dict[str, Any]) -> list[Finding]:
    """Heuristic risk indicators in changed files, used when the model reports no findings."""
    findings: list[Finding] = []
    for file in context.get("files", []):
        for pattern, severity, explanation, title in _RISK_INDICATORS:
            match = pattern.search(file["source"])
            if match:
                findings.append(
                    Finding(
                        severity=severity,
                        title=f"Potential risk: {title}",
                        detail=explanation,
                        file=file["path"],
                        line=file["source"][: match.start()].count("\n") + 1,
                    )
                )
    if not findings:
        findings.append(
            Finding(
                severity="info",
                title="No obvious risky pattern detected",
                detail="Static checks are heuristic; generated tests provide additional regression coverage.",
            )
        )
    return findings[:20]
