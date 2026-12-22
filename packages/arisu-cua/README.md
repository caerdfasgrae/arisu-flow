# Arisu Computer Use (`v2.4.0`)

**Open-Source, High-Speed, Local-First Computer Use MCP Server for Windows 10/11 & Linux VPS** — inspired by Skydive's low-latency architecture, built to run natively across **Antigravity**, **Claude Code**, **Cursor**, **CommandCode (`cmdc`)**, **OpenCode**, **9Router/Hermes**, or **100% locally without a giant cloud AI**.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

---

## Why Arisu Computer Use 2.1?

Cloud video-streaming computer-use agents are fast, but expensive in compute/quotas and often macOS-only. Arisu shifts perception, settle detection, reactive branching, and safety probing into a **lightweight local engine**:

* **Continuous Local Perception & Auto-ROI Delta (`verify_mode="delta"`):** Background grayscale ring-buffer (`stream_watcher.py`) detects when animations settle (`wait_pixel_settle`) and sends only the changed screen region (`diff_bbox`) when localized.
* **Text-First UIA Diffing (`verify_mode="uia_diff"`):** Sends only `added`/`removed`/`changed` accessibility elements instead of full trees — cutting text token overhead by up to **95%**.
* **Speed Tiers & Reactive Local Batches (`arisu_cu_batch_actions`):** Execute multi-step conditional flows (`wait_pixel_settle`, `wait_uia_disappear`, `if_uia_exists`, `assert_window`) locally in `speed="fast"` or `speed="natural"` without LLM round-trips between steps.
* **Native Chrome CDP Fast-Lane & Arisu Lens v3 (`arisu_cu_browser_action`):** Persistent WebSocket DOM automation (`15–45 ms/action`, `batch` up to 20 steps, console/network error capture) plus **Arisu Lens v3** — a 100% local, **0-credit, zero-API-key** programmer web/doc lens (GitHub auto-raw, Raw/JSON bypass, PDF via `[docs]`, language-aware code fences, GFM tables, heading `outline` + labeled `links`, silent `--headless=new` JS-SPA fallback, `action="map"` via `/llms.txt` & `/sitemap.xml`, 5-URL parallel batch scrape, YouTube InnerTube + chapters, ETag cache, Bing RSS / DuckDuckGo search) respecting `policy.json` denylists (optional Firecrawl API opt-in via `value="firecrawl"`).
* **Two-Stage Safety Stack & Physical Takeover:**
  * Stage 1 (`<5 ms`): Externalizable `policy.json` denylist, Windows UIPI integrity preflight, fail-closed password guard, SHA-256 single-use HUD approval tokens.
  * Stage 2: `TwoStageSafetyProbe` (fast-mode window drift & high-velocity sensitive target escalation + screen prompt-injection scanner).
  * Instant Physical Takeover: **Physical keyboard press** (`WH_KEYBOARD_LL`, `LLKHF_INJECTED == 0`) or **physical mouse move (`>25 px`)** immediately pauses automation and auto-releases held modifier keys (`Ctrl`/`Alt`/`Shift`/`Win`); **Double-tap `Esc`** or outer-corner failsafe hard-aborts immediately (`STOP <150 ms`).
* **Optional Core vs HUD Packaging:** Install `arisu-computer-use` headless (~15 MB, zero PySide6) or `arisu-computer-use[hud]` for the optional PySide6 2D Desktop Pet HUD & Dynamic Guidance Annotation Overlay.

---

## 60-Second Quickstart

### 1. Install
```powershell
# Lightweight headless MCP core (default, ~15 MB, Windows & Linux VPS)
uv sync

# Optional extras: 2D PySide6 HUD and/or Office (Excel/Word) adapters
uv sync --extra hud
uv sync --extra office
uv sync --extra all
```

### 2. Connect to Your AI Agent (1-Paste Agent Self-Setup or Interactive Wizard)

**Paste this into Antigravity, Claude Code, Cursor, OpenCode, or CommandCode (`cmdc`):**
```text
Read llms.txt in this repository, run `python -m arisu_cua.doctor --json`, and register Arisu Computer Use via `python -m arisu_cua.cli_init --agent <your-harness>` without modifying any existing MCP providers or environment variables.
```

Or run directly in your terminal:
```powershell
# Zero-API-key environment & MCP diagnostics
python -m arisu_cua.doctor --json

# Interactive Setup Wizard (auto-detects OS, PySide6 HUD, & Firecrawl plugin;
# defaults to Headless + generic 'flash' model + Arisu Lens 0-credit)
uv run arisu-cua-init

# Non-interactive 1-command presets (CI / scripts)
python -m arisu_cua.cli_init --agent antigravity --model-policy flash --firecrawl-mode lens
python -m arisu_cua.cli_init --agent claude
python -m arisu_cua.cli_init --agent cursor
python -m arisu_cua.cli_init --agent opencode
python -m arisu_cua.cli_init --agent cmdc

# Preview JSON without writing files
python -m arisu_cua.cli_init --agent print --dry-run
```

