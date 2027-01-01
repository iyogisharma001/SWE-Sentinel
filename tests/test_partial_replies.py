"""One invalid part of a model reply must not cost us the valid tests in it.

Fixtures in fixtures/model_replies/ are real model replies to PRs pytoolz/toolz#603 and
more-itertools#1338/#1359. Long text is shortened; the broken structure is kept exactly.
Replies written inline in this file are made up.
"""

import json
import logging
from pathlib import Path

import pytest
from test_agents import _engine, _response

from sentinel import agents
from sentinel.config import Settings
from sentinel.test_harness import prepare_generated_test
from sentinel.workflow import SentinelWorkflow

FIXTURES = Path(__file__).parent / "fixtures" / "model_replies"
GOOD_PATCH = {"path": "app.py", "diff": "--- a/app.py\n+++ b/app.py\n", "rationale": "r"}
NOTHING_VALID = json.dumps({"findings": [], "tests": [{"path": "only_a_path.py"}], "patch": None})


def _fixture(name):
    return (FIXTURES / f"{name}.json").read_text(encoding="utf-8")


def _test(name, **changes):
    test = {
        "path": f"{name}.py",
        "rationale": "r",
        "imports": [],
        "test_code": f"def test_{name}():\n    assert [{{}}]\n",
    }
    return {**test, **changes}


def _reply(tests, findings=(), patch=None):
    return json.dumps({"findings": list(findings), "tests": tests, "patch": patch})


def _synthesize(*replies):
    engine, completions = _engine([_response(reply) for reply in replies])
    return engine.synthesize_tests({}, "diff"), engine, completions


# --- real replies ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "functions"),
    [
        # `patch` sent as text holding two patches; both tests are fine.
        ("toolz_603", ["test_partition_all_invalid_length", "test_partition_all_typo_in_error_message"]),
        # `tests` sent as text without its final `]`.
        ("more_itertools_1359_first", ["test_negative_repeat_raises_value_error"]),
        # `tests` sent as text without the last `}` and `]`; every string is closed.
        ("more_itertools_1359_retry", ["test_negative_repeat_raises_value_error"]),
    ],
)
def test_real_reply_keeps_its_tests_with_one_model_call(name, functions):
    tests, engine, completions = _synthesize(_fixture(name))

    assert len(tests) == len(functions)
    assert all(f"def {function}()" in test.test_code for test, function in zip(tests, functions, strict=True))
    assert len(completions.messages) == 1
    assert engine.failure_category == "none"


def test_patch_sent_as_text_becomes_none():
    engine, _ = _engine([_response(_fixture("toolz_603"))])

    result = engine._tool_call("synthesize", {})

    assert result["patch"] is None
    assert len(result["tests"]) == 2


def test_kept_test_with_broken_python_is_still_rejected_by_preflight(tmp_path):
    tests, _, _ = _synthesize(_fixture("more_itertools_1338"))
    assert len(tests) == 1

    _, failures = SentinelWorkflow(Settings(_env_file=None)).runner.preflight(tests, tmp_path, {})

    _, errors = prepare_generated_test(tests[0], tmp_path, {})
    assert list(failures) == [0]
    assert "unmatched ']'" in " ".join(errors)


# --- dropping only the invalid items ------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        _reply([_test("good")], patch={}),
        _reply([_test("good")], findings=[{"severity": "blocker", "title": "t", "detail": "d"}]),
        _reply([_test("good")], findings="not a list"),
        _reply([{"path": "bad.py"}, _test("good")]),
        _reply([_test("good"), _test("empty", test_code=" ")]),
        _reply([_test("good"), "not an object"]),
    ],
    ids=["bad-patch", "unknown-severity", "findings-not-a-list", "bad-test", "empty-test-code", "test-not-an-object"],
)
def test_one_valid_test_means_exactly_one_model_call(reply):
    tests, engine, completions = _synthesize(reply, _reply([_test("from_retry")]))

    assert [test.path for test in tests] == ["good.py"]
    assert len(completions.messages) == 1
    assert engine.failure_category == "none"


def test_unknown_severity_drops_only_that_finding():
    findings = [
        {"severity": "blocker", "title": "bad", "detail": "d"},
        {"severity": "low", "title": "ok", "detail": "d"},
    ]
    engine, completions = _engine([_response(_reply([], findings=findings))])

    assert [finding.title for finding in engine.analyze({}, "diff")] == ["ok"]
    assert len(completions.messages) == 1


def test_valid_patch_survives_an_invalid_test():
    engine, completions = _engine([_response(_reply([{"path": "bad.py"}], patch=GOOD_PATCH))])

    assert engine.propose_patch({}, "diff", "error").path == "app.py"
    assert len(completions.messages) == 1


# --- tests sent as JSON text ---------------------------------------------------------------


def _legacy(name):
    test = _test(name)
    return {**{key: test[key] for key in ("path", "rationale", "imports")}, "content": test["test_code"]}


