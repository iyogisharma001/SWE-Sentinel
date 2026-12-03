from sentinel.config import Settings
from sentinel.models import CorrectedTest, GeneratedTest
from sentinel.test_harness import prepare_generated_test
from sentinel.workflow import SentinelWorkflow


def test_pytest_nameerror_report_output_is_fixed_before_container(tmp_path):
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=[],
        test_code=("def test_missing_claim():\n    with pytest.raises(ValueError):\n        raise ValueError()\n"),
        rationale="Check missing claims",
    )

    prepared, errors = prepare_generated_test(test, tmp_path, {})

    assert errors == []
    assert prepared.content.startswith("import pytest\n")
    assert prepared.harness_fixes_applied == [
        "Added `import pytest` because the test references pytest without importing it."
    ]


def test_host_preflight_rejects_syntax_and_unresolved_project_import(tmp_path):
    syntax_test = GeneratedTest(path="tests/test_generated.py", test_code="def test_bad(:\n pass", rationale="bad")
    _, syntax_errors = prepare_generated_test(syntax_test, tmp_path, {})
    assert syntax_errors and "SyntaxError" in syntax_errors[0]

    (tmp_path / "claims.py").write_text("def actual_symbol():\n    return 1\n", encoding="utf-8")
    import_test = GeneratedTest(
        path="tests/test_generated.py",
        imports=["from claims import missing_symbol"],
        test_code="def test_missing():\n    assert missing_symbol()\n",
        rationale="bad",
    )
    _, import_errors = prepare_generated_test(import_test, tmp_path, {})
    assert any("missing_symbol" in error and "not defined" in error for error in import_errors)


def test_any_preflight_error_stops_before_the_first_container(monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=0))
    tests = [
        GeneratedTest(
            path="tests/test_sentinel_generated_1_1.py",
            rationale="valid",
            test_code="def test_pytest_reference():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
        ),
        GeneratedTest(
            path="tests/test_sentinel_generated_1_2.py", rationale="syntax", test_code="def test_broken(:\n    pass\n"
        ),
    ]
    calls = []

    def run_sandbox(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Docker must not start before every generated test passes pre-flight")

    monkeypatch.setattr(workflow.sandbox, "run", run_sandbox)
    updates = workflow._run({"root": str(tmp_path), "number": 1, "tests": tests, "attempts": 0})

    assert calls == []
    assert updates["failure_category"] == "test_code_errors"
    assert updates["test_evidence"][0]["harness_fixes_applied"] == [
        "Added `import pytest` because the test references pytest without importing it."
    ]
    assert updates["test_evidence"][1]["classification"] == "BAD_TEST_ERROR"


def test_runtime_test_error_uses_separate_test_repair_loop_and_logs_attempt(caplog, monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=2))
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=["import pytest"],
        test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
        rationale="error case",
    )
    results = iter(
        [
            {"exit_code": 0, "output": "existing tests passed"},
            {"exit_code": 1, "output": "NameError: name 'pytest' is not defined\n" + test.content},
            {"exit_code": 0, "output": "1 passed"},
        ]
    )
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    repairs = []

    def repair(current, trace, **_):
        repairs.append((current, trace))
        return CorrectedTest(imports=["import pytest"], test_code=current.test_code)

    monkeypatch.setattr(workflow.agents, "repair_test", repair)
    updates = workflow._run({"root": str(tmp_path), "number": 1, "tests": [test], "attempts": 0})

    assert updates["head_test_results"][0]["head_exit_code"] == 0
    assert updates["test_repair_attempts"] == [1]
    assert len(repairs) == 1
    assert "NameError: name 'pytest' is not defined" in repairs[0][1]
    assert "TEST-REPAIR attempt 1/2" in caplog.text


def test_test_repair_loop_stops_at_configured_cap(monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=2))
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=["import pytest"],
        test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
        rationale="error case",
    )
    results = iter(
        [
            {"exit_code": 0, "output": "existing tests passed"},
            {"exit_code": 1, "output": "ImportError: bad generated import"},
            {"exit_code": 1, "output": "ImportError: still bad"},
            {"exit_code": 1, "output": "ImportError: still bad"},
        ]
    )
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    calls = []

    def repair(current, trace, **_):
        calls.append(trace)
        return CorrectedTest(imports=["import pytest"], test_code=current.test_code)

    monkeypatch.setattr(workflow.agents, "repair_test", repair)
    updates = workflow._run({"root": str(tmp_path), "number": 1, "tests": [test], "attempts": 0})

    assert len(calls) == 2
    assert updates["test_repair_attempts"] == [2]
    assert updates["failure_category"] == "test_code_errors"


