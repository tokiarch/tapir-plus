@echo off
rem Installs Tapir Plus for the current Windows user. Open this file in Notepad to read what it does.
title Install Tapir Plus
set "TP_SELF=%~f0"
powershell -NoProfile -Command "& ([scriptblock]::Create(([IO.File]::ReadAllText($env:TP_SELF) -split '(?m)^#PS#\r?$',2)[1]))"
set "TP_RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %TP_RESULT%
#PS#
$version = '0.1.0'
$source = "https://github.com/tokiarch/tapir-plus/archive/refs/tags/v$version.zip"
if ($env:TAPIR_PLUS_SOURCE) { $source = $env:TAPIR_PLUS_SOURCE }

Write-Host "Tapir Plus $version for Archicad"
Write-Host ''
Write-Host 'This will, for your Windows account only:'
Write-Host '  1. install uv, a Python installer from astral.sh, if you do not have it'
Write-Host '  2. install Tapir Plus and the Python it needs'
Write-Host '  3. add Tapir Plus to the settings of Claude Desktop, after saving a copy of them'
Write-Host ''
Write-Host 'Close Claude completely first, also in the system tray next to the clock.'
Write-Host ''
if ((Read-Host 'Continue? (Y/N)') -notmatch '^\s*y') { Write-Host 'Nothing was changed.'; exit 0 }

function Find-Uv {
    $found = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { return $found.Source }
    $usual = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if (Test-Path -LiteralPath $usual) { return $usual }
}

$uv = Find-Uv
if (-not $uv) {
    Write-Host 'Installing uv...'
    powershell -NoProfile -ExecutionPolicy ByPass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
    $uv = Find-Uv
    if (-not $uv) { Write-Host 'uv could not be installed. See https://docs.astral.sh/uv/ and then run this file again.'; exit 1 }
}

Write-Host 'Installing Tapir Plus...'
& $uv tool install --force --python 3.13 "tapir-plus @ $source"
if ($LASTEXITCODE) {
    Write-Host ''
    Write-Host 'Tapir Plus was not installed. If Claude is still open, close it completely and run this file again.'
    exit 1
}
$command = Join-Path (& $uv tool dir --bin) 'tapir-plus.exe'
$python = Join-Path (& $uv tool dir) 'tapir-plus\Scripts\python.exe'

Write-Host ''
& $python -m tapir_plus.connect $command
$connected = $LASTEXITCODE -eq 0
Write-Host ''
Write-Host 'Tapir Plus is installed.'
if (-not $connected) { Write-Host 'Add it to your MCP client yourself. The command is:'; Write-Host "  $command" }
Write-Host 'For Claude Code, run:'
Write-Host "  claude mcp add --scope user tapir-plus -- `"$command`""
Write-Host ''
Write-Host 'Archicad also needs the Tapir add-on: https://github.com/ENZYME-APD/tapir-archicad-automation/releases/latest'
Write-Host 'Then start Claude again.'
exit 0
