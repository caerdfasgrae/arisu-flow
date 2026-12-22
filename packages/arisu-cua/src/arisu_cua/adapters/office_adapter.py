"""Deterministic Office Adapter (CSV native + optional [office] openpyxl/python-docx)."""

from __future__ import annotations

import csv
import importlib.util
from pathlib import Path
from typing import Any

from arisu_cua.safety.guardrails import check_window_denylist


def is_excel_extra_available() -> bool:
    return importlib.util.find_spec("openpyxl") is not None


def is_docx_extra_available() -> bool:
    return importlib.util.find_spec("docx") is not None


class OfficeAdapter:
    """Sub-second spreadsheet & document I/O without mouse clicks (optional [office] extra)."""

    name = "office"

    def supports(self, target: str) -> bool:
        return target.strip().lower() in ("office", "excel", "xlsx", "csv", "word", "docx")

    def read_table(
        self, file_path: str, *, sheet: str | None = None, limit: int = 200
    ) -> dict[str, Any]:
        path = Path(file_path).expanduser().resolve()
        check_window_denylist(str(path))
        if not path.exists():
            raise FileNotFoundError(f"OFFICE_FILE_NOT_FOUND: {path}")

        ext = path.suffix.lower()
        if ext == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                rows = [dict(r) for _, r in zip(range(max(int(limit), 1)), reader, strict=False)]
                headers = list(reader.fieldnames or [])
            return {
                "ok": True,
                "format": "csv",
                "headers": headers,
                "rows": rows,
                "count": len(rows),
            }

        if ext == ".xlsx":
            if not is_excel_extra_available():
                return {
                    "ok": False,
                    "code": "OPTIONAL_DEPENDENCY_MISSING",
                    "error": "Install optional extra: pip install arisu-computer-use[office]",
                }
            import openpyxl

            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.active
                raw_rows = list(ws.iter_rows(values_only=True))
                if not raw_rows:
                    return {"ok": True, "format": "xlsx", "headers": [], "rows": [], "count": 0}
                headers = [str(c or f"col_{i + 1}") for i, c in enumerate(raw_rows[0])]
                rows = [
                    {headers[i]: (row[i] if i < len(row) else None) for i in range(len(headers))}
                    for row in raw_rows[1 : 1 + max(int(limit), 1)]
                ]
                return {
                    "ok": True,
                    "format": "xlsx",
                    "sheet": ws.title,
                    "headers": headers,
                    "rows": rows,
                    "count": len(rows),
                }
            finally:
                wb.close()

        raise ValueError(f"UNSUPPORTED_TABLE_FORMAT: '{ext}' (supported: .csv, .xlsx)")

    def write_table(
        self,
        file_path: str,
        rows: list[dict[str, Any]],
        *,
        headers: list[str] | None = None,
    ) -> dict[str, Any]:
        path = Path(file_path).expanduser().resolve()
        check_window_denylist(str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        cols = headers or (list(rows[0].keys()) if rows else [])
        ext = path.suffix.lower()

        if ext == ".csv":
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=cols)
                if cols:
                    writer.writeheader()
                for row in rows:
                    writer.writerow({k: row.get(k, "") for k in cols})
            return {"ok": True, "format": "csv", "path": str(path), "rows_written": len(rows)}

        if ext == ".xlsx":
            if not is_excel_extra_available():
                return {
                    "ok": False,
                    "code": "OPTIONAL_DEPENDENCY_MISSING",
                    "error": "Install optional extra: pip install arisu-computer-use[office]",
                }
            import openpyxl

            wb = openpyxl.Workbook()
            ws = wb.active
            if cols:
                ws.append(cols)
            for row in rows:
                ws.append([row.get(k, "") for k in cols])
            wb.save(path)
            return {"ok": True, "format": "xlsx", "path": str(path), "rows_written": len(rows)}

        raise ValueError(f"UNSUPPORTED_TABLE_FORMAT: '{ext}' (supported: .csv, .xlsx)")

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "read_table":
            return self.read_table(
                str(params["file_path"]),
                sheet=params.get("sheet"),
                limit=int(params.get("limit", 200)),
            )
        if act == "write_table":
            return self.write_table(
                str(params["file_path"]),
                list(params.get("rows", [])),
                headers=params.get("headers"),
            )
        raise ValueError(f"UNSUPPORTED_OFFICE_ACTION: '{action}'")
