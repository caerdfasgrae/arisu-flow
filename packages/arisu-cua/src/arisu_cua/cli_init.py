"""Universal Multi-Agent MCP Installer & Interactive Setup Wizard (`arisu-cua-init`).

Generates WDAC-safe MCP configuration, adaptive Antigravity SKILL.md, and
universal agent guide for Antigravity, Claude Code, Cursor, CommandCode (cmdc),
OpenCode, or raw JSON output.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from arisu_cua.config import get_config_path, load_user_config, save_user_config
from arisu_cua.skill_renderer import (
    EnvironmentMode,
    FirecrawlMode,
    ModelPolicy,
    SetupPreferences,
    render_antigravity_skill,
    render_universal_agent_guide,
)

AgentTarget = Literal["antigravity", "claude", "cursor", "opencode", "cmdc", "print"]


def detect_environment(
    home_dir: Path | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Auto-detect OS, PySide6 HUD availability, and Firecrawl setup."""
    home = home_dir or Path.home()
    is_windows = sys.platform == "win32"
    hud_available = importlib.util.find_spec("PySide6") is not None
    firecrawl_plugin_dir = home / ".gemini" / "config" / "plugins" / "firecrawl"
    firecrawl_mcp_detected = firecrawl_plugin_dir.exists()

    existing_cfg = load_user_config(config_path)
    has_firecrawl_key = bool(
        (os.environ.get("FIRECRAWL_API_KEY") or "").strip()
        or str(existing_cfg.get("firecrawl_api_key") or "").strip()
    )

    # Default to headless for fastest startup & zero HUD overhead (2D HUD remains opt-in)
    recommended_env: EnvironmentMode = "windows-headless" if is_windows else "linux-vps"
    # Default to Arisu Lens (100% local, 0 credits, zero API key)
    recommended_fc: FirecrawlMode = "lens"

    return {
        "platform": sys.platform,
        "is_windows": is_windows,
        "hud_available": hud_available,
        "firecrawl_mcp_detected": firecrawl_mcp_detected,
        "has_firecrawl_api_key": has_firecrawl_key,
        "recommended_environment_mode": recommended_env,
        "recommended_firecrawl_mode": recommended_fc,
    }


def detect_wdac_safe_python(project_root: Path | None = None) -> tuple[str, dict[str, str]]:
    """Resolve signed base python.exe + PYTHONPATH if running inside a .venv on Windows."""
    exe = Path(sys.executable).resolve()
    env: dict[str, str] = {}

    root = project_root or Path(__file__).resolve().parents[2]
    venv_dir = root / ".venv"
    pyvenv_cfg = venv_dir / "pyvenv.cfg"
    src_dir = root / "src"
    site_packages = venv_dir / "Lib" / "site-packages"

    if pyvenv_cfg.exists():
        text = pyvenv_cfg.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^\s*home\s*=\s*(.+)$", text, flags=re.MULTILINE)
        if m:
            base_py = Path(m.group(1).strip()) / "python.exe"
            if base_py.exists():
                exe = base_py
                py_entries = [
                    str(src_dir),
                    str(site_packages),
                    str(site_packages / "win32"),
                    str(site_packages / "win32" / "lib"),
                    str(site_packages / "Pythonwin"),
                    str(site_packages / "pywin32_system32"),
                ]
                env["PYTHONPATH"] = os.pathsep.join(py_entries)

    env["ARISU_BUILD_TS"] = str(int(time.time()))
    return str(exe), env


def build_mcp_server_entry(project_root: Path | None = None) -> dict[str, Any]:
    command, env = detect_wdac_safe_python(project_root)
    return {
        "command": command,
        "type": "stdio",
        "args": ["-m", "arisu_cua.server"],
        "env": env,
    }


def _merge_json_mcp_config(config_path: Path, server_entry: dict[str, Any]) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    servers = existing.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers
    servers["arisu-cua"] = server_entry
    return existing


