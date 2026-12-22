"""Tests for `.flow.yaml` Pydantic schema validation and zero-eval template/when engine."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from arisu_flow.schema import (
    extract_referenced_secrets,
    parse_flow_yaml,
    validate_cron_fields,
)
from arisu_flow.template import TemplateError, evaluate_when, render_value


def test_parse_valid_flow_and_secret_extraction() -> None:
    raw = """
id: demo-flow
name: Demo Flow
trigger:
  type: cron
  schedule: "*/15 8-18 * * 1-5"
  timezone: Asia/Jakarta
vars:
  greeting: "Halo"
steps:
  - id: fetch
    uses: http.request
    with:
      url: "https://example.com"
  - id: send
    uses: notify.telegram
    when: "steps.fetch.output.status_code == 200"
    with:
      bot_token: "{{ secrets.TELEGRAM_BOT_TOKEN }}"
      text: "{{ vars.greeting }}: {{ steps.fetch.output.text | truncate(20) }}"
"""
    flow = parse_flow_yaml(raw)
    assert flow.id == "demo-flow"
    assert len(flow.steps) == 2
    assert extract_referenced_secrets(flow) == {"TELEGRAM_BOT_TOKEN"}


def test_schema_rejects_duplicate_step_ids_and_forward_refs() -> None:
    dup_yaml = """
id: dup-test
name: Dup
steps:
  - id: step_a
    uses: state.get
    with: { key: "k" }
  - id: step_a
    uses: state.get
    with: { key: "k2" }
"""
    with pytest.raises(ValidationError, match="Duplicate step id"):
        parse_flow_yaml(dup_yaml)

    forward_yaml = """
id: fwd-test
name: Fwd
steps:
  - id: first
    uses: notify.telegram
    with:
      text: "{{ steps.second.output.val }}"
  - id: second
    uses: state.get
    with: { key: "k" }
"""
    with pytest.raises(ValidationError, match="unknown or future step"):
        parse_flow_yaml(forward_yaml)


def test_cron_field_validation() -> None:
    validate_cron_fields("0 8 * * *")
    validate_cron_fields("*/30 7-22 * * 1-5")
    with pytest.raises(ValueError):
        validate_cron_fields("0 8 * *")
    with pytest.raises(ValueError):
        validate_cron_fields("65 8 * * *")


def test_template_interpolation_preserves_types_and_filters() -> None:
    ctx = {
        "vars": {"title": "Arisu Flow"},
        "steps": {
            "scrape": {
                "output": {
                    "outline": ["Intro", "Install", "Usage"],
                    "markdown": "Hello world from Arisu Flow v0.1",
                }
            }
        },
        "env": {},
        "secrets": {},
        "run": {"id": "abc123"},
    }
    # Pure single expression preserves native list type
    outline = render_value("{{ steps.scrape.output.outline }}", ctx)
    assert outline == ["Intro", "Install", "Usage"]

    # Pipes and embedded strings
    joined = render_value("Items: {{ steps.scrape.output.outline | join(', ') | upper }}", ctx)
    assert joined == "Items: INTRO, INSTALL, USAGE"

    fallback = render_value("{{ steps.scrape.output.missing | default('N/A') }}", ctx)
    assert fallback == "N/A"

    trunc = render_value("{{ steps.scrape.output.markdown | truncate(12) }}", ctx)
    assert trunc.endswith("…") and len(trunc) <= 12


def test_template_blocks_code_injection_and_dunder_traversal() -> None:
    ctx = {"vars": {"a": 1}, "steps": {}, "env": {}, "secrets": {}, "run": {}}
    with pytest.raises(TemplateError):
        render_value("{{ __import__('os').system('echo hacked') }}", ctx)
    with pytest.raises(TemplateError):
        render_value("{{ vars.__class__.__mro__ }}", ctx)
    with pytest.raises(TemplateError):
        render_value("{{ globals.secret }}", ctx)


def test_when_evaluator_comparisons_and_boolean_logic() -> None:
    ctx = {
        "vars": {"env": "prod"},
        "steps": {"check": {"output": {"changed": True, "count": 3, "tags": ["release", "v1"]}}},
        "env": {},
        "secrets": {},
        "run": {},
    }
    assert evaluate_when(
        "steps.check.output.changed == true and steps.check.output.count >= 2", ctx
    )
    assert evaluate_when("'release' in steps.check.output.tags", ctx) is True
    assert evaluate_when("not (steps.check.output.count == 0)", ctx) is True
    assert evaluate_when("vars.env == 'staging'", ctx) is False
    with pytest.raises(TemplateError):
        evaluate_when("__import__('os')", ctx)
