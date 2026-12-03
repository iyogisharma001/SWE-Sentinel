from pathlib import Path

from sentinel.analysis import changed_paths_from_diff, parse_context


def test_changed_paths_are_unique_and_exclude_deleted_files():
    diff = """--- a/old.py
+++ /dev/null
--- /dev/null
+++ b/new.py
--- a/new.py
+++ b/new.py
"""
    assert changed_paths_from_diff(diff) == ["new.py"]


def test_tree_sitter_context_contains_signatures_and_caller_edges(tmp_path: Path):
    (tmp_path / "service.py").write_text(
        "def outer(value):\n    return inner(value)\n\ndef inner(value):\n    return value\n", encoding="utf-8"
    )
    context = parse_context(tmp_path, ["service.py"])
    item = context["files"][0]
    assert {symbol["name"] for symbol in item["symbols"]} >= {"outer", "inner"}
    assert any(edge["caller"] == "outer" and edge["callee"] == "inner" for edge in item["call_graph"])
    assert "value" in next(symbol["signature"] for symbol in item["symbols"] if symbol["name"] == "outer")
