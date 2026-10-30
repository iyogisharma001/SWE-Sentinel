from sentinel.config import Settings
from sentinel.models import CorrectedTest, GeneratedTest
from sentinel.test_harness import prepare_generated_test
from sentinel.workflow import SentinelWorkflow


def test_pytest_nameerror_report_output_is_fixed_before_container(tmp_path):
    test = GeneratedTest(
        path="tests/test_sentinel_generated_1_1.py",
        imports=[],
        test_code=("def test_missing_claim():\n"
                   "    with pytest.raises(ValueError):\n"
                   "        raise ValueError()\n"),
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
    import_test = GeneratedTest(path="tests/test_generated.py", imports=["from claims import missing_symbol"],
                               test_code="def test_missing():\n    assert missing_symbol()\n", rationale="bad")
    _, import_errors = prepare_generated_test(import_test, tmp_path, {})
    assert any("missing_symbol" in error and "not defined" in error for error in import_errors)


def test_any_preflight_error_stops_before_the_first_container(monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=0))
    tests = [
        GeneratedTest(path="tests/test_sentinel_generated_1_1.py", rationale="valid",
                      test_code="def test_pytest_reference():\n    with pytest.raises(ValueError):\n        raise ValueError()\n"),
        GeneratedTest(path="tests/test_sentinel_generated_1_2.py", rationale="syntax",
                      test_code="def test_broken(:\n    pass\n"),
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
    test = GeneratedTest(path="tests/test_sentinel_generated_1_1.py", imports=["import pytest"],
                         test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
                         rationale="error case")
    results = iter([
        {"exit_code": 0, "output": "existing tests passed"},
        {"exit_code": 1, "output": "NameError: name 'pytest' is not defined\n" + test.content},
        {"exit_code": 0, "output": "1 passed"},
    ])
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    repairs = []

    def repair(current, trace):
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
    test = GeneratedTest(path="tests/test_sentinel_generated_1_1.py", imports=["import pytest"],
                         test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
                         rationale="error case")
    results = iter([
        {"exit_code": 0, "output": "existing tests passed"},
        {"exit_code": 1, "output": "ImportError: bad generated import"},
        {"exit_code": 1, "output": "ImportError: still bad"},
        {"exit_code": 1, "output": "ImportError: still bad"},
    ])
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    calls = []

    def repair(current, trace):
        calls.append(trace)
        return CorrectedTest(imports=["import pytest"], test_code=current.test_code)

    monkeypatch.setattr(workflow.agents, "repair_test", repair)
    updates = workflow._run({"root": str(tmp_path), "number": 1, "tests": [test], "attempts": 0})

    assert len(calls) == 2
    assert updates["test_repair_attempts"] == [2]
    assert updates["failure_category"] == "test_code_errors"


def test_base_side_test_error_also_uses_test_repair_loop(monkeypatch, tmp_path):
    workflow = SentinelWorkflow(Settings(_env_file=None, max_test_repair_attempts=2))
    test = GeneratedTest(path="tests/test_sentinel_generated_1_1.py", imports=["import pytest"],
                         test_code="def test_raises():\n    with pytest.raises(ValueError):\n        raise ValueError()\n",
                         rationale="error case")
    results = iter([
        {"exit_code": 1, "output": "NameError: name 'pytest' is not defined"},
        {"exit_code": 0, "output": "1 passed on head"},
        {"exit_code": 0, "output": "1 passed on base"},
    ])
    monkeypatch.setattr(workflow.sandbox, "run", lambda *args, **kwargs: next(results))
    traces = []

    def repair(current, trace):
        traces.append(trace)
        return CorrectedTest(imports=["import pytest"], test_code=current.test_code)

    monkeypatch.setattr(workflow.agents, "repair_test", repair)
    updates = workflow._verify_baseline({
        "root": str(tmp_path), "base_root": str(tmp_path), "context": {}, "tests": [test],
        "head_test_results": [{"head_exit_code": 0, "output": "1 passed on head", "test_repair_attempts": 0}],
        "test_repair_attempts": [0], "output": "head run",
    })

    assert traces == ["NameError: name 'pytest' is not defined"]
    assert updates["test_repair_attempts"] == [1]
    assert updates["test_evidence"][0]["test_repair_attempts"] == 1
    assert updates["head_test_results"][0]["test_repair_attempts"] == 1
    assert updates["test_evidence"][0]["classification"] == "CONTROL"
