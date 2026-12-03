"""The model must receive a prompt that fits its context window, built from the changed code only."""

import json
from types import SimpleNamespace

from sentinel.agents import AgentEngine, model_payload
from sentinel.analysis import changed_lines_from_diff, parse_context
from sentinel.config import Settings
from sentinel.models import AnalysisResult, GeneratedTest
from sentinel.reporting import report_markdown

BIG_MODULE = "".join(f"def helper_{i}(x):\n    return x + {i}\n\n\n" for i in range(800)) + (
    "def interpose(el, seq):\n    inposed = iter(seq)\n    try:\n        next(inposed)\n"
    "    except StopIteration:\n        return iter([])\n    return inposed\n"
)


def test_changed_lines_come_from_the_new_side_of_each_hunk():
    diff = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "@@ -10,3 +10,4 @@ def f():\n     a = 1\n-    b = 2\n+    b = 3\n+    c = 4\n     return a\n"
        "@@ -40,2 +41,1 @@\n-    gone()\n     keep()\n"
        "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n"
    )

    assert changed_lines_from_diff(diff) == {"pkg/mod.py": {11, 12, 41}, "new.py": {1, 2}}


def test_snippets_contain_only_the_function_around_the_change(tmp_path):
    (tmp_path / "itertoolz.py").write_bytes(BIG_MODULE.encode())
    changed_line = BIG_MODULE.splitlines().index("    except StopIteration:") + 1

    context = parse_context(tmp_path, ["itertoolz.py"], {"itertoolz.py": {changed_line}})
    snippet = context["files"][0]["snippets"]

    assert "def interpose(el, seq):" in snippet and "return inposed" in snippet
    assert "helper_799" not in snippet and "helper_0" not in snippet
    assert snippet.startswith("# lines ")
    assert context["files"][0]["source"] == BIG_MODULE[:20_000]  # capped full source stays local for heuristics


def test_payload_fits_budget_and_trims_tests_before_source():
    context = {
        "files": [
            {"path": "tests/test_mod.py", "snippets": "t" * 50_000},
            {"path": "pkg/mod.py", "snippets": "s" * 50_000},
        ]
    }

    payload = model_payload(context, "d" * 80_000, "r" * 20_000, budget_chars=6_000)

    assert len(json.dumps(payload)) <= 6_000
    assert [item["path"] for item in payload["files"]] == ["pkg/mod.py", "tests/test_mod.py"]
    assert payload["diff"].endswith("...[truncated]")
    assert "source" not in json.dumps(payload) and "call_graph" not in payload


def test_synthesis_prompt_for_a_large_file_fits_a_4096_token_window(tmp_path):
    (tmp_path / "itertoolz.py").write_bytes(BIG_MODULE.encode())
    diff = "diff --git a/itertoolz.py b/itertoolz.py\n--- a/itertoolz.py\n+++ b/itertoolz.py\n@@ -1600,1 +1600,2 @@\n"
    context = parse_context(tmp_path, ["itertoolz.py"], changed_lines_from_diff(diff + "+x\n"))
    engine = AgentEngine(Settings(_env_file=None, openai_api_key="test", llm_context_tokens=4096))
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        raise RuntimeError("stop after capturing the request")

    engine.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    tests = engine.synthesize_tests(context, diff + ("+x\n" * 5_000), "PR body " * 2_000)

    user_message = requests[0]["messages"][1]["content"]
    system_and_schema = len(requests[0]["messages"][0]["content"]) + len(json.dumps(requests[0]["tools"]))
    # ~3 characters per token: system + schema + user message must leave room for the reply.
    assert (len(user_message) + system_and_schema) / 3 < 4096 - 500
    assert user_message.startswith("Task: Synthesize minimal executable regression tests")
    assert engine.failure_category == "llm_request_failure"
    assert tests[0].origin == "fallback"


def test_report_says_when_the_model_produced_no_usable_tests():
    fallback = GeneratedTest(path="tests/test_sentinel_smoke.py", rationale="smoke", origin="fallback")
    result = AnalysisResult(
        status="passed",
        repository="o/r",
        pull_number=1,
        summary="",
        tests=[fallback],
        failure_category="llm_parse_failure",
    )

    text = report_markdown(result)

    assert "The model returned no usable tests" in text and "`llm_parse_failure`" in text
    assert "never regression evidence" in text
