$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$SourcePlugin = Join-Path $Root "plugin"
$GlobalPlugins = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$TargetPlugin = Join-Path $GlobalPlugins "arisu-computer-use"
$SpikePlugin = Join-Path $GlobalPlugins "arisu-computer-use-spike"
$PyPath = Join-Path $Root ".venv\Scripts\python.exe"
$SitePackages = Join-Path $Root ".venv\Lib\site-packages"
$SrcPath = Join-Path $Root "src"

if (-not (Test-Path $PyPath)) {
    Write-Error "Virtualenv Python tidak ditemukan: $PyPath. Jalankan 'uv sync' terlebih dulu."
    exit 1
}

# Prefer the officially installed, signed base Python interpreter from pyvenv.cfg (e.g. AppData\Local\Programs\Python)
# so Windows Smart App Control / WDAC does not block a newly-created venv shim under Documents\.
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

if (Test-Path $TargetPlugin) {
    $NestedPlugin = Join-Path $TargetPlugin "plugin"
    if (Test-Path $NestedPlugin) {
        Remove-Item -Path $NestedPlugin -Recurse -Force -ErrorAction SilentlyContinue
    }
} else {
    New-Item -ItemType Directory -Path $TargetPlugin -Force | Out-Null
}

Copy-Item -Path (Join-Path $SourcePlugin "*") -Destination $TargetPlugin -Recurse -Force

$TargetMcp = Join-Path $TargetPlugin "mcp_config.json"
if (Test-Path $TargetMcp) {
    $mcpJson = Get-Content -Path $TargetMcp -Raw -Encoding UTF8 | ConvertFrom-Json
    $mcpJson.mcpServers."arisu-cua".command = $McpCommand
    if ($null -eq $mcpJson.mcpServers."arisu-cua".env) {
        $mcpJson.mcpServers."arisu-cua" | Add-Member -NotePropertyName "env" -NotePropertyValue ([PSCustomObject]@{}) -Force
    }
    if ($McpCommand -ne $PyPath) {
        $pyPathEntries = @(
            $SrcPath,
            $SitePackages,
            (Join-Path $SitePackages "win32"),
            (Join-Path $SitePackages "win32\lib"),
            (Join-Path $SitePackages "Pythonwin"),
            (Join-Path $SitePackages "pywin32_system32")
        ) -join ";"
        $mcpJson.mcpServers."arisu-cua".env | Add-Member -NotePropertyName "PYTHONPATH" -NotePropertyValue $pyPathEntries -Force
    }
    $buildTs = [DateTimeOffset]::Now.ToUnixTimeSeconds().ToString()
    $mcpJson.mcpServers."arisu-cua".env | Add-Member -NotePropertyName "ARISU_BUILD_TS" -NotePropertyValue $buildTs -Force
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($TargetMcp, ($mcpJson | ConvertTo-Json -Depth 6), $utf8NoBom)
}

Write-Host "Plugin Arisu Computer Use terpasang di: $TargetPlugin" -ForegroundColor Green
Write-Host "Tip: Jalankan 'uv run arisu-cua-init' untuk wizard setup interaktif (pilihan harness, model fast-worker, & Firecrawl)." -ForegroundColor Cyan

if (Test-Path $SpikePlugin) {
    try {
        Remove-Item -Path $SpikePlugin -Recurse -Force -ErrorAction Stop
        Write-Host "Plugin spike sementara dihapus: $SpikePlugin" -ForegroundColor Yellow
    } catch {
        Write-Warning "Folder plugin spike masih dipakai Antigravity ($SpikePlugin). Nonaktifkan via Settings atau hapus setelah restart."
    }
}
