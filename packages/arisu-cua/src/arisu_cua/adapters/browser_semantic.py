"""Browser CDP Semantic Adapter: structured HTML table extraction & headless Print-to-PDF."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from arisu_cua.browser import get_cdp_client


class BrowserSemanticAdapter:
    """High-level deterministic web primitives built over Arisu's persistent CDP client."""

    name = "browser_semantic"

    def supports(self, target: str) -> bool:
        return target.strip().lower() in ("browser", "cdp", "chrome", "web")

    def extract_table(
        self,
        ws_url: str,
        *,
        selector: str = "table",
        max_rows: int = 200,
        cdp_client: Any = None,
    ) -> dict[str, Any]:
        """Extract an HTML table directly into structured JSON rows without mouse/vision loops."""
        cdp = cdp_client or get_cdp_client()
        sel_json = json.dumps(selector)
        js = f"""(() => {{
            const tbl = document.querySelector({sel_json});
            if (!tbl) return {{ found: false, headers: [], rows: [] }};
            const trs = Array.from(tbl.querySelectorAll('tr'));
            if (!trs.length) return {{ found: true, headers: [], rows: [] }};
            const firstCells = Array.from(trs[0].querySelectorAll('th,td'))
                .map(c => c.innerText.trim());
            const hasTh = trs[0].querySelectorAll('th').length > 0;
            const headers = hasTh ? firstCells : firstCells.map((_, i) => 'col_' + (i + 1));
            const startIdx = hasTh ? 1 : 0;
            const rows = [];
            for (let i = startIdx; i < trs.length && rows.length < {int(max_rows)}; i++) {{
                const cells = Array.from(trs[i].querySelectorAll('td,th'))
                    .map(c => c.innerText.trim());
                if (!cells.length) continue;
                const obj = {{}};
                headers.forEach((h, idx) => {{
                    obj[h || ('col_' + (idx + 1))] = cells[idx] ?? '';
                }});
                rows.push(obj);
            }}
            return {{ found: true, headers, rows, row_count: rows.length }};
        }})()"""
        data = cdp.eval_js(ws_url, js, await_promise=False)
        if not isinstance(data, dict):
            return {"ok": False, "found": False, "headers": [], "rows": []}
        return {"ok": bool(data.get("found")), **data}

    def print_to_pdf(
        self,
        ws_url: str,
        output_path: str,
        *,
        landscape: bool = False,
        print_background: bool = True,
        cdp_client: Any = None,
    ) -> dict[str, Any]:
        """Render the active CDP tab directly to a PDF file via Page.printToPDF."""
        cdp = cdp_client or get_cdp_client()
        res = cdp._send_cdp(
            ws_url,
            "Page.printToPDF",
            {
                "landscape": bool(landscape),
                "printBackground": bool(print_background),
            },
        )
        raw_b64 = str(res.get("data") or "")
        if not raw_b64:
            return {"ok": False, "code": "PDF_RENDER_EMPTY", "error": "CDP returned empty PDF"}
        out = Path(output_path).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        pdf_bytes = base64.b64decode(raw_b64)
        out.write_bytes(pdf_bytes)
        return {"ok": True, "path": str(out), "bytes": len(pdf_bytes)}

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "extract_table":
            return self.extract_table(
                str(params["ws_url"]),
                selector=str(params.get("selector", "table")),
                max_rows=int(params.get("max_rows", 200)),
            )
        if act == "print_to_pdf":
            return self.print_to_pdf(
                str(params["ws_url"]),
                str(params["output_path"]),
                landscape=bool(params.get("landscape", False)),
                print_background=bool(params.get("print_background", True)),
            )
        raise ValueError(f"UNSUPPORTED_BROWSER_SEMANTIC_ACTION: '{action}'")
