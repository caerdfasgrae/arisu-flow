"""Strict Pydantic v2 schema & static validation for `.flow.yaml` workflows."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

STEP_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
FLOW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
USES_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
STEP_REF_RE = re.compile(r"\bsteps\.([a-z][a-z0-9_]*)\b")
SECRET_REF_RE = re.compile(r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)\b")
ENV_REF_RE = re.compile(r"\benv\.([A-Za-z_][A-Za-z0-9_]*)\b")


def validate_cron_fields(expr: str) -> None:
    """Validate 5-field cron expression syntax (min hour dom month dow)."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Cron schedule must have exactly 5 fields, got {len(parts)}: {expr!r}")
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    for field_str, (lo, hi) in zip(parts, bounds, strict=True):
        for token in field_str.split(","):
            token = token.strip()
            if not token:
                raise ValueError(f"Empty token in cron field {field_str!r}")
            step_parts = token.split("/")
            if len(step_parts) > 2:
                raise ValueError(f"Invalid step syntax in cron field {token!r}")
            base = step_parts[0]
            if len(step_parts) == 2 and (
                not step_parts[1].isdigit() or int(step_parts[1]) <= 0
            ):
                raise ValueError(f"Invalid step value in cron field {token!r}")
            if base == "*":
                continue
            if "-" in base:
                rparts = base.split("-")
                if len(rparts) != 2 or not (rparts[0].isdigit() and rparts[1].isdigit()):
                    raise ValueError(f"Invalid range in cron field {token!r}")
                start, end = int(rparts[0]), int(rparts[1])
                if start < lo or end > hi or start > end:
                    raise ValueError(f"Range out of bounds ({lo}..{hi}) in cron field {token!r}")
            else:
                if not base.isdigit():
                    raise ValueError(f"Invalid integer in cron field {token!r}")
                val = int(base)
                if val < lo or val > hi:
                    raise ValueError(f"Value out of bounds ({lo}..{hi}) in cron field {token!r}")


class RetryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=1, ge=1, le=5)
    backoff_s: float = Field(default=1.5, ge=0.05, le=60.0)


class TriggerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["manual", "cron"] = "manual"
    schedule: str | None = None
    timezone: str = "Asia/Jakarta"

    @model_validator(mode="after")
    def _validate_cron(self) -> TriggerSpec:
        if self.type == "cron":
            if not self.schedule or not self.schedule.strip():
                raise ValueError("trigger.schedule is required when trigger.type == 'cron'")
            validate_cron_fields(self.schedule)
        return self


class StepSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    uses: str
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")
    when: str | None = None
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    timeout_s: float = Field(default=30.0, ge=0.5, le=300.0)
    on_error: Literal["fail", "continue"] = "fail"
    stop_if_unchanged: bool = False

    @model_validator(mode="after")
    def _validate_identifiers(self) -> StepSpec:
        if not STEP_ID_RE.match(self.id):
            raise ValueError(f"Invalid step id {self.id!r}: must match ^[a-z][a-z0-9_]*$")
        if not USES_RE.match(self.uses):
            raise ValueError(f"Invalid connector uses {self.uses!r}: expected 'namespace.action'")
        return self


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


class FlowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    description: str = ""
    trigger: TriggerSpec = Field(default_factory=TriggerSpec)
    vars: dict[str, Any] = Field(default_factory=dict)
    steps: list[StepSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_steps_graph(self) -> FlowSpec:
        if not FLOW_ID_RE.match(self.id):
            raise ValueError(f"Invalid flow id {self.id!r}: must match ^[a-z0-9][a-z0-9_-]*$")
        seen: set[str] = set()
        for step in self.steps:
            if step.id in seen:
                raise ValueError(f"Duplicate step id: {step.id!r}")
            texts = _iter_strings(step.with_)
            if step.when:
                texts.append(step.when)
            for text in texts:
                for ref in STEP_REF_RE.findall(text):
                    if ref not in seen:
                        raise ValueError(
                            f"Step {step.id!r} references unknown or future step {ref!r}"
                        )
            seen.add(step.id)
        return self


def extract_referenced_secrets(flow: FlowSpec) -> set[str]:
    """Return all secret names referenced via `secrets.<NAME>` across a flow."""
    names: set[str] = set()
    for text in _iter_strings(flow.vars):
        names.update(SECRET_REF_RE.findall(text))
    for step in flow.steps:
        for text in _iter_strings(step.with_):
            names.update(SECRET_REF_RE.findall(text))
        if step.when:
            names.update(SECRET_REF_RE.findall(step.when))
    return names


def extract_referenced_env(flow: FlowSpec) -> set[str]:
    """Return all env var names referenced via `env.<NAME>` across a flow."""
    names: set[str] = set()
    for text in _iter_strings(flow.vars):
        names.update(ENV_REF_RE.findall(text))
    for step in flow.steps:
        for text in _iter_strings(step.with_):
            names.update(ENV_REF_RE.findall(text))
        if step.when:
            names.update(ENV_REF_RE.findall(step.when))
    return names


def parse_flow_yaml(raw_yaml: str) -> FlowSpec:
    data = yaml.safe_load(raw_yaml)
    if not isinstance(data, dict):
        raise ValueError("Flow YAML root must be a mapping")
    return FlowSpec.model_validate(data)


def load_flow(path: Path | str) -> FlowSpec:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Flow file not found: {p}")
    return parse_flow_yaml(p.read_text(encoding="utf-8"))
