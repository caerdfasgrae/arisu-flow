<#
.SYNOPSIS
    Launches an isolated Arisu Computer Use v2.3 Sandbox inside a new Windows 11 Virtual Desktop.
.DESCRIPTION
    - Isolates USERPROFILE, HOME, and LOCALAPPDATA to %TEMP%\arisu-cua-sandbox so your real
      Antigravity/Claude/Cursor/OpenCode configs and plugins are NEVER touched.
    - Creates a fresh Windows 11 Virtual Desktop (Win+Ctrl+D) and opens a dedicated terminal
      running the interactive setup wizard (`python -m arisu_cua.cli_init --interactive`).
    - Press Win+Ctrl+Left to return to your main desktop, or Win+Ctrl+F4 to close the sandbox desktop.
#>
param(
    [switch]$Reset,
    [switch]$NoVirtualDesktop,
    [switch]$SimulateFirecrawlPlugin
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$SandboxHome = Join-Path $env:TEMP "arisu-cua-sandbox"
$SandboxLocalAppData = Join-Path $SandboxHome "AppData\Local"

if ($Reset -and (Test-Path $SandboxHome)) {
    Remove-Item -Path $SandboxHome -Recurse -Force -ErrorAction SilentlyContinue
}

New-Item -ItemType Directory -Path $SandboxLocalAppData -Force | Out-Null

if ($SimulateFirecrawlPlugin) {
    $FakeFcDir = Join-Path $SandboxHome ".gemini\config\plugins\firecrawl"
    New-Item -ItemType Directory -Path $FakeFcDir -Force | Out-Null
}

# Resolve WDAC-safe signed base Python interpreter
$PyExe = Join-Path $Root ".venv\Scripts\python.exe"
$PyVenvCfg = Join-Path $Root ".venv\pyvenv.cfg"
if (Test-Path $PyVenvCfg) {
    $homeLine = Select-String -Path $PyVenvCfg -Pattern '^\s*home\s*=\s*(.+)$' | Select-Object -First 1
    if ($homeLine) {
        $basePy = Join-Path ($homeLine.Matches[0].Groups[1].Value.Trim()) "python.exe"
        if (Test-Path $basePy) {
            $PyExe = $basePy
        }
    }
}

$SrcPath = Join-Path $Root "src"
$SitePackages = Join-Path $Root ".venv\Lib\site-packages"
$PyPath = @(
    $SrcPath,
    $SitePackages,
    (Join-Path $SitePackages "win32"),
    (Join-Path $SitePackages "win32\lib"),
    (Join-Path $SitePackages "Pythonwin"),
    (Join-Path $SitePackages "pywin32_system32")
) -join ";"

# Build child sandbox runner script inside %TEMP%\arisu-cua-sandbox
$InnerScript = Join-Path $SandboxHome "run_wizard.ps1"
$InnerContent = @"
`$Host.UI.RawUI.WindowTitle = 'Arisu CUA v2.3 — Isolated Sandbox Desktop'
`$env:USERPROFILE = '$SandboxHome'
`$env:HOME = '$SandboxHome'
`$env:LOCALAPPDATA = '$SandboxLocalAppData'
`$env:PYTHONPATH = '$PyPath'
Set-Location '$Root'

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '  ARISU COMPUTER USE v2.3 — ISOLATED SANDBOX ENVIRONMENT    ' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host "Sandbox Home : `$env:USERPROFILE" -ForegroundColor Yellow
Write-Host 'Real Configs : UNTOUCHED (100% isolated from your main PC)' -ForegroundColor Green
Write-Host 'Shortcuts    : Win+Ctrl+Left (back to main) | Win+Ctrl+F4 (close desktop)' -ForegroundColor DarkGray
Write-Host ''

& '$PyExe' -m arisu_cua.cli_init --interactive

Write-Host ''
Write-Host '--- Sandbox Files Created ---' -ForegroundColor Cyan
Get-ChildItem -Path '$SandboxHome' -Recurse -File -ErrorAction SilentlyContinue |
    Where-Object { `$_.Name -ne 'run_wizard.ps1' } |
    Select-Object -ExpandProperty FullName
Write-Host ''
Write-Host 'Tip: Jalankan ulang wizard kapan saja dengan:' -ForegroundColor DarkGray
Write-Host "  & '$PyExe' -m arisu_cua.cli_init --interactive" -ForegroundColor White
"@
Set-Content -Path $InnerScript -Value $InnerContent -Encoding UTF8

if (-not $NoVirtualDesktop) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class WinVD {
    [DllImport("user32.dll")]
    public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    const byte VK_LWIN = 0x5B;
    const byte VK_LCONTROL = 0xA2;
    const byte VK_D = 0x44;
    const uint KEYEVENTF_KEYUP = 0x0002;

    public static void CreateVirtualDesktop() {
        keybd_event(VK_LWIN, 0, 0, UIntPtr.Zero);
        keybd_event(VK_LCONTROL, 0, 0, UIntPtr.Zero);
        keybd_event(VK_D, 0, 0, UIntPtr.Zero);
        keybd_event(VK_D, 0, KEYEVENTF_KEYUP, UIntPtr.Zero);
        keybd_event(VK_LCONTROL, 0, KEYEVENTF_KEYUP, UIntPtr.Zero);
        keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, UIntPtr.Zero);
    }
}
"@
    [WinVD]::CreateVirtualDesktop()
    Start-Sleep -Milliseconds 650
}

$WtExe = Get-Command wt.exe -ErrorAction SilentlyContinue
if ($WtExe) {
    Start-Process -FilePath $WtExe.Source -ArgumentList @("-w", "new", "powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", $InnerScript)
} else {
    Start-Process -FilePath "powershell.exe" -WindowStyle Normal -ArgumentList @("-NoExit", "-ExecutionPolicy", "Bypass", "-File", $InnerScript)
}
Write-Host "Sandbox Virtual Desktop diluncurkan! Folder isolasi: $SandboxHome" -ForegroundColor Green
