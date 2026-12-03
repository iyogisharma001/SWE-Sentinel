import json
from types import SimpleNamespace

from sentinel.agents import AgentEngine, extract_json
from sentinel.config import Settings


def _response(arguments):
    call = SimpleNamespace(function=SimpleNamespace(name="submit_sentinel_artifacts", arguments=arguments))
    message = SimpleNamespace(tool_calls=[call])
    choice = SimpleNamespace(message=message)
    usage = SimpleNamespace(prompt_tokens=11, completion_tokens=7)
    return SimpleNamespace(choices=[choice], usage=usage)


class FakeCompletions:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.messages = []
        self.requests = []

    def create(self, **kwargs):
        self.messages.append(kwargs["messages"])
        self.requests.append(kwargs)
        return next(self.responses)


def _engine(responses):
    engine = AgentEngine(Settings(_env_file=None, openai_api_key="test-key"))
    completions = FakeCompletions(responses)
    engine.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return engine, completions


def test_extract_json_strips_think_block_and_surrounding_text():
    raw = '<think>reasoning here</think> Result: {"findings": [], "tests": [], "patch": null} done'
    assert json.loads(extract_json(raw))["patch"] is None


def test_test_synthesis_prompt_prefers_exception_types(monkeypatch):
    engine = AgentEngine(Settings(_env_file=None))
    observed = {}

    def fake_call(task, context, error=""):
        observed["task"] = task
        return {
            "tests": [
                {"path": "tests/test_any.py", "imports": [], "test_code": "def test_ok(): pass", "rationale": "case"}
            ]
        }

    monkeypatch.setattr(engine, "_tool_call", fake_call)
    engine.synthesize_tests({}, "", "")

    assert "Prefer asserting exception types over exact message strings" in observed["task"]


def test_mocked_model_pytest_nameerror_is_auto_fixed_by_harness(tmp_path):
    from sentinel.test_harness import prepare_generated_test

    broken_output = json.dumps(
        {
            "findings": [],
            "patch": None,
            "tests": [
                {
                    "path": "tests/test_sentinel_generated_1_1.py",
                    "imports": [],
                    "test_code": (
                        "def test_missing_claim():\n    with pytest.raises(ValueError):\n        raise ValueError()\n"
                    ),
                    "rationale": "Check missing claims",
                }
            ],
        }
    )
    settings = Settings(
        _env_file=None,
        openai_api_key="test-key",
        openai_base_url="http://localhost:11434/v1",
        llm_temperature=0,
        llm_thinking="off",
    )
    engine = AgentEngine(settings)
    completions = FakeCompletions([_response(broken_output)])
    engine.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))

    generated = engine.synthesize_tests({}, "diff", "requirement")[0]
    prepared, errors = prepare_generated_test(generated, tmp_path, {})

    assert not errors
    assert "import pytest" in prepared.imports
    assert prepared.harness_fixes_applied == [
        "Added `import pytest` because the test references pytest without importing it."
    ]
    assert completions.requests[0]["temperature"] == 0
    assert completions.requests[0]["extra_body"] == {"reasoning_effort": "none"}
    assert "test_code" in str(completions.requests[0]["tools"])
    assert "imports" in str(completions.requests[0]["tools"])


def test_harness_imports_a_missing_changed_project_symbol(tmp_path):
    from sentinel.models import GeneratedTest
    from sentinel.test_harness import prepare_generated_test

    (tmp_path / "claims.py").write_text("def subject():\n    return 'person'\n", encoding="utf-8")
    test = GeneratedTest(
        path="tests/test_sentinel_generated_2_1.py",
        imports=[],
        test_code="def test_subject():\n    assert subject() == 'person'\n",
        rationale="subject",
    )

    prepared, errors = prepare_generated_test(test, tmp_path, {"files": [{"path": "claims.py"}]})

    assert not errors
    assert "from claims import subject" in prepared.imports
    assert any("subject" in fix for fix in prepared.harness_fixes_applied)


