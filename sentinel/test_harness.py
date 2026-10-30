"""Prepare generated pytest code without executing it on the host."""

import ast
import builtins
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from sentinel.models import GeneratedTest


def _module_for_path(path: str) -> str:
    source = Path(path)
    if source.name == "__init__.py":
        source = source.parent
    else:
        source = source.with_suffix("")
    return ".".join(part for part in source.parts if part not in {".", ""})


def _changed_symbols(source_dir: Path, context: dict[str, Any]) -> dict[str, list[tuple[str, str]]]:
    symbols: dict[str, list[tuple[str, str]]] = {}
    for item in context.get("files", []):
        relative = item.get("path", "")
        if not relative.endswith(".py"):
            continue
        path = source_dir / relative
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative)
        except (OSError, SyntaxError, UnicodeError):
            continue
        module = _module_for_path(relative)
        for node in tree.body:
            names: list[str] = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names.extend(target.id for target in targets if isinstance(target, ast.Name))
            for name in names:
                symbols.setdefault(name, []).append((module, relative))
    return symbols


def _ruff_undefined_names(code: str, filename: str) -> list[str]:
    executable = shutil.which("ruff")
    command = [executable, "check"] if executable else [sys.executable, "-m", "ruff", "check"]
    if not executable and importlib.util.find_spec("ruff") is None:
        return _fallback_undefined_names(code)
    command += ["--select", "F821", "--output-format", "json", "--stdin-filename", filename, "-"]
    try:
        result = subprocess.run(command, input=code, capture_output=True, text=True, timeout=10, check=False)
        diagnostics = json.loads(result.stdout or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return _fallback_undefined_names(code)
    return list(dict.fromkeys(item["message"].split("`")[1] for item in diagnostics
                              if item.get("code") == "F821" and "`" in item.get("message", "")))


def _fallback_undefined_names(code: str) -> list[str]:
    """Small dependency-free fallback for module-level generated test snippets."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    bound = set(dir(builtins))
    loaded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                loaded.add(node.id)
            elif isinstance(node.ctx, (ast.Store, ast.Param)):
                bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bound.update(arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs))
                if node.args.vararg:
                    bound.add(node.args.vararg.arg)
                if node.args.kwarg:
                    bound.add(node.args.kwarg.arg)
        elif isinstance(node, ast.Import):
            bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            bound.update(alias.asname or alias.name for alias in node.names)
    return sorted(loaded - bound)


def _local_import_errors(tree: ast.Module, source_dir: Path) -> list[str]:
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module_path = source_dir.joinpath(*alias.name.split("."))
                if module_path.with_suffix(".py").is_file() or (module_path / "__init__.py").is_file():
                    continue
                # Imports of installed packages and the standard library are not host-imported.
                if alias.name.split(".")[0] in sys.stdlib_module_names or importlib.util.find_spec(alias.name.split(".")[0]):
                    continue
        elif isinstance(node, ast.ImportFrom) and node.module:
            module_path = source_dir.joinpath(*node.module.split("."))
            source_file = module_path.with_suffix(".py")
            package_file = module_path / "__init__.py"
            if not source_file.is_file() and not package_file.is_file():
                continue
            selected = source_file if source_file.is_file() else package_file
            try:
                module_tree = ast.parse(selected.read_text(encoding="utf-8"), filename=str(selected))
            except (OSError, SyntaxError, UnicodeError):
                errors.append(f"Could not parse imported project module {node.module!r}.")
                continue
            exports = {item.name for item in module_tree.body
                       if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            exports.update(target.id for item in module_tree.body if isinstance(item, (ast.Assign, ast.AnnAssign))
                           for target in (item.targets if isinstance(item, ast.Assign) else [item.target])
                           if isinstance(target, ast.Name))
            for alias in node.names:
                if alias.name != "*" and alias.name not in exports:
                    errors.append(f"Project symbol {alias.name!r} is not defined in {node.module!r}.")
    return errors


def prepare_generated_test(test: GeneratedTest, source_dir: Path, context: dict[str, Any]) -> tuple[GeneratedTest, list[str]]:
    """Add deterministic imports and validate syntax, names, and local imported symbols."""
    imports = list(test.imports)
    fixes = list(test.harness_fixes_applied)
    code = "\n".join([*imports, test.test_code]).strip() + "\n"
    try:
        tree = ast.parse(code, filename=test.path)
    except SyntaxError as exc:
        return test, [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    undefined = _ruff_undefined_names(code, test.path)
    if "pytest" in undefined:
        imports.append("import pytest")
        fixes.append("Added `import pytest` because the test references pytest without importing it.")
        code = "\n".join([*imports, test.test_code]).strip() + "\n"
        tree = ast.parse(code, filename=test.path)
        undefined = _ruff_undefined_names(code, test.path)

    changed_symbols = _changed_symbols(source_dir, context)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.update(alias.asname or alias.name for alias in node.names)
    new_symbol_imports = []
    for name in undefined:
        matches = changed_symbols.get(name, [])
        if name not in imported and len(matches) == 1:
            module, relative = matches[0]
            module_path = source_dir.joinpath(*module.split("."))
            if relative.endswith("/__init__.py") or relative == "__init__.py":
                module = module_path.as_posix().replace("/", ".")
            new_symbol_imports.append(f"from {module} import {name}")
            imported.add(name)
            fixes.append(f"Imported changed project symbol `{name}` from `{module}`.")
    if new_symbol_imports:
        imports.extend(new_symbol_imports)
        code = "\n".join([*imports, test.test_code]).strip() + "\n"
        tree = ast.parse(code, filename=test.path)
        undefined = _ruff_undefined_names(code, test.path)

    errors = [f"Undefined name `{name}` (Ruff F821)." for name in undefined]
    errors.extend(_local_import_errors(tree, source_dir))
    prepared = test.model_copy(update={"imports": imports, "harness_fixes_applied": fixes})
    return prepared, list(dict.fromkeys(errors))
