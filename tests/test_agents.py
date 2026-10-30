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

    def create(self, **kwargs):
        self.messages.append(kwargs["messages"])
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
        return {"tests": [{"path": "tests/test_any.py", "content": "def test_ok(): pass", "rationale": "case"}]}

    monkeypatch.setattr(engine, "_tool_call", fake_call)
    engine.synthesize_tests({}, "", "")

    assert "Prefer asserting exception types over exact message strings" in observed["task"]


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