def test_ollama_think_off_setting_is_only_sent_to_ollama_endpoint():
    ollama = AgentEngine(Settings(_env_file=None, openai_base_url="http://localhost:11434/v1", llm_thinking="off"))
    openai = AgentEngine(Settings(_env_file=None, openai_base_url="https://api.example.com/v1", llm_thinking="off"))

    assert ollama._thinking_options() == {"extra_body": {"reasoning_effort": "none"}}
    assert openai._thinking_options() == {}


def test_test_repair_sends_exact_traceback_and_only_test_schema():
    from sentinel.models import GeneratedTest

    traceback = "E NameError: name 'pytest' is not defined"
    corrected = json.dumps({"imports": ["import pytest"], "test_code": "def test_ok(): pass"})
    call = SimpleNamespace(function=SimpleNamespace(name="submit_corrected_test", arguments=corrected))
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
    )
    engine, completions = _engine([response])
    test = GeneratedTest(
        path="tests/test_generated.py",
        imports=[],
        test_code="def test_ok():\n    with pytest.raises(ValueError): pass\n",
        rationale="error",
    )

    result = engine.repair_test(test, traceback)

    assert result.imports == ["import pytest"]
    request = completions.requests[0]
    assert "Exact traceback:\n" + traceback in request["messages"][1]["content"]
    assert "Current test code:" in request["messages"][1]["content"]
    schema = request["tools"][0]["function"]["parameters"]
    assert set(schema["properties"]) == {"imports", "test_code"}
    assert request["temperature"] == 0


def test_model_output_parse_failure_retries_once_with_clear_feedback():
    valid = '{"findings": [], "tests": [], "patch": null}'
    engine, completions = _engine([_response("not-json"), _response(valid)])

    result = engine._tool_call("analyze", {"diff": "sample"})

    assert result == {"findings": [], "tests": [], "patch": None}
    assert len(completions.messages) == 2
    assert "could not be parsed or validated" in completions.messages[1][1]["content"]
    assert engine.prompt_tokens == 22
    assert engine.completion_tokens == 14
    assert engine.failure_category == "none"


def test_model_output_parse_failure_stops_after_one_retry():
    engine, completions = _engine([_response("bad"), _response("still bad")])

    assert engine._tool_call("analyze", {}) is None
    assert len(completions.messages) == 2
    assert engine.failure_category == "llm_parse_failure"


def test_repair_attempts_are_hard_capped_at_three(monkeypatch):
    from sentinel.workflow import SentinelWorkflow

    workflow = SentinelWorkflow(Settings(_env_file=None, max_repair_attempts=50))
    called = False

    def unexpected_patch(*args):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(workflow.agents, "propose_patch", unexpected_patch)
    state = {"attempts": 3, "repo": "org/repo", "number": 1, "context": {}, "diff": ""}

    assert workflow._patch(state) == {"patch": None}
    assert not called
    assert workflow._after_run({"exit_code": 1, "attempts": 3}) == "finish"


def test_test_synthesis_and_repair_prompts_include_import_paths(monkeypatch):
    from sentinel.models import GeneratedTest

    engine = AgentEngine(Settings(_env_file=None))
    seen = {}
    monkeypatch.setattr(engine, "_tool_call", lambda task, context, error="": seen.setdefault("task", task) and None)
    engine.synthesize_tests({"files": [{"path": "src/auth/claims.py"}]}, "diff")
    assert "`from src.auth.claims import ...`" in seen["task"]

    corrected = json.dumps({"imports": [], "test_code": "def test_ok(): pass"})
    call = SimpleNamespace(function=SimpleNamespace(name="submit_corrected_test", arguments=corrected))
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))], usage=None)
    engine, completions = _engine([response])
    test = GeneratedTest(path="tests/test_generated.py", test_code="def test_ok(): pass", rationale="r")
    engine.repair_test(
        test,
        "ModuleNotFoundError: No module named 'auth'",
        import_hint="Import changed project code with these exact paths:\nfrom src.auth.claims import x",
    )
    assert "from src.auth.claims import x" in completions.requests[0]["messages"][1]["content"]
