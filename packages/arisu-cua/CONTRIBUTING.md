# Contributing to Arisu Computer Use

Thank you for your interest in contributing to **Arisu Computer Use**!

## Development Setup

```powershell
git clone <repo-url>
cd arisu-computer-use
uv sync --extra hud
```

### Running Linter & Tests
```powershell
uv run ruff check src tests benchmarks
uv run pytest -q
```

*(On Windows PCs with Smart App Control / WDAC enabled, run using your signed base `python.exe -m pytest` with `PYTHONPATH` pointing to `src` and `.venv/Lib/site-packages`.)*

## Architecture Guidelines

1. **Zero Tool Bloat:** Keep the MCP surface strictly at `11` focused tools and maintain 100% parity between `plugin/skills/arisu-computer-use/SKILL.md` and live FastMCP `inputSchema` (verified automatically by `tests/test_s9_hardening.py`).
2. **Core vs Optional HUD:** Never import `PySide6` outside `src/arisu_cua/hud/{overlay,cursor_overlay,annotation_overlay}.py`. Headless installs (`pip install arisu-computer-use`) must run all 11 MCP tools cleanly.
3. **Privacy-First Defaults:** Never hardcode personal, employer, or regional bank names into default denylists. Use `%LOCALAPPDATA%/arisu-computer-use/policy.json` via `src/arisu_cua/safety/policy.py`.
4. **Adding a New OS Backend (macOS / Linux) or Native Sidecar:**
   - Implement the `DisplayBackend`, `InputBackend`, and `AccessibilityBackend` protocols in `src/arisu_cua/backends/base.py`.
   - Follow `src/arisu_cua/backends/win32_backend.py` as the reference implementation.
5. **Empirical Verification:** Include unit tests for every new behavior and run `python benchmarks/run_benchmarks.py` for performance-sensitive changes.