TWO = json.dumps([_test("a"), _test("b")])
TWO_LEGACY = json.dumps([_legacy("a"), _legacy("b")])
NO_RATIONALE = json.dumps([_test("a"), {k: v for k, v in _test("b").items() if k != "rationale"}])


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (TWO, ["a.py", "b.py"]),
        (TWO[:-1], ["a.py", "b.py"]),
        (TWO[:-2], ["a.py", "b.py"]),
        (TWO_LEGACY[:-2], ["a.py", "b.py"]),
        (TWO[:-12], ["a.py"]),
        (TWO[:-3] + '\\"', ["a.py"]),
        (NO_RATIONALE[:-2], ["a.py"]),
        (TWO[:-2] + ",", ["a.py"]),
    ],
    ids=[
        "complete",
        "missing-list-bracket",
        "missing-both-brackets",
        "missing-both-brackets-legacy-content",
        "stops-inside-string",
        "stops-after-escaped-quote",
        "cut-off-test-lacks-a-field",
        "stops-after-comma",
    ],
)
def test_tests_sent_as_text(text, kept):
    tests, _, completions = _synthesize(_reply(text))

    assert [test.path for test in tests] == kept
    # Code is never completed or changed.
    assert [test.test_code for test in tests] == [_test(path.removesuffix(".py"))["test_code"] for path in kept]
    assert len(completions.messages) == 1


def test_legacy_content_field_still_works():
    tests, _, completions = _synthesize(_reply([_legacy("old"), {"path": "bad.py"}]))

    assert [test.test_code for test in tests] == [_test("old")["test_code"]]
    assert len(completions.messages) == 1


# --- retry and failure -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        NOTHING_VALID,
        _reply(json.dumps([_test("a")])[:-12]),
        _reply("no list here"),
        _reply([], patch={}),
        # The whole reply is cut off, so the only complete object inside it is a single test.
        _reply([_test("a")])[:-18],
    ],
    ids=["invalid-test", "text-stops-inside-string", "text-without-list", "bad-patch-only", "whole-reply-cut-off"],
)
def test_nothing_valid_retries_once_then_reports_parse_failure(reply):
    tests, engine, completions = _synthesize(reply, reply)

    assert tests == []
    assert len(completions.messages) == 2
    assert "could not be parsed or validated" in completions.messages[1][1]["content"]
    assert engine.failure_category == "llm_parse_failure"


def test_retry_gets_the_reason_and_can_succeed():
    tests, engine, completions = _synthesize(NOTHING_VALID, _reply([_test("good")]))

    assert [test.path for test in tests] == ["good.py"]
    assert "tests[0].rationale: Field required" in completions.messages[1][1]["content"]
    assert engine.failure_category == "none"


def test_empty_reply_with_nothing_rejected_is_accepted():
    tests, engine, completions = _synthesize(_reply([]))

    assert tests == []
    assert len(completions.messages) == 1
    assert engine.failure_category == "none"


# --- logging ---------------------------------------------------------------------------------


def test_drops_and_added_brackets_are_logged_without_model_text(caplog):
    findings = [{"severity": "secret-in-reply", "title": "t", "detail": "d"}]
    with caplog.at_level(logging.WARNING, logger="swe_sentinel.agents"):
        _synthesize(_reply(TWO[:-2], findings=findings, patch={}))

    assert "findings[0].severity: Input should be" in caplog.text
    assert "patch.path: Field required" in caplog.text
    assert "added missing closing brackets" in caplog.text
    assert "secret-in-reply" not in caplog.text


def test_logged_reasons_are_redacted(caplog, monkeypatch):
    def fail(raw):
        raise ValueError("bad reply: test-key and Bearer abc123token")

    monkeypatch.setattr(agents, "extract_json", fail)
    with caplog.at_level(logging.WARNING, logger="swe_sentinel.agents"):
        _synthesize("{}", "{}")

    assert "bad reply: [REDACTED] and Bearer [REDACTED]" in caplog.text
    assert "test-key" not in caplog.text


# --- an empty section can be a valid answer ---------------------------------------------------


def test_no_findings_is_accepted_when_only_the_patch_is_invalid():
    reply = _reply([], patch="a patch sent as text")
    engine, completions = _engine([_response(reply), _response(reply)])

    assert engine.analyze({}, "diff") == []
    assert len(completions.messages) == 1
    assert engine.failure_category == "none"


def test_no_patch_is_accepted_when_only_a_finding_is_invalid():
    reply = _reply([], findings=[{"severity": "blocker", "title": "t", "detail": "d"}])
    engine, completions = _engine([_response(reply), _response(reply)])

    assert engine.propose_patch({}, "diff", "error") is None
    assert len(completions.messages) == 1
    assert engine.failure_category == "none"


def test_only_invalid_findings_still_retry_then_report_parse_failure():
    reply = _reply([], findings=[{"severity": "blocker", "title": "t", "detail": "d"}])
    engine, completions = _engine([_response(reply), _response(reply)])

    assert engine.analyze({}, "diff") == []
    assert len(completions.messages) == 2
    assert engine.failure_category == "llm_parse_failure"


def test_invalid_patch_still_retries_when_a_patch_is_wanted():
    reply = _reply([], patch="a patch sent as text")
    engine, completions = _engine([_response(reply), _response(reply)])

    assert engine.propose_patch({}, "diff", "error") is None
    assert len(completions.messages) == 2
    assert engine.failure_category == "llm_parse_failure"
