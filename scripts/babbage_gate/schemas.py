from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum
from typing import Any


class State(StrEnum):
    PENDING = "PENDING"
    DISPATCHED = "DISPATCHED"
    IMPLEMENTED = "IMPLEMENTED"
    VERIFYING = "VERIFYING"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    COMPLETED = "COMPLETED"
    MERGED = "MERGED"
    ABORTED = "ABORTED"


ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "PENDING": {"DISPATCHED", "ABORTED"},
    "DISPATCHED": {"COMPLETED", "IMPLEMENTED", "AWAITING_HUMAN", "ABORTED"},
    "IMPLEMENTED": {"VERIFYING", "ABORTED"},
    "VERIFYING": {"DISPATCHED", "AWAITING_HUMAN", "ABORTED"},
    "AWAITING_HUMAN": {"MERGED", "ABORTED"},
    "MERGED": set(),
    "COMPLETED": set(),
    "ABORTED": set(),
}

TASK_KINDS = frozenset({"CODE", "EXPLORE", "SWEEPER", "RUNNER"})
DELIVERY_MODES = frozenset({"local", "pr"})
REVIEW_MODES = frozenset({"auto", "single", "dual", "lite"})

TASK_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,40}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
TRACK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")


class InvalidStateTransitionError(ValueError):
    pass


def get_model_family(model_id: str, overrides: dict[str, str] | None = None) -> str:
    raw = model_id.strip()
    model = raw.lower()
    if overrides:
        for key, family in overrides.items():
            if key.strip().lower() == model and family.strip():
                return family.strip().lower()
    for prefixes, family in (
        (("claude", "opus", "sonnet", "haiku"), "anthropic"),
        (("gpt-", "o1", "o3", "o4", "codex"), "openai"),
        (("gemini",), "google"),
        (("deepseek",), "deepseek"),
        (("qwen",), "alibaba"),
        (("mock-a",), "mock_a"),
        (("mock-b",), "mock_b"),
        (("mock-c",), "mock_c"),
    ):
        if model.startswith(prefixes):
            return family
    raise ValueError(f"Unknown model family: {model_id}")


def _require_mapping(data: Any, name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"{name} must be a JSON object")
    return data


def _require_str(data: dict[str, Any], key: str, *, non_empty: bool = False, default: str | None = None) -> str:
    if key not in data:
        if default is not None:
            return default
        raise ValueError(f"Missing required field: {key}")
    val = data[key]
    if not isinstance(val, str):
        raise ValueError(f"Field {key} must be a string")
    if non_empty and not val:
        raise ValueError(f"Field {key} must not be empty")
    return val


def _optional_str(data: dict[str, Any], key: str) -> str | None:
    if key not in data or data[key] is None:
        return None
    val = data[key]
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Field {key} must be a non-empty string or null")
    return val


def _require_str_list(data: dict[str, Any], key: str, *, min_length: int = 0, default: list[str] | None = None) -> list[str]:
    if key not in data:
        if default is not None:
            val = list(default)
        else:
            raise ValueError(f"Missing required field: {key}")
    else:
        raw = data[key]
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ValueError(f"Field {key} must be a list of strings")
        val = list(raw)
    if len(val) < min_length:
        raise ValueError(f"Field {key} must contain at least {min_length} item(s)")
    return val


def _require_int(data: dict[str, Any], key: str, *, default: int, ge: int, le: int) -> int:
    if key not in data:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"Field {key} must be an integer")
    if val < ge or val > le:
        raise ValueError(f"Field {key} must be between {ge} and {le}")
    return val


def _require_bool(data: dict[str, Any], key: str, *, default: bool) -> bool:
    if key not in data:
        return default
    val = data[key]
    if not isinstance(val, bool):
        raise ValueError(f"Field {key} must be a boolean")
    return val


