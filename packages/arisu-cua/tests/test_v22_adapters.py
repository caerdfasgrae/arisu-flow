"""Deterministic tests for Stage 2 App Adapters (Workspace, Browser Semantic, Office)."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

from arisu_cua.adapters import (
    AppAdapter,
    BrowserSemanticAdapter,
    OfficeAdapter,
    WorkspaceAdapter,
)
from arisu_cua.adapters import office_adapter as office_mod


def test_workspace_adapter_list_and_dry_run_batch_rename(tmp_path: Path) -> None:
    (tmp_path / "report_01.txt").write_text("a", encoding="utf-8")
    (tmp_path / "report_02.txt").write_text("b", encoding="utf-8")

    adapter = WorkspaceAdapter()
    assert isinstance(adapter, AppAdapter)
    assert adapter.supports("explorer") is True

    listed = adapter.execute("list_files", {"root_dir": str(tmp_path), "pattern": "*.txt"})
    assert listed["ok"] is True
    assert listed["count"] == 2

    preview = adapter.execute(
        "batch_rename",
        {"root_dir": str(tmp_path), "pattern": "*.txt", "find": "report_", "replace": "final_"},
    )
    assert preview["dry_run"] is True
    assert preview["planned_count"] == 2
    assert (tmp_path / "report_01.txt").exists()

    applied = adapter.batch_rename(
        str(tmp_path), pattern="*.txt", find="report_", replace="final_", dry_run=False
    )
    assert applied["planned_count"] == 2
    assert (tmp_path / "final_01.txt").exists()


def test_browser_semantic_adapter_extract_table_and_pdf(tmp_path: Path) -> None:
    fake_cdp = SimpleNamespace(
        eval_js=lambda _ws, _js, await_promise=False: {
            "found": True,
            "headers": ["Name", "Score"],
            "rows": [{"Name": "Arisu", "Score": "99"}],
            "row_count": 1,
        },
        _send_cdp=lambda _ws, _method, _params: {
            "data": base64.b64encode(b"%PDF-1.4\n%Arisu").decode("ascii")
        },
    )
    adapter = BrowserSemanticAdapter()
    assert isinstance(adapter, AppAdapter)

    tbl = adapter.extract_table("ws://fake", selector="#scores", cdp_client=fake_cdp)
    assert tbl["ok"] is True
    assert tbl["row_count"] == 1
    assert tbl["rows"][0]["Name"] == "Arisu"

    pdf_out = tmp_path / "page.pdf"
    pdf_res = adapter.print_to_pdf("ws://fake", str(pdf_out), cdp_client=fake_cdp)
    assert pdf_res["ok"] is True
    assert pdf_out.read_bytes().startswith(b"%PDF-1.4")


def test_office_adapter_csv_roundtrip_and_optional_xlsx_graceful_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    adapter = OfficeAdapter()
    assert isinstance(adapter, AppAdapter)

    csv_path = tmp_path / "metrics.csv"
    w = adapter.write_table(
        str(csv_path),
        [{"task": "bench", "ms": "120"}, {"task": "uia_diff", "ms": "0.16"}],
    )
    assert w["ok"] is True
    assert w["rows_written"] == 2

    r = adapter.read_table(str(csv_path))
    assert r["ok"] is True
    assert r["count"] == 2
    assert r["rows"][0]["task"] == "bench"

    monkeypatch.setattr(office_mod, "is_excel_extra_available", lambda: False)
    miss = adapter.write_table(str(tmp_path / "out.xlsx"), [{"a": 1}])
    assert miss["ok"] is False
    assert miss["code"] == "OPTIONAL_DEPENDENCY_MISSING"
