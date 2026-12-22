"""Tests for Phase A: External policy.json loader & UIA diff token reduction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arisu_cua.perception.uia_diff import (
    clear_uia_diff_cache,
    compute_uia_diff,
    record_and_diff_uia,
)
from arisu_cua.safety.guardrails import check_browser_target_denylist, check_window_denylist
from arisu_cua.safety.killswitch import WindowBlockedByPolicyError
from arisu_cua.safety.policy import (
    UNIVERSAL_BROWSER_URL_DENYLIST,
    ensure_user_policy_file,
    get_effective_browser_url_denylist,
)


def test_universal_denylist_has_no_hardcoded_private_office_terms() -> None:
    # Ensure default denylist stays strictly universal (no regional/corporate specifics)
    assert len(UNIVERSAL_BROWSER_URL_DENYLIST) <= 12
    assert "1password" in UNIVERSAL_BROWSER_URL_DENYLIST
    assert ".env" in UNIVERSAL_BROWSER_URL_DENYLIST
    for sample_custom in ("acme-corp", "private-bank-demo", "internal-jira"):
        assert sample_custom not in UNIVERSAL_BROWSER_URL_DENYLIST


def test_external_policy_json_merges_custom_rules(tmp_path: Path, monkeypatch) -> None:
    policy_file = tmp_path / "policy.json"
    monkeypatch.setenv("ARISU_POLICY_PATH", str(policy_file))

    ensure_user_policy_file(
        extra_window_denylist=["internal-hr-portal"],
        extra_browser_url_denylist=["corp-backlog.example", "my-private-bank"],
        path=policy_file,
    )
    merged_urls = get_effective_browser_url_denylist(policy_file)
    assert "1password" in merged_urls
    assert "corp-backlog.example" in merged_urls
    assert "my-private-bank" in merged_urls

    with pytest.raises(WindowBlockedByPolicyError):
        check_browser_target_denylist(url="https://corp-backlog.example/issue/1")

    with pytest.raises(WindowBlockedByPolicyError):
        check_window_denylist("Internal-HR-Portal - Edge")


def test_uia_diff_achieves_high_token_savings_on_incremental_changes() -> None:
    clear_uia_diff_cache()
    base = [
        {
            "id": i,
            "name": f"Toolbar Button {i}",
            "type": "ButtonControl",
            "center_norm": [50 + i * 20, 100],
            "is_password": False,
        }
        for i in range(1, 26)
    ]

    first = record_and_diff_uia(1, base)
    assert first["is_diff"] is False
    assert first["fallback_reason"] == "NO_BASELINE"

    # Incremental update: only 1 button added, 25 unchanged
    updated = [
        *base,
        {
            "id": 26,
            "name": "Save Dialog OK",
            "type": "ButtonControl",
            "center_norm": [500, 500],
            "is_password": False,
        },
    ]
    second = record_and_diff_uia(1, updated)
    assert second["is_diff"] is True
    assert len(second["added"]) == 1
    assert second["unchanged_count"] == 25
    assert second["token_savings_est_pct"] >= 80.0

    # Full screen replacement (>70% changed) falls back to full elements
    completely_new = [
        {
            "id": i,
            "name": f"New Screen Item {i}",
            "type": "ListItemControl",
            "center_norm": [200, 100 + i * 30],
            "is_password": False,
        }
        for i in range(1, 15)
    ]
    third = compute_uia_diff(updated, completely_new)
    assert third["is_diff"] is False
    assert third["fallback_reason"] == "HIGH_CHANGE_RATIO"
    assert len(third["elements"]) == 14
    assert json.loads(json.dumps(third))["is_diff"] is False