@dataclass
class TicketSpec:
    task_id: str
    title: str
    description: str
    worker_model: str = ""
    verifier_model: str = ""
    verifier_models: list[str] = field(default_factory=list)
    allowed_paths: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    test_commands: list[str] = field(default_factory=list)
    max_retries: int = 2
    task_kind: str = "CODE"
    track: str = "backend"
    delivery_mode: str = "local"
    review_mode: str = "auto"
    blocked_by: list[str] = field(default_factory=list)
    batch_id: str | None = None
    issue_ref: str | None = None
    visual_evidence: bool = False
    pr_budget_check: bool = False
    outbound_check: bool = False

    def __post_init__(self) -> None:
        if not TASK_ID_RE.fullmatch(self.task_id):
            raise ValueError(f"Invalid task_id: {self.task_id!r}")
        if not self.title:
            raise ValueError("Field title must not be empty")
        if not self.description:
            raise ValueError("Field description must not be empty")
        if self.task_kind not in TASK_KINDS:
            raise ValueError(f"Invalid task_kind: {self.task_kind!r}")
        if not TRACK_RE.fullmatch(self.track):
            raise ValueError(f"Invalid track: {self.track!r}")
        if self.delivery_mode not in DELIVERY_MODES:
            raise ValueError(f"Invalid delivery_mode: {self.delivery_mode!r}")
        if self.review_mode not in REVIEW_MODES:
            raise ValueError(f"Invalid review_mode: {self.review_mode!r}")
        if self.review_mode == "lite":
            if self.task_kind != "CODE" or self.delivery_mode != "local" or self.effective_verifiers():
                raise ValueError("Lite requires local CODE delivery without verifier models")
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or not (0 <= self.max_retries <= 5):
            raise ValueError("Field max_retries must be an integer between 0 and 5")
        if self.task_kind in {"CODE", "SWEEPER"} and len(self.allowed_paths) < 1:
            raise ValueError("Field allowed_paths must contain at least 1 item(s)")
        for dep in self.blocked_by:
            if not TASK_ID_RE.fullmatch(dep):
                raise ValueError(f"Invalid blocked_by task_id: {dep!r}")
            if dep == self.task_id:
                raise ValueError(f"Task cannot depend on itself: {self.task_id}")
        if self.batch_id is not None and not TASK_ID_RE.fullmatch(self.batch_id):
            raise ValueError(f"Invalid batch_id: {self.batch_id!r}")
        if not self.verifier_models and self.verifier_model:
            self.verifier_models = [self.verifier_model]
        elif self.verifier_models and not self.verifier_model:
            self.verifier_model = self.verifier_models[0]
        if self.track.lower() == "visual":
            self.visual_evidence = True
        if self.delivery_mode == "pr":
            self.pr_budget_check = True
            self.outbound_check = True

    def effective_review_mode(self) -> str:
        if self.task_kind in {"EXPLORE", "RUNNER"}:
            return "single"
        if self.review_mode in {"single", "dual", "lite"}:
            return self.review_mode
        return "dual" if len(self.verifier_models) >= 2 else "single"

    def effective_verifiers(self) -> list[str]:
        if self.verifier_models:
            return list(self.verifier_models)
        return [self.verifier_model] if self.verifier_model else []

    @classmethod
    def model_validate(cls, data: Any, *, reject_unknown: bool = False) -> "TicketSpec":
        obj = _require_mapping(data, "TicketSpec")
        if reject_unknown:
            unknown = sorted(obj.keys() - {item.name for item in fields(cls)})
            if unknown:
                names = ", ".join(unknown)
                msg = f"Unknown TicketSpec field(s): {names}."
                if any(
                    name.lower() in {"depends_on", "depend_on", "dependencies", "dependency", "deps", "requires"}
                    or name.lower().startswith("blocked_by")
                    for name in unknown
                ):
                    msg += " Use blocked_by for task dependencies."
                raise ValueError(msg)
        task_kind = _require_str(obj, "task_kind", default="CODE").upper()
        return cls(
            task_id=_require_str(obj, "task_id", non_empty=True),
            title=_require_str(obj, "title", non_empty=True),
            description=_require_str(obj, "description", non_empty=True),
            worker_model=_require_str(obj, "worker_model", default=""),
            verifier_model=_require_str(obj, "verifier_model", default=""),
            verifier_models=_require_str_list(obj, "verifier_models", default=[]),
            allowed_paths=_require_str_list(obj, "allowed_paths", min_length=1 if task_kind in {"CODE", "SWEEPER"} else 0, default=[]),
            exclusions=_require_str_list(obj, "exclusions", default=[]),
            test_commands=_require_str_list(obj, "test_commands", default=[]),
            max_retries=_require_int(obj, "max_retries", default=2, ge=0, le=5),
            task_kind=task_kind,
            track=_require_str(obj, "track", default="backend"),
            delivery_mode=_require_str(obj, "delivery_mode", default="local").lower(),
            review_mode=_require_str(obj, "review_mode", default="auto").lower(),
            blocked_by=_require_str_list(obj, "blocked_by", default=[]),
            batch_id=_optional_str(obj, "batch_id"),
            issue_ref=_optional_str(obj, "issue_ref"),
            visual_evidence=_require_bool(obj, "visual_evidence", default=False),
            pr_budget_check=_require_bool(obj, "pr_budget_check", default=False),
            outbound_check=_require_bool(obj, "outbound_check", default=False),
        )

    @classmethod
    def model_validate_json(cls, raw: str | bytes) -> "TicketSpec":
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return cls.model_validate(json.loads(text))

    def model_dump(self) -> dict[str, Any]:
        return asdict(self)

    def model_dump_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False)


