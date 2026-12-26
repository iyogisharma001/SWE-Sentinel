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


def module_for_path(path: str) -> str:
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
        module = module_for_path(relative)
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
    return list(
        dict.fromkeys(
            item["message"].split("`")[1]
            for item in diagnostics
            if item.get("code") == "F821" and "`" in item.get("message", "")
        )
    )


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


# Third-party top-level modules available in the default sandbox image (Dockerfile installs
# only pytest). Anything else that is not stdlib or a project module fails inside the container.
SANDBOX_THIRD_PARTY_MODULES = frozenset({"pytest", "_pytest", "pluggy", "iniconfig", "packaging"})


def _project_module_file(source_dir: Path, module: str, test_path: str = "") -> Path | None:
    """Resolve a dotted module the way `python -m pytest` in the workspace root would."""
    roots = [source_dir]
    # pytest's default "prepend" import mode also puts the test file's directory on sys.path
    # when that directory is not a package.
    test_dir = (source_dir / test_path).parent if test_path else None
    if test_dir and test_dir != source_dir and not (test_dir / "__init__.py").is_file():
        roots.append(test_dir)
    for root in roots:
        module_path = root.joinpath(*module.split("."))
        if module_path.with_suffix(".py").is_file():
            return module_path.with_suffix(".py")
        if (module_path / "__init__.py").is_file():
            return module_path / "__init__.py"
    return None


def _is_external_module(module: str) -> bool:
    top = module.split(".")[0]
    return top in sys.stdlib_module_names or top in SANDBOX_THIRD_PARTY_MODULES


def importable_modules(source_dir: Path, context: dict[str, Any]) -> dict[str, list[str]]:
    """Map each changed Python file's import path to its top-level public names."""
    modules: dict[str, list[str]] = {}
    for item in context.get("files", []):
        relative = item.get("path", "")
        if relative.endswith(".py") and (source_dir / relative).is_file():
            modules.setdefault(module_for_path(relative), [])
    for name, matches in _changed_symbols(source_dir, context).items():
        for module, _ in matches:
            if not name.startswith("_"):
                modules.setdefault(module, []).append(name)
    return modules


def import_hint(source_dir: Path, context: dict[str, Any]) -> str:
    """Human/model-readable list of correct import statements for changed project code."""
    lines = []
    for module, names in importable_modules(source_dir, context).items():
        lines.append(f"from {module} import {', '.join(names)}" if names else f"import {module}")
    if not lines:
        return ""
    return "Import changed project code with these exact paths (relative to the repository root):\n" + "\n".join(lines)


def _unimportable(module: str) -> str:
    return (
        f"Module {module!r} cannot be imported in the sandbox: it is not a project "
        "module at that path, the standard library, or pytest."
    )


def _module_exports(module_tree: ast.Module) -> set[str]:
    """Top-level names a module defines or re-exports via its own imports."""
    exports: set[str] = set()
    for item in module_tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            exports.add(item.name)
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            exports.update(target.id for target in targets if isinstance(target, ast.Name))
        elif isinstance(item, (ast.Import, ast.ImportFrom)):
            exports.update((alias.asname or alias.name).split(".")[0] for alias in item.names)
    return exports


def _import_from_errors(node: ast.ImportFrom, source_dir: Path, test_path: str) -> list[str]:
    if node.level:
        return [
            "Relative imports are not supported in generated tests; use an absolute import from the repository root."
        ]
    if not node.module:
        return []
    selected = _project_module_file(source_dir, node.module, test_path)
    if selected is None:
        return [] if _is_external_module(node.module) else [_unimportable(node.module)]
    try:
        exports = _module_exports(ast.parse(selected.read_text(encoding="utf-8"), filename=str(selected)))
    except (OSError, SyntaxError, UnicodeError):
        return [f"Could not parse imported project module {node.module!r}."]
    return [
        f"Project symbol {alias.name!r} is not defined in {node.module!r}."
        for alias in node.names
        if alias.name != "*"
        and alias.name not in exports
        # `from package import submodule` is fine.
        and not _project_module_file(source_dir, f"{node.module}.{alias.name}", test_path)
    ]


def _local_import_errors(tree: ast.Module, source_dir: Path, test_path: str = "") -> list[str]:
    """Imports that would fail inside the sandbox (which has only the project, stdlib, and pytest)."""
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            errors.extend(
                _unimportable(alias.name)
                for alias in node.names
                if not _project_module_file(source_dir, alias.name, test_path) and not _is_external_module(alias.name)
            )
        elif isinstance(node, ast.ImportFrom):
            errors.extend(_import_from_errors(node, source_dir, test_path))
    return errors


def prepare_generated_test(
    test: GeneratedTest, source_dir: Path, context: dict[str, Any]
) -> tuple[GeneratedTest, list[str]]:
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
            module, _ = matches[0]  # module_for_path already maps pkg/__init__.py to `pkg`.
            new_symbol_imports.append(f"from {module} import {name}")
            imported.add(name)
            fixes.append(f"Imported changed project symbol `{name}` from `{module}`.")
    if new_symbol_imports:
        imports.extend(new_symbol_imports)
        code = "\n".join([*imports, test.test_code]).strip() + "\n"
        tree = ast.parse(code, filename=test.path)
        undefined = _ruff_undefined_names(code, test.path)

    errors = [f"Undefined name `{name}` (Ruff F821)." for name in undefined]
    errors.extend(_local_import_errors(tree, source_dir, test.path))
    if errors and (hint := import_hint(source_dir, context)):
        errors.append(hint)
    prepared = test.model_copy(update={"imports": imports, "harness_fixes_applied": fixes})
    return prepared, list(dict.fromkeys(errors))
