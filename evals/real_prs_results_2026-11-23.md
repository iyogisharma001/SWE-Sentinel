# SWE-Sentinel on real bug-fix PRs (`qwen3.5:4b`)

**Regression evidence found in 7 of 9 completed bug-fix PRs.** The model returned no usable tests for 1 PR(s).

Generated tests: 17 (2 broken or wrong). Median duration: 520.566s.

| PR | Evidence | Tests | REGRESSION | CONTROL | BAD_TEST_ERROR | BAD_ASSERTION | Duration (s) | Notes |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| iyogisharma001/sentinel-demo#1 | yes | 5 | 4 | 1 | 0 | 0 | 347.843 | none |
| pytoolz/toolz#635 | yes | 3 | 1 | 1 | 0 | 1 | 327.167 | none |
| mahmoud/boltons#450 | yes | 1 | 1 | 0 | 0 | 0 | 286.647 | none |
| mahmoud/boltons#406 | yes | 1 | 1 | 0 | 0 | 0 | 540.862 | none |
| mahmoud/boltons#403 | model failed | 0 | 0 | 1 | 0 | 0 | 1242.074 | llm_parse_failure |
| more-itertools/more-itertools#1342 | yes | 3 | 3 | 0 | 0 | 0 | 1801.991 | none |
| more-itertools/more-itertools#1311 | yes | 1 | 1 | 0 | 0 | 0 | 520.566 | none |
| more-itertools/more-itertools#1153 | yes | 2 | 1 | 1 | 0 | 0 | 426.061 | none |
| more-itertools/more-itertools#1082 | no | 1 | 0 | 0 | 0 | 1 | 883.784 | generated_tests_failed |

Evidence = at least one generated test failed on the PR's base commit and passed on its head commit.
The model sees the full PR diff, including any tests the PR author added.
