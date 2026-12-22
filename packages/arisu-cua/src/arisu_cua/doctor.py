"""Zero-API-key diagnostic CLI (`arisu-cua-doctor`) for Arisu Computer Use v2.4.

Inspects OS/DPI readiness, WDAC-safe Python, Chrome/Edge binary availability, UIA/Linux
backend, optional PySide6 HUD, policy.json validity, user-space MCP registrations, and
optional Arisu Lens network reachability without leaking secrets.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import shutil
import socket
import sys
from pathlib import Path
from typing import Any

from arisu_cua.browser.cdp_client import find_system_browser_exe
from arisu_cua.cli_init import detect_wdac_safe_python
from arisu_cua.config import get_config_path, load_user_config
from arisu_cua.display.monitors import enumerate_monitors, get_virtual_screen_rect
from arisu_cua.safety.policy import (
    get_effective_browser_url_denylist,
    get_effective_window_denylist,
    get_policy_path,
)


def _check_policy_file(policy_path: Path | None = None) -> dict[str, Any]:
    path = policy_path or get_policy_path()
    status = "ok"
    detail = "Using default universal privacy policy (no custom overrides)"
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                status = "fail"
                detail = f"Invalid policy.json root type at {path}"
            else:
                detail = f"Valid custom policy loaded from {path}"
        except Exception as exc:
            status = "fail"
            detail = f"Corrupt JSON in {path}: {exc}"
    return {
        "name": "policy_json",
        "status": status,
        "path": str(path),
        "window_denylist_rules": len(get_effective_window_denylist()),
        "browser_url_denylist_rules": len(get_effective_browser_url_denylist()),
        "detail": detail,
    }


def _check_mcp_registrations(home: Path) -> dict[str, Any]:
    agy_mcp = (
        home / ".gemini" / "config" / "plugins" / "arisu-computer-use" / "mcp_config.json"
    )
    candidates: dict[str, Path] = {
        "antigravity": agy_mcp,
        "claude": home / ".claude.json",
        "cursor": home / ".cursor" / "mcp.json",
        "opencode": home / ".config" / "opencode" / "mcp.json",
        "cmdc": home / ".commandcode" / "mcp.json",
    }
    registered: list[str] = []
    for name, path in candidates.items():
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            if isinstance(servers, dict) and "arisu-cua" in servers:
                registered.append(name)
        except Exception:
            continue
    return {
        "name": "mcp_registrations",
        "status": "ok" if registered else "warn",
        "registered_harnesses": registered,
        "detail": (
            f"Registered in: {', '.join(registered)}"
            if registered
            else "Not yet registered in any agent harness — run 'arisu-cua-init'"
        ),
    }


def run_doctor(
    *,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    policy_path: Path | None = None,
    check_network: bool = False,
) -> dict[str, Any]:
    """Run deterministic local diagnostics without API keys or destructive side effects."""
    home = home_dir or Path.home()
    checks: list[dict[str, Any]] = []

    # 1. OS & WDAC-safe Python
    py_exe, py_env = detect_wdac_safe_python()
    checks.append(
        {
            "name": "os_python",
            "status": "ok",
            "platform": sys.platform,
            "os_release": platform.platform(),
            "python_version": platform.python_version(),
            "wdac_safe_python": py_exe,
            "has_pythonpath_shim": "PYTHONPATH" in py_env,
        }
    )

    # 2. Display / Monitors
    try:
        monitors = enumerate_monitors()
        vrect = get_virtual_screen_rect()
        checks.append(
            {
                "name": "monitors_dpi",
                "status": "ok" if monitors else "warn",
                "monitor_count": len(monitors),
                "virtual_rect": [vrect.left, vrect.top, vrect.width, vrect.height],
            }
        )
    except Exception as exc:
        checks.append(
            {
                "name": "monitors_dpi",
                "status": "warn",
                "detail": f"Headless or display unavailable: {exc}",
            }
        )

    # 3. Chrome / Edge binary (CDP & Arisu Lens headless SPA fallback)
    browser_exe = find_system_browser_exe()
    checks.append(
        {
            "name": "browser_binary",
            "status": "ok" if browser_exe else "warn",
            "executable": str(browser_exe) if browser_exe else None,
            "detail": (
                "Ready for Chrome CDP & Arisu Lens headless SPA rendering"
                if browser_exe
                else "Chrome/Edge not found; static Arisu Lens HTTP works, CDP/SPA unavailable"
            ),
        }
    )

    # 4. OS automation backend
    if sys.platform == "win32":
        has_uia = importlib.util.find_spec("uiautomation") is not None
        checks.append(
            {
                "name": "automation_backend",
                "status": "ok" if has_uia else "fail",
                "backend": "win32+uia",
                "uia_installed": has_uia,
            }
        )
    else:
        has_xdotool = shutil.which("xdotool") is not None
        checks.append(
            {
                "name": "automation_backend",
                "status": "ok" if has_xdotool else "warn",
                "backend": "linux-x11",
                "xdotool_installed": has_xdotool,
            }
        )

    # 5. Optional PySide6 2D HUD
    has_hud = importlib.util.find_spec("PySide6") is not None
    checks.append(
        {
            "name": "hud_optional",
            "status": "ok",
            "pyside6_installed": has_hud,
            "detail": (
                "PySide6 available (optional 2D Pet HUD ready)"
                if has_hud
                else "Headless core mode (default, ~15 MB; install extra [hud] if desired)"
            ),
        }
    )

    # 6. Policy.json validation
    checks.append(_check_policy_file(policy_path))

    # 7. User config (redacting secrets) + MCP harness registrations
    cfg_target = config_path or (
        home / ".config" / "arisu-computer-use" / "config.json"
        if home_dir is not None
        else get_config_path()
    )
    user_cfg = load_user_config(cfg_target)
    checks.append(
        {
            "name": "user_config",
            "status": "ok",
            "path": str(cfg_target),
            "exists": cfg_target.exists(),
            "setup_preferences": user_cfg.get("setup_preferences"),
            "firecrawl_api_key_configured": bool(
                str(user_cfg.get("firecrawl_api_key") or "").strip()
            ),
        }
    )
    checks.append(_check_mcp_registrations(home))

    # 8. Optional network probe for Arisu Lens
    if check_network:
        net_hosts: dict[str, bool] = {}
        for host in ("www.bing.com", "docs.python.org"):
            try:
                socket.gethostbyname(host)
                net_hosts[host] = True
            except Exception:
                net_hosts[host] = False
        checks.append(
            {
                "name": "lens_network",
                "status": "ok" if all(net_hosts.values()) else "warn",
                "hosts": net_hosts,
            }
        )

    failed = [c["name"] for c in checks if c.get("status") == "fail"]
    warnings = [c["name"] for c in checks if c.get("status") == "warn"]
    return {
        "ok": len(failed) == 0,
        "version": "2.4.0",
        "failed_checks": failed,
        "warning_checks": warnings,
        "checks": checks,
    }


def _format_human(report: dict[str, Any]) -> str:
    lines = [f"=== Arisu Computer Use Doctor v{report['version']} ==="]
    for chk in report["checks"]:
        badge = str(chk.get("status", "ok")).upper()
        detail = chk.get("detail") or chk.get("executable") or chk.get("backend") or ""
        lines.append(f"  [{badge:4}] {chk['name']:20} {detail}")
    summary = "ALL REQUIRED CHECKS PASSED" if report["ok"] else f"FAILED: {report['failed_checks']}"
    lines.append(f"Result: {summary}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arisu-cua-doctor",
        description="Zero-API-key local environment & MCP diagnostic tool for Arisu Computer Use",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument(
        "--check-network",
        action="store_true",
        help="Also test DNS reachability for Arisu Lens search/scrape hosts",
    )
    args = parser.parse_args(argv)
    report = run_doctor(check_network=args.check_network)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