def install_for_agent(
    agent: AgentTarget,
    *,
    project_root: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    preferences: SetupPreferences | None = None,
    firecrawl_api_key: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install or preview Arisu v2.3 MCP config, adaptive skill, and user preferences."""
    root = project_root or Path(__file__).resolve().parents[2]
    home = home_dir or Path.home()
    entry = build_mcp_server_entry(root)

    env_info = detect_environment(home_dir=home, config_path=config_path)
    prefs = preferences or SetupPreferences(
        agent=agent,
        environment_mode=env_info["recommended_environment_mode"],
        model_policy="flash",
        firecrawl_mode=env_info["recommended_firecrawl_mode"],
    )

    if agent == "print":
        return {
            "ok": True,
            "agent": "print",
            "dry_run": True,
            "preferences": prefs.to_config_dict(),
            "config": {"mcpServers": {"arisu-cua": entry}},
        }

    cfg_target = config_path or (
        home / ".config" / "arisu-computer-use" / "config.json"
        if home_dir is not None
        else get_config_path()
    )
    existing_user_cfg = load_user_config(cfg_target)
    updated_user_cfg = {
        **existing_user_cfg,
        "setup_preferences": prefs.to_config_dict(),
    }
    clean_fc_key = (firecrawl_api_key or "").strip()
    if clean_fc_key:
        updated_user_cfg["firecrawl_api_key"] = clean_fc_key

    if not dry_run:
        save_user_config(updated_user_cfg, cfg_target)

    if agent == "antigravity":
        target_dir = home / ".gemini" / "config" / "plugins" / "arisu-computer-use"
        mcp_path = target_dir / "mcp_config.json"
        skill_path = target_dir / "skills" / "arisu-computer-use" / "SKILL.md"
        plugin_src = root / "plugin"
        merged = _merge_json_mcp_config(mcp_path, entry)
        rendered_skill = render_antigravity_skill(prefs)
        if not dry_run:
            target_dir.mkdir(parents=True, exist_ok=True)
            if plugin_src.exists():
                for item in plugin_src.iterdir():
                    dst = target_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, dst)
            skill_path.parent.mkdir(parents=True, exist_ok=True)
            skill_path.write_text(rendered_skill, encoding="utf-8")
            mcp_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        return {
            "ok": True,
            "agent": agent,
            "dry_run": dry_run,
            "target_path": str(mcp_path),
            "skill_path": str(skill_path),
            "user_config_path": str(cfg_target),
            "firecrawl_key_configured": bool(
                clean_fc_key or updated_user_cfg.get("firecrawl_api_key")
            ),
            "preferences": prefs.to_config_dict(),
            "config": merged,
        }

    target_map: dict[str, Path] = {
        "claude": home / ".claude.json",
        "cursor": home / ".cursor" / "mcp.json",
        "opencode": home / ".config" / "opencode" / "mcp.json",
        "cmdc": home / ".commandcode" / "mcp.json",
    }
    mcp_path = target_map[agent]
    guide_path = cfg_target.parent / "AGENT_GUIDE.md"
    merged = _merge_json_mcp_config(mcp_path, entry)
    rendered_guide = render_universal_agent_guide(prefs)
    if not dry_run:
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        guide_path.parent.mkdir(parents=True, exist_ok=True)
        guide_path.write_text(rendered_guide, encoding="utf-8")
    return {
        "ok": True,
        "agent": agent,
        "dry_run": dry_run,
        "target_path": str(mcp_path),
        "guide_path": str(guide_path),
        "user_config_path": str(cfg_target),
        "firecrawl_key_configured": bool(
            clean_fc_key or updated_user_cfg.get("firecrawl_api_key")
        ),
        "preferences": prefs.to_config_dict(),
        "config": merged,
    }


def _prompt_choice(
    prompt_fn: Callable[[str], str],
    out_fn: Callable[[str], None],
    title: str,
    options: list[tuple[str, str]],
    default_idx: int = 0,
) -> str:
    out_fn(f"\n{title}")
    for i, (_val, label) in enumerate(options, start=1):
        marker = " (Recommended)" if (i - 1) == default_idx else ""
        out_fn(f"  [{i}] {label}{marker}")
    raw = prompt_fn(f"Select [1-{len(options)}] (Enter = {default_idx + 1}): ").strip()
    if not raw:
        return options[default_idx][0]
    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(options):
            return options[idx][0]
    for val, _label in options:
        if raw.lower() == val.lower():
            return val
    return options[default_idx][0]


def run_interactive_wizard(
    *,
    project_root: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    dry_run: bool = False,
    prompt_fn: Callable[[str], str] = input,
    out_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Interactive setup wizard tailored to user harness, environment, model, and Firecrawl."""
    env_info = detect_environment(home_dir=home_dir, config_path=config_path)

    out_fn("=== Arisu Computer Use v2.3 — Interactive Setup Wizard ===")
    out_fn(
        f"Detected: OS={env_info['platform']} | "
        f"PySide6 HUD={'yes' if env_info['hud_available'] else 'no'} | "
        f"Firecrawl MCP={'yes' if env_info['firecrawl_mcp_detected'] else 'no'}"
    )

    agent = _prompt_choice(
        prompt_fn,
        out_fn,
        "1) Target AI Agent Harness:",
        [
            ("antigravity", "Antigravity (MCP + Adaptive SKILL.md)"),
            ("claude", "Claude Code (~/.claude.json + Universal Guide)"),
            ("cursor", "Cursor (~/.cursor/mcp.json + Universal Guide)"),
            ("opencode", "OpenCode (~/.config/opencode/mcp.json + Universal Guide)"),
            ("cmdc", "CommandCode / cmdc (~/.commandcode/mcp.json + Universal Guide)"),
            ("print", "Print JSON only (no files written)"),
        ],
        default_idx=0,
    )

    env_options: list[tuple[str, str]] = [
        ("windows-headless", "Windows Headless (fast, lightweight, no 2D HUD)"),
        ("windows-hud", "Windows Desktop + Arisu 2D Pet HUD (optional visual overlay)"),
        ("linux-vps", "Linux VPS / Xvfb Headless"),
    ]
    rec_env = env_info["recommended_environment_mode"]
    env_default_idx = next(
        (i for i, (v, _) in enumerate(env_options) if v == rec_env),
        0,
    )
    environment_mode: EnvironmentMode = _prompt_choice(  # type: ignore[assignment]
        prompt_fn,
        out_fn,
        "2) Environment Mode:",
        env_options,
        default_idx=env_default_idx,
    )

    model_policy: ModelPolicy = "flash"
    custom_model: str | None = None
    if agent == "antigravity":
        model_policy = _prompt_choice(  # type: ignore[assignment]
            prompt_fn,
            out_fn,
            "3) Subagent Fast-Worker Model Policy (for routine browser/GUI flows):",
            [
                (
                    "flash",
                    "Generic 'flash' alias — auto-tracks newest fast-worker (e.g. Gemini Helium)",
                ),
                ("helium-medium", "Explicit pin: Gemini Helium (Medium)"),
                ("helium-low", "Explicit pin: Gemini Helium (Low)"),
                ("inherit", "Always inherit main conversation model"),
                ("custom", "Custom model name"),
            ],
            default_idx=0,
        )
        if model_policy == "custom":
            custom_model = prompt_fn(
                "   Enter custom model name (e.g. Gemini Helium (High)): "
            ).strip()
            if not custom_model:
                model_policy = "flash"
                custom_model = None

    fc_options: list[tuple[str, str]] = [
        ("lens", "Arisu Lens Local Engine — 0 credits, zero API key (HTTP->Markdown + CDP)"),
        ("both", "Arisu Lens (0 credits) + Firecrawl MCP/API opt-in escalation"),
        ("arisu-api", "Arisu Lens + Firecrawl REST API (uses Firecrawl credits when requested)"),
        ("off", "Chrome CDP / Built-in browser only (no scrape/search lane)"),
    ]
    fc_default_idx = 0
    firecrawl_mode: FirecrawlMode = _prompt_choice(  # type: ignore[assignment]
        prompt_fn,
        out_fn,
        "4) Web Read/Extract Fast-Lane (0-Credit Default):",
        fc_options,
        default_idx=fc_default_idx,
    )

    fc_api_key: str | None = None
    if firecrawl_mode in ("both", "arisu-api"):
        if env_info["has_firecrawl_api_key"]:
            out_fn("   [Info] Existing FIRECRAWL_API_KEY detected (press Enter to keep it).")
        raw_key = prompt_fn(
            "   Optional FIRECRAWL_API_KEY (saved ONLY in local user config, Enter to skip): "
        ).strip()
        if raw_key:
            fc_api_key = raw_key

    prefs = SetupPreferences(
        agent=agent,
        environment_mode=environment_mode,
        model_policy=model_policy,
        custom_model=custom_model,
        firecrawl_mode=firecrawl_mode,
    )

    out_fn("\n--- Setup Summary ---")
    out_fn(f"  Harness          : {prefs.agent}")
    out_fn(f"  Environment      : {prefs.environment_mode}")
    if agent == "antigravity":
        out_fn(f"  Fast-Worker Model: {prefs.resolved_fast_model()} (policy={prefs.model_policy})")
    out_fn(f"  Firecrawl Lane   : {prefs.firecrawl_mode}")
    if fc_api_key:
        out_fn("  Firecrawl API Key: [PROVIDED — stored locally in user-space config.json only]")

    confirm = prompt_fn("\nProceed with installation? [Y/n]: ").strip().lower()
    if confirm in ("n", "no"):
        out_fn("Setup cancelled by user. No files were modified.")
        return {"ok": False, "cancelled": True, "preferences": prefs.to_config_dict()}

    return install_for_agent(
        agent,  # type: ignore[arg-type]
        project_root=project_root,
        home_dir=home_dir,
        config_path=config_path,
        preferences=prefs,
        firecrawl_api_key=fc_api_key,
        dry_run=dry_run,
    )


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="arisu-cua-init",
        description=(
            "Universal MCP installer & interactive setup wizard for Arisu Computer Use v2.3"
        ),
    )
    parser.add_argument(
        "--agent",
        choices=["antigravity", "claude", "cursor", "opencode", "cmdc", "print"],
        default="antigravity",
        help="Target AI coding agent",
    )
    parser.add_argument(
        "--env-mode",
        choices=["auto", "windows-hud", "windows-headless", "linux-vps"],
        default="auto",
        help="Target environment mode",
    )
    parser.add_argument(
        "--model-policy",
        choices=["flash", "helium-medium", "helium-low", "inherit", "custom"],
        default="flash",
        help="Fast-worker subagent model policy for Antigravity SKILL.md",
    )
    parser.add_argument(
        "--custom-model",
        default=None,
        help="Custom model name when --model-policy=custom",
    )
    parser.add_argument(
        "--firecrawl-mode",
        choices=["auto", "lens", "mcp-plugin", "arisu-api", "both", "off"],
        default="auto",
        help="Web read/extract fast-lane mode (default: lens, 0 credits)",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Launch interactive setup wizard",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Force non-interactive mode even in a TTY with no flags",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview generated MCP config without writing files",
    )
    args = parser.parse_args(raw_argv)

    should_interact = bool(args.interactive) or (
        len(raw_argv) == 0 and not args.non_interactive and sys.stdin.isatty()
    )
    if should_interact:
        res = run_interactive_wizard(dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    env_info = detect_environment()
    eff_env: EnvironmentMode = (
        env_info["recommended_environment_mode"]
        if args.env_mode == "auto"
        else args.env_mode
    )
    eff_fc: FirecrawlMode = (
        env_info["recommended_firecrawl_mode"]
        if args.firecrawl_mode == "auto"
        else args.firecrawl_mode
    )
    prefs = SetupPreferences(
        agent=args.agent,
        environment_mode=eff_env,
        model_policy=args.model_policy,
        custom_model=args.custom_model,
        firecrawl_mode=eff_fc,
    )
    res = install_for_agent(args.agent, preferences=prefs, dry_run=args.dry_run)
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