### 3. Run 100% Locally (Zero Giant AI or via 9Router / Ollama)
```powershell
# Zero-LLM deterministic fast mode (0 MB model, <10 us planning)
python -m arisu_cua.local_agent "buka notepad lalu ketik Halo dari Arisu 2.1!"

# Interactive silent office REPL
python -m arisu_cua.local_agent

# Via 9Router / Hermes local gateway (http://127.0.0.1:20128/v1)
python -m arisu_cua.local_agent --provider 9router --model auto "buka kalkulator lalu hitung 25*4"

# Via Ollama small local model (Text-First UIA, no giant vision model needed)
python -m arisu_cua.local_agent --provider ollama --model qwen2.5:1.5b "fokus ke explorer"
```

---

## Deterministic Benchmarks (`benchmarks/run_benchmarks.py`)

Measured locally on Windows 11 (`Python 3.11`, `16 GB RAM`, `GTX 1050 2 GB`):

| Benchmark | Baseline | Arisu 2.1 | Improvement |
|---|---:|---:|---:|
| Visual Verification Payload (`grid` vs `delta` ROI crop) | `3,140 B` | `502 B` | **-84.0% bytes** (`4.02 ms` diff) |
| UIA Verification Payload (`uia` 30 controls vs `uia_diff` +1) | `3,479 chars` | `151 chars` | **-95.7% chars** (`0.16 ms` diff) |
| Win32 Click Dispatch (`speed="natural"` vs `speed="fast"`) | `300.0 ms/click` | `6.0 ms/click` | **50.0× faster** |
| Zero-LLM Local Planner (`plan_deterministic`, 800 runs) | — | **`6.5 µs`** | **Zero GPU / Zero API** |
| Live E2E Desktop Flow (HUD + Notepad + 4-step batch + verify) | — | **`2.29–2.73 s`** | Full end-to-end |

Reproduce locally:
```powershell
python benchmarks/run_benchmarks.py
```

---

## Safety & Data Boundary

| Mode | Data Leaving Your Machine | Destination | Credits / Cost |
|---|---|---|---|
| `arisu-cua-doctor` (default) | **None** | Local machine only | `$0` |
| `local_agent` (Deterministic / Ollama) | **None** | `127.0.0.1` / local LAN | `$0` |
| **Arisu Lens v3** (`scrape` / `map` / `search` / batch `scrape`) | Direct HTTP GET to target URL / sitemap / Bing RSS | Target public site only (blocked if in `policy.json`) | `$0` (0 credits) |
| **Chrome CDP** (`arisu_cu_browser_action`) | Standard browser requests from isolated profile | Visited websites only | `$0` |
| **MCP Desktop Control** (`arisu-cua`) | UIA diff text / HUD-excluded ROI crops | Your chosen AI harness (Antigravity/Claude/Cursor/etc.) | Harness plan |
| **Firecrawl API** (explicit `value="firecrawl"` opt-in) | Target URL / query | `api.firecrawl.dev` (blocked if in `policy.json`) | Firecrawl credits |

---

## Custom Privacy Policy (`policy.json`)

Default denylists contain only universal privacy rules (`1password`, `bitwarden`, `keepass`, `.env`, `.ssh`, `payroll`, UAC). Add your own company or banking rules locally without modifying source code in `%LOCALAPPDATA%\arisu-computer-use\policy.json` (or set `ARISU_POLICY_PATH`):

```json
{
  "schema_version": 1,
  "extra_window_denylist": ["internal-hr-portal"],
  "extra_browser_url_denylist": ["corp-backlog.example", "my-bank.example"]
}
```

---

## Cross-Platform, Linux VPS & Optional Rust Accelerator

* **Platform Backends (`backends/`):** `Win32PlatformBackend` (Windows 10/11) and `LinuxPlatformBackend` (X11 / `Xvfb :99` + `xdotool` + Chromium Headless CDP). See [docs/VPS_LINUX_GUIDE.md](docs/VPS_LINUX_GUIDE.md) and [Dockerfile.vps](Dockerfile.vps) for 24/7 Linux VPS deployment.
* **Deterministic App Adapters (`adapters/`):** Zero-mouse fast paths for `WorkspaceAdapter` (sandboxed glob & dry-run batch rename), `BrowserSemanticAdapter` (HTML table → JSON & CDP Print-to-PDF), and `OfficeAdapter` (CSV native + optional `[office]` Excel/Word).
* **Optional Rust Native Sidecar (`crates/arisu-native/`):** PyO3/maturin hot-path scaffold built via GitHub Actions (`.github/workflows/build-native.yml`) with automatic Python fallback. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT License — see [LICENSE](LICENSE).