def test_base_side_test_error_also_uses_test_repair_loop(monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=2))
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=["import pytest"],
        test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
        rationale="error case",
    )
    results = iter(
        [
            {"exit_code": 1, "output": "NameError: name 'pytest' is not defined"},
            {"exit_code": 0, "output": "1 passed on head"},
            {"exit_code": 0, "output": "1 passed on base"},
        ]
    )
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    traces = []

    def repair(current, trace, **_):
        traces.append(trace)
        return CorrectedTest(imports=["import pytest"], test_code=current.test_code)

    monkeypatch.setattr(workflow.agents, "repair_test", repair)
    updates = workflow._verify_baseline(
        {
            "root": str(tmp_path),
            "base_root": str(tmp_path),
            "context": {},
            "tests": [test],
            "head_test_results": [{"head_exit_code": 0, "output": "1 passed on head", "test_repair_attempts": 0}],
            "test_repair_attempts": [0],
            "output": "head run",
        }
    )

    assert traces == ["NameError: name 'pytest' is not defined"]
    assert updates["test_repair_attempts"] == [1]
    assert updates["test_evidence"][0]["test_repair_attempts"] == 1
    assert updates["head_test_results"][0]["test_repair_attempts"] == 1
    assert updates["test_evidence"][0]["classification"] == "CONTROL"


def _claims_project(root):
    (root / "src" / "auth").mkdir(parents=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "auth" / "claims.py").write_text(
        "class InvalidToken(Exception):\n    pass\n\n\ndef get_subject(payload):\n    return payload['sub']\n",
        encoding="utf-8",
    )
    return {"files": [{"path": "src/auth/claims.py"}]}


def _import_test(*imports):
    return GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=list(imports),
        test_code="def test_subject():\n    assert get_subject({'sub': 'a'}) == 'a'\n",
        rationale="subject",
    )


def test_correct_project_import_passes_preflight(tmp_path):
    context = _claims_project(tmp_path)
    _, errors = prepare_generated_test(_import_test("from src.auth.claims import get_subject"), tmp_path, context)
    assert errors == []


def test_unresolvable_imports_are_rejected_with_correct_path_hint(tmp_path):
    context = _claims_project(tmp_path)
    for bad in ("from auth.claims import get_subject", "from claims import get_subject"):
        _, errors = prepare_generated_test(_import_test(bad), tmp_path, context)
        assert any("cannot be imported in the sandbox" in error for error in errors), bad
        assert any("from src.auth.claims import InvalidToken, get_subject" in error for error in errors), bad

    test = _import_test("import auth.claims", "from src.auth.claims import get_subject")
    _, errors = prepare_generated_test(test, tmp_path, context)
    assert any("'auth.claims' cannot be imported" in error for error in errors)


def test_packages_missing_from_sandbox_image_are_rejected(tmp_path):
    # Installed on the host (Sentinel depends on httpx) but not in the sandbox image.
    test = GeneratedTest(
        path="tests/test_generated.py",
        imports=["import httpx", "from fastapi import FastAPI"],
        test_code="def test_a():\n    assert httpx and FastAPI\n",
        rationale="r",
    )
    _, errors = prepare_generated_test(test, tmp_path, {})
    assert any("'httpx'" in error for error in errors)
    assert any("'fastapi'" in error for error in errors)


def test_stdlib_pytest_submodule_and_reexport_imports_are_accepted(tmp_path):
    context = _claims_project(tmp_path)
    (tmp_path / "src" / "auth" / "__init__.py").write_text(
        "from src.auth.claims import get_subject\n", encoding="utf-8"
    )
    test = GeneratedTest(
        path="tests/test_generated.py",
        imports=[
            "import json",
            "import os.path",
            "import pytest",
            "from src.auth import claims",
            "from src.auth import get_subject",
        ],
        test_code="def test_a():\n    assert json and os and pytest and claims and get_subject\n",
        rationale="r",
    )
    _, errors = prepare_generated_test(test, tmp_path, context)
    assert errors == []


def test_relative_imports_are_rejected(tmp_path):
    test = GeneratedTest(
        path="tests/test_generated.py",
        imports=["from .helpers import thing"],
        test_code="def test_a():\n    assert thing\n",
        rationale="r",
    )
    _, errors = prepare_generated_test(test, tmp_path, {})
    assert any("Relative imports" in error for error in errors)


def test_missing_symbol_from_package_init_is_imported_by_dotted_module(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    test = GeneratedTest(
        path="tests/test_generated.py", test_code="def test_a():\n    assert helper() == 1\n", rationale="r"
    )
    prepared, errors = prepare_generated_test(test, tmp_path, {"files": [{"path": "pkg/__init__.py"}]})
    assert errors == []
    assert "from pkg import helper" in prepared.imports


def test_base_revision_runs_the_repaired_test_not_the_model_original(monkeypatch, tmp_path):
    head, base = tmp_path / "head", tmp_path / "base"
    head.mkdir()
    base.mkdir()
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=0))
    # The model forgot `import pytest`; host pre-flight adds it before any container starts.
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        rationale="error case",
        test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
    )
    contents = []

    def run_sandbox(source, tests, **kwargs):
        contents.extend((source, item["content"]) for item in tests)
        return {"exit_code": 0, "output": "1 passed"}

    monkeypatch.setattr(workflow.sandbox, "run", run_sandbox)
    updates = workflow._run({"root": str(head), "base_root": str(base), "number": 1, "tests": [test], "attempts": 0})

    base_contents = [content for source, content in contents if source == base]
    assert base_contents and all(content.startswith("import pytest\n") for content in base_contents)
    assert updates["tests"][0].imports == ["import pytest"]
    assert updates["test_evidence"][0]["classification"] == "CONTROL"
