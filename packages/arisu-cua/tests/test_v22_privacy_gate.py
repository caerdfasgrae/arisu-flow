"""Deterministic privacy gate tests for the public deliverable export."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_publish_module():
    script_path = PROJECT_ROOT / "scripts" / "publish_public_repo.py"
    if not script_path.exists():
        pytest.skip("publish_public_repo.py is only present in the private monorepo")
    spec = importlib.util.spec_from_file_location("publish_public_repo", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_public_deliverable_passes_deterministic_privacy_gate() -> None:
    pub = _load_publish_module()
    res = pub.run_publish(source_root=PROJECT_ROOT, push=False)
    assert res["ok"] is True, f"Privacy gate failed: {res}"
    assert res["mode"] == "dry_run"
    assert res["violations"] == []
    assert res["exported_count"] >= 30


def test_privacy_gate_catches_synthetic_leaks(tmp_path: Path) -> None:
    pub = _load_publish_module()
    bad_file = tmp_path / "leak.py"
    synthetic_user = "SMI" + "-CPU999"
    bad_file.write_text(f'PATH = "C:/Users/{synthetic_user}/secret"\n', encoding="utf-8")
    violations = pub.run_privacy_gate(tmp_path)
    assert len(violations) == 1
    assert violations[0]["rule"] == "local_workstation_user"
