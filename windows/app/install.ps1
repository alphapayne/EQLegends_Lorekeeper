# Installs or updates Lorekeeper for this Windows user. No admin rights needed.
#  1. Stops Lorekeeper if it's running (asks it to quit, then ends it if it doesn't).
#  2. Copies this folder to %LOCALAPPDATA%\Programs\Lorekeeper (only changed files are copied).
#  3. Updates the Desktop and Start menu shortcuts, then starts Lorekeeper.
# Settings, alerts, history and voices live in %APPDATA%\Lorekeeper and %LOCALAPPDATA%\Lorekeeper and are kept.
param([switch]$NoStart, [string]$LogFile = '')
$ErrorActionPreference = 'Stop'

# Each step goes to the screen and, when started from Lorekeeper's Update button, to its update.log.
function Say([string]$Text, [string]$Color = '') {
    try { if ($Color) { Write-Host $Text -ForegroundColor $Color } else { Write-Host $Text } } catch { }
    if ($LogFile -and $Text) {
        try { Add-Content -LiteralPath $LogFile -Value ((Get-Date -Format 'HH:mm:ss') + '  ' + $Text) -Encoding UTF8 } catch { }
    }
}

function Get-Lorekeeper {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'lorekeeper\.py' }
}

try {
    $src = Split-Path -Parent $PSScriptRoot
    $dest = Join-Path $env:LOCALAPPDATA 'Programs\Lorekeeper'
    $ver = '?'
    $m = Select-String -Path (Join-Path $PSScriptRoot 'lorekeeper.py') -Pattern 'VERSION = "([^"]+)"' | Select-Object -First 1
    if ($m) { $ver = $m.Matches[0].Groups[1].Value }
    Say "Lorekeeper $ver - install / update"
    Say ''

    # 1. Stop any running copy so its files can be replaced
    if (@(Get-Lorekeeper).Count -gt 0) {
        Say 'Stopping the running Lorekeeper...'
        $port = 8765
        try {
            $cfg = Get-Content (Join-Path $env:APPDATA 'Lorekeeper\config.json') -Raw | ConvertFrom-Json
            if ($cfg.port) { $port = [int]$cfg.port }
        } catch { }
        try {
            Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://127.0.0.1:$port/api/quit" `
                -Body '{}' -ContentType 'application/json' -TimeoutSec 3 | Out-Null
        } catch { }
        for ($i = 0; $i -lt 20 -and @(Get-Lorekeeper).Count -gt 0; $i++) { Start-Sleep -Milliseconds 250 }
        Get-Lorekeeper | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Milliseconds 700
        if (@(Get-Lorekeeper).Count -gt 0) { throw 'Lorekeeper is still running and could not be stopped. Close it and try again.' }
    }

    # 2. Copy the program into place (skipped when this already is the installed copy)
    $same = [IO.Path]::GetFullPath($src).TrimEnd('\') -ieq [IO.Path]::GetFullPath($dest).TrimEnd('\')
    if (-not $same) {
        Say "Installing to $dest"
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        Say 'Copying files...'
        robocopy "$src" "$dest" /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "Copying the files failed (robocopy code $LASTEXITCODE)." }
    }
    Get-ChildItem -Path $dest -Recurse -File | Unblock-File -ErrorAction SilentlyContinue

    # 3. Shortcuts point at the installed copy
    Say 'Updating shortcuts...'
    & (Join-Path $dest 'app\create-shortcuts.ps1')

    Say ''
    Say "Lorekeeper $ver is installed."
    if (-not $same) {
        Say 'You can delete the folder you ran this from, and any older Lorekeeper folder you used before.'
    }

    if (-not $NoStart) {
        Say 'Starting Lorekeeper...'
        $py = Join-Path $dest 'python\pythonw.exe'
        $app = Join-Path $dest 'app\lorekeeper.py'
        if (-not (Test-Path -LiteralPath $py)) { throw "Can't find $py" }
        Start-Process -FilePath $py -ArgumentList @("`"$app`"", '--app') -WorkingDirectory $dest
    }
    exit 0
} catch {
    Say ''
    Say "Install failed: $($_.Exception.Message)" 'Red'
    if ($_.InvocationInfo) { Say ("  at line " + $_.InvocationInfo.ScriptLineNumber + ": " + $_.InvocationInfo.Line.Trim()) }
    # Don't leave the user without Lorekeeper: start the copy that was there before, if it's stopped.
    try {
        $old = Join-Path $env:LOCALAPPDATA 'Programs\Lorekeeper'
        $py = Join-Path $old 'python\pythonw.exe'
        if (-not $NoStart -and @(Get-Lorekeeper).Count -eq 0 -and (Test-Path -LiteralPath $py)) {
            Say 'Starting the Lorekeeper you had before...'
            Start-Process -FilePath $py -ArgumentList @("`"$(Join-Path $old 'app\lorekeeper.py')`"", '--app') -WorkingDirectory $old
        }
    } catch { }
    exit 1
}