@dataclass
class WorkerOutput:
    schema_version: str
    task_id: str
    head_sha: str
    summary: str
    changed_files: list[str]
    known_risks: list[str] = field(default_factory=list)
    before_screenshot: str | None = None
    after_screenshot: str | None = None

    def __post_init__(self) -> None:
        if self.schema_version != "1.0":
            raise ValueError("WorkerOutput.schema_version must be '1.0'")
        if not self.task_id:
            raise ValueError("WorkerOutput.task_id must not be empty")
        if not SHA_RE.fullmatch(self.head_sha):
            raise ValueError(f"Invalid WorkerOutput.head_sha: {self.head_sha!r}")
        if not self.summary:
            raise ValueError("WorkerOutput.summary must not be empty")

    @classmethod
    def model_validate(cls, data: Any) -> "WorkerOutput":
        obj = _require_mapping(data, "WorkerOutput")
        return cls(
            schema_version=_require_str(obj, "schema_version", non_empty=True),
            task_id=_require_str(obj, "task_id", non_empty=True),
            head_sha=_require_str(obj, "head_sha", non_empty=True),
            summary=_require_str(obj, "summary", non_empty=True),
            changed_files=_require_str_list(obj, "changed_files"),
            known_risks=_require_str_list(obj, "known_risks", default=[]),
            before_screenshot=_optional_str(obj, "before_screenshot"),
            after_screenshot=_optional_str(obj, "after_screenshot"),
        )

    def model_dump(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "title": "WorkerOutput",
            "type": "object",
            "required": ["schema_version", "task_id", "head_sha", "summary", "changed_files"],
            "properties": {
                "schema_version": {"const": "1.0", "type": "string"},
                "task_id": {"type": "string"},
                "head_sha": {"type": "string", "pattern": r"^[0-9a-fA-F]{7,40}$"},
                "summary": {"type": "string", "minLength": 1},
                "changed_files": {"type": "array", "items": {"type": "string"}},
                "known_risks": {"type": "array", "items": {"type": "string"}, "default": []},
                "before_screenshot": {"type": ["string", "null"], "default": None},
                "after_screenshot": {"type": ["string", "null"], "default": None},
            },
        }


@dataclass
class VerifierReport:
    schema_version: str
    task_id: str
    reviewed_sha: str
    decision: str
    summary: str
    issues: list[str] = field(default_factory=list)
    slot: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != "1.0":
            raise ValueError("VerifierReport.schema_version must be '1.0'")
        if not self.task_id:
            raise ValueError("VerifierReport.task_id must not be empty")
        if not SHA_RE.fullmatch(self.reviewed_sha):
            raise ValueError(f"Invalid VerifierReport.reviewed_sha: {self.reviewed_sha!r}")
        if self.decision not in {"APPROVE", "REJECT"}:
            raise ValueError("VerifierReport.decision must be 'APPROVE' or 'REJECT'")
        if not self.summary:
            raise ValueError("VerifierReport.summary must not be empty")
        if self.decision == "REJECT" and not self.issues:
            raise ValueError("A REJECT report must include at least one issue")
        if isinstance(self.slot, bool) or not isinstance(self.slot, int) or self.slot not in {1, 2}:
            raise ValueError("VerifierReport.slot must be 1 or 2")

    @classmethod
    def model_validate(cls, data: Any) -> "VerifierReport":
        obj = _require_mapping(data, "VerifierReport")
        return cls(
            schema_version=_require_str(obj, "schema_version", non_empty=True),
            task_id=_require_str(obj, "task_id", non_empty=True),
            reviewed_sha=_require_str(obj, "reviewed_sha", non_empty=True),
            decision=_require_str(obj, "decision", non_empty=True),
            summary=_require_str(obj, "summary", non_empty=True),
            issues=_require_str_list(obj, "issues", default=[]),
            slot=_require_int(obj, "slot", default=1, ge=1, le=2),
        )

    def model_dump(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "title": "VerifierReport",
            "type": "object",
            "required": ["schema_version", "task_id", "reviewed_sha", "decision", "summary"],
            "properties": {
                "schema_version": {"const": "1.0", "type": "string"},
                "task_id": {"type": "string"},
                "reviewed_sha": {"type": "string", "pattern": r"^[0-9a-fA-F]{7,40}$"},
                "decision": {"enum": ["APPROVE", "REJECT"], "type": "string"},
                "summary": {"type": "string", "minLength": 1},
                "issues": {"type": "array", "items": {"type": "string"}, "default": []},
                "slot": {"type": "integer", "enum": [1, 2], "default": 1},
            },
        }
