from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, model_validator


class State(StrEnum):
    PENDING = "PENDING"
    DISPATCHED = "DISPATCHED"
    IMPLEMENTED = "IMPLEMENTED"
    VERIFYING = "VERIFYING"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    MERGED = "MERGED"
    ABORTED = "ABORTED"


ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "PENDING": {"DISPATCHED", "ABORTED"},
    "DISPATCHED": {"IMPLEMENTED", "AWAITING_HUMAN", "ABORTED"},
    "IMPLEMENTED": {"VERIFYING", "ABORTED"},
    "VERIFYING": {"DISPATCHED", "AWAITING_HUMAN", "ABORTED"},
    "AWAITING_HUMAN": {"MERGED", "ABORTED"},
    "MERGED": set(),
    "ABORTED": set(),
}


class InvalidStateTransitionError(ValueError):
    pass


def get_model_family(model_id: str) -> str:
    model = model_id.strip().lower()
    for prefixes, family in (
        (("claude",), "anthropic"),
        (("gpt-", "o1", "o3", "o4", "codex"), "openai"),
        (("gemini",), "google"),
        (("deepseek",), "deepseek"),
        (("qwen",), "alibaba"),
        (("mock-a",), "mock_a"),
        (("mock-b",), "mock_b"),
    ):
        if model.startswith(prefixes):
            return family
    raise ValueError(f"Unknown model family: {model_id}")


NonEmpty = Annotated[str, Field(min_length=1)]
CommitSha = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{7,40}$")]


class TicketSpec(BaseModel):
    task_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{3,40}$")
    title: NonEmpty
    description: NonEmpty
    worker_model: str
    verifier_model: str
    allowed_paths: list[str] = Field(min_length=1)
    test_commands: list[str] = Field(default_factory=list)
    max_retries: int = Field(default=2, ge=0, le=5, strict=True)


class WorkerOutput(BaseModel):
    schema_version: Literal["1.0"]
    task_id: str
    head_sha: CommitSha
    summary: NonEmpty
    changed_files: list[str]
    known_risks: list[str] = Field(default_factory=list)


class VerifierReport(BaseModel):
    schema_version: Literal["1.0"]
    task_id: str
    reviewed_sha: CommitSha
    decision: Literal["APPROVE", "REJECT"]
    summary: NonEmpty
    issues: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_rejection_issues(self) -> Self:
        if self.decision == "REJECT" and not self.issues:
            raise ValueError("A REJECT report must include at least one issue")
        return self
