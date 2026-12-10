from pathlib import Path
from typing import Any

from sentinel.models import Finding

SUPPORTED = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "tsx"}


def parse_context(root: Path, changed_paths: list[str]) -> dict[str, Any]:
    """Parse changed files with Tree-sitter and collect declarations/call names."""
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
            stack = [(tree.root_node, "<module>")]
            while stack:
                node, caller = stack.pop()
                typ = node.type
                next_caller = caller
                if typ in {"function_definition", "function_declaration", "method_definition", "class_definition", "class_declaration", "interface_declaration"}:
                    name_node = node.child_by_field_name("name")
                    name = source[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace") if name_node else "<anonymous>"
                    body = node.child_by_field_name("body")
                    signature_end = body.start_byte if body else node.end_byte
                    symbols.append({"kind": typ, "name": name, "line": node.start_point.row + 1,
                                    "signature": source[node.start_byte:signature_end].decode("utf-8", "replace")[:500]})
                    if typ in {"function_definition", "function_declaration", "method_definition"}:
                        next_caller = name
                if typ == "export_statement":
                    symbols.append({"kind": typ, "name": source[node.start_byte:node.end_byte].decode("utf-8", "replace")[:200], "line": node.start_point.row + 1})
                if typ in {"call", "call_expression", "new_expression"}:
                    fn = node.child_by_field_name("function") or node.child_by_field_name("name")
                    if fn:
                        callee = source[fn.start_byte:fn.end_byte].decode("utf-8", "replace")[:100]
                        calls.add(callee)
                        call_graph.append({"caller": caller, "callee": callee, "line": node.start_point.row + 1})
                stack.extend((child, next_caller) for child in reversed(node.children))
            files.append({"path": relative, "symbols": symbols[:100], "calls": sorted(calls)[:150],
                          "call_graph": call_graph[:300], "source": source.decode("utf-8", "replace")[:20_000]})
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


def deterministic_findings(diff: str, context: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    import re
    indicators = [
        (r"\beval\s*\(", "high", "Dynamic code evaluation can execute untrusted input."),
        (r"\bshell\s*=\s*True\b", "high", "Shell execution can expose command injection risks."),
        (r"\bpickle\.loads\s*\(", "high", "Deserializing untrusted pickle data can execute code."),
        (r"\bverify\s*=\s*False\b", "medium", "TLS certificate verification is disabled."),
        (r"\bexcept\s*:", "low", "A bare exception handler can hide failures."),
        (r"\bpassword\s*=\s*['\"]", "high", "A credential-like literal appears in the change."),
    ]
    for file in context.get("files", []):
        for pattern, severity, explanation in indicators:
            match = re.search(pattern, file["source"], re.IGNORECASE)
            if match:
                line = file["source"][:match.start()].count("\n") + 1
                findings.append(Finding(severity=severity, title=f"Potential risk: {pattern}", detail=explanation, file=file["path"], line=line))
    if not findings:
        findings.append(Finding(severity="info", title="No obvious risky pattern detected", detail="Static checks are heuristic; generated tests provide additional regression coverage."))
    return findings[:20]

