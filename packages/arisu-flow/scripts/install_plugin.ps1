$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$SourcePlugin = Join-Path $Root "plugin"
$GlobalPlugins = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$TargetPlugin = Join-Path $GlobalPlugins "arisu-flow"
$PyPath = Join-Path $Root ".venv\Scripts\python.exe"
$SitePackages = Join-Path $Root ".venv\Lib\site-packages"
$SrcPath = Join-Path $Root "src"
$SiblingCuaSrc = Join-Path (Split-Path -Parent $Root) "arisu-computer-use\src"

if (-not (Test-Path $PyPath)) {
    Write-Error "Virtualenv Python tidak ditemukan: $PyPath. Jalankan 'uv sync --extra cua' terlebih dulu."
    exit 1
}

# Prefer signed base Python interpreter from pyvenv.cfg so WDAC / Smart App Control never blocks the shim.
$McpCommand = $PyPath
$PyVenvCfg = Join-Path $Root ".venv\pyvenv.cfg"
if (Test-Path $PyVenvCfg) {
    $homeLine = Select-String -Path $PyVenvCfg -Pattern '^\s*home\s*=\s*(.+)$' | Select-Object -First 1
    if ($homeLine) {
        $basePy = Join-Path ($homeLine.Matches[0].Groups[1].Value.Trim()) "python.exe"
        if ((Test-Path $basePy) -and ((Get-AuthenticodeSignature $basePy).Status -eq "Valid")) {
            $McpCommand = $basePy
        }
    }
}

New-Item -ItemType Directory -Path $TargetPlugin -Force | Out-Null
Copy-Item -Path (Join-Path $SourcePlugin "*") -Destination $TargetPlugin -Recurse -Force

$TargetMcp = Join-Path $TargetPlugin "mcp_config.json"
if (Test-Path $TargetMcp) {
    $mcpJson = Get-Content -Path $TargetMcp -Raw -Encoding UTF8 | ConvertFrom-Json
    $mcpJson.mcpServers."arisu-flow".command = $McpCommand
    if ($null -eq $mcpJson.mcpServers."arisu-flow".env) {
        $mcpJson.mcpServers."arisu-flow" | Add-Member -NotePropertyName "env" -NotePropertyValue ([PSCustomObject]@{}) -Force
    }
    if ($McpCommand -ne $PyPath) {
        $entries = @(
            $SrcPath,
            $SitePackages,
            (Join-Path $SitePackages "win32"),
            (Join-Path $SitePackages "win32\lib"),
            (Join-Path $SitePackages "Pythonwin"),
            (Join-Path $SitePackages "pywin32_system32")
        )
        if (Test-Path $SiblingCuaSrc) {
            $entries += $SiblingCuaSrc
        }
        $mcpJson.mcpServers."arisu-flow".env | Add-Member -NotePropertyName "PYTHONPATH" -NotePropertyValue ($entries -join ";") -Force
    }
    $mcpJson.mcpServers."arisu-flow".env | Add-Member -NotePropertyName "ARISU_FLOW_DIR" -NotePropertyValue (Join-Path $Root "examples") -Force
    $buildTs = [DateTimeOffset]::Now.ToUnixTimeSeconds().ToString()
    $mcpJson.mcpServers."arisu-flow".env | Add-Member -NotePropertyName "ARISU_BUILD_TS" -NotePropertyValue $buildTs -Force
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($TargetMcp, ($mcpJson | ConvertTo-Json -Depth 6), $utf8NoBom)
}

Write-Host "Plugin Arisu Flow terpasang di: $TargetPlugin" -ForegroundColor Green
Write-Host "Cek kesiapan: python -m arisu_flow.cli doctor --json" -ForegroundColor Cyan
