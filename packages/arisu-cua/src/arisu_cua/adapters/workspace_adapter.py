"""Deterministic Workspace & File Batch Adapter (sandboxed, dry-run safe, zero GUI clicks)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from arisu_cua.safety.guardrails import check_window_denylist


class WorkspaceAdapter:
    """Safe, audited file listing, filtering, and batch renaming inside a root workspace."""

    name = "workspace"

    def supports(self, target: str) -> bool:
        return target.strip().lower() in ("workspace", "files", "explorer", "folder")

    def _safe_root(self, root_dir: str) -> Path:
        root = Path(root_dir).expanduser().resolve()
        check_window_denylist(str(root))
        if not root.exists() or not root.is_dir():
            raise FileNotFoundError(f"WORKSPACE_DIR_NOT_FOUND: {root}")
        return root

    def list_files(
        self,
        root_dir: str,
        *,
        pattern: str = "*",
        recursive: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        root = self._safe_root(root_dir)
        it = root.rglob(pattern) if recursive else root.glob(pattern)
        items: list[dict[str, Any]] = []
        for p in sorted(it):
            if len(items) >= max(int(limit), 1):
                break
            if p.is_file():
                stat = p.stat()
                items.append(
                    {
                        "name": p.name,
                        "rel_path": p.relative_to(root).as_posix(),
                        "size_bytes": int(stat.st_size),
                    }
                )
        return {"ok": True, "root": str(root), "count": len(items), "files": items}

    def batch_rename(
        self,
        root_dir: str,
        *,
        pattern: str = "*",
        find: str,
        replace: str,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Deterministic regex/substring batch rename within `root_dir` (dry_run=True default)."""
        if not find:
            raise ValueError("INVALID_RENAME: 'find' pattern must be non-empty")
        root = self._safe_root(root_dir)
        regex = re.compile(find)
        plan: list[dict[str, str]] = []
        for p in sorted(root.glob(pattern)):
            if not p.is_file():
                continue
            new_name = regex.sub(replace, p.name)
            if new_name == p.name or "/" in new_name or "\\" in new_name:
                continue
            dst = (root / new_name).resolve()
            if dst.parent != root:
                continue
            plan.append({"from": p.name, "to": new_name})
            if not dry_run and not dst.exists():
                p.rename(dst)
        return {
            "ok": True,
            "root": str(root),
            "dry_run": bool(dry_run),
            "planned_count": len(plan),
            "changes": plan,
        }

    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "list_files":
            return self.list_files(
                str(params["root_dir"]),
                pattern=str(params.get("pattern", "*")),
                recursive=bool(params.get("recursive", False)),
                limit=int(params.get("limit", 100)),
            )
        if act == "batch_rename":
            return self.batch_rename(
                str(params["root_dir"]),
                pattern=str(params.get("pattern", "*")),
                find=str(params.get("find", "")),
                replace=str(params.get("replace", "")),
                dry_run=bool(params.get("dry_run", True)),
            )
        raise ValueError(f"UNSUPPORTED_WORKSPACE_ACTION: '{action}'")
