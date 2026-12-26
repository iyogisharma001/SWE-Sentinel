from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Finding(BaseModel):
    severity: Literal["critical", "high", "medium", "low", "info"] = "info"
    title: str
    detail: str
    file: str | None = None
    line: int | None = None
    # Code quoted from the new revision that shows the problem; findings without it are dropped.
    evidence: str = ""
    source: Literal["model", "heuristic"] = "model"


class GeneratedTest(BaseModel):
    path: str
    rationale: str
    imports: list[str] = Field(default_factory=list)
    test_code: str = ""
    harness_fixes_applied: list[str] = Field(default_factory=list)
    # "fallback" marks Sentinel's own import smoke test, used when the model returned no usable tests.
    origin: Literal["model", "fallback"] = "model"

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_content(cls, value):
        if isinstance(value, dict) and "content" in value and "test_code" not in value:
            value = {**value, "test_code": value["content"]}
            value.pop("content", None)
        return value

    @property
    def content(self) -> str:
        return "\n".join([*self.imports, self.test_code]).strip() + "\n"


class TestEvidence(BaseModel):
    test_index: int
    path: str
    rationale: str
    base_exit_code: int | None = None
    head_exit_code: int | None = None
    classification: Literal["REGRESSION", "CONTROL", "BAD_TEST_ERROR", "BAD_ASSERTION", "UNVERIFIED"] = "UNVERIFIED"
    harness_fixes_applied: list[str] = Field(default_factory=list)
    test_repair_attempts: int = 0
    detail: str = ""


class CandidatePatch(BaseModel):
    path: str
    diff: str
    rationale: str


class CorrectedTest(BaseModel):
    imports: list[str] = Field(default_factory=list)
    test_code: str


class AgentArtifacts(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    tests: list[GeneratedTest] = Field(default_factory=list)
    patch: CandidatePatch | None = None


class AnalysisResult(BaseModel):
    status: Literal["passed", "failed", "needs_review", "error"]
    repository: str
    pull_number: int
    summary: str
    findings: list[Finding] = Field(default_factory=list)
    tests: list[GeneratedTest] = Field(default_factory=list)
    patch: CandidatePatch | None = None
    attempts: int = 0
    test_output: str = ""
    check_run_id: int | None = None
    failure_category: str = "none"
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float | None = None
    duration_seconds: float = 0.0
    sandbox_image: str = ""
    base_test_exit_code: int | None = None
    test_delta_detected: bool | None = None
    existing_suite_exit_code: int | None = None
    existing_suite_output: str = ""
    test_evidence: list[TestEvidence] = Field(default_factory=list)
    regression_count: int = 0
    control_count: int = 0
    bad_test_count: int = 0
    bad_test_error_count: int = 0
    bad_assertion_count: int = 0
