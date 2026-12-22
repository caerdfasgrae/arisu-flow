"""Tests for unified public uv-workspace exporter (`arisu-flow` + `arisu-cua`) & privacy gate."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_exporter():
    script_path = PROJECT_ROOT / "scripts" / "publish_public_workspace.py"
    if not script_path.exists():
        pytest.skip("publish_public_workspace.py is only present in the private monorepo")
    spec = importlib.util.spec_from_file_location("publish_public_workspace", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_unified_workspace_export_passes_privacy_gate(tmp_path: Path) -> None:
    pub = _load_exporter()
    exported = pub.export_unified_workspace(tmp_path)
    assert "pyproject.toml" in exported
    assert "packages/arisu-flow/pyproject.toml" in exported
    assert "packages/arisu-flow/examples/web_release_radar.flow.yaml" in exported
    assert (tmp_path / "packages" / "arisu-flow" / "pyproject.toml").read_text(
        encoding="utf-8"
    ).find("arisu-computer-use = { workspace = true }") != -1

    if pub.CUA_ROOT.exists():
        assert "packages/arisu-cua/pyproject.toml" in exported

    violations = pub.run_privacy_gate(tmp_path)
    assert violations == [], f"Privacy gate violations: {violations}"


def test_privacy_gate_catches_synthetic_leaks(tmp_path: Path) -> None:
    pub = _load_exporter()
    bad_file = tmp_path / "leak.py"
    synthetic_tok = "123456789" + ":" + "AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPPQQR"
    bad_file.write_text(f'TOKEN = "{synthetic_tok}"\n', encoding="utf-8")
    violations = pub.run_privacy_gate(tmp_path)
    assert len(violations) == 1
    assert violations[0]["rule"] == "telegram_bot_token"
