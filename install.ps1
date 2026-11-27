<#
.SYNOPSIS
    Deploy Atlas on this machine.

.DESCRIPTION
    powershell -ExecutionPolicy Bypass -File install.ps1
    powershell -ExecutionPolicy Bypass -File install.ps1 -Remove

    It does three things and reports each one:

    1. installs the startup entry that opens the window at login,
    2. registers the one-minute "Atlas ensure" task that starts the board only
       when an Atlas window is open and the board is not answering, and starts
       every server in servers.json marked auto,
    3. starts every server in servers.json marked auto, then the board now.

    There is no Windows service and nothing resident: the board exits 90 seconds
    after the page stops asking. The servers it starts are detached from the
    board, so they keep running after it exits.
#>

param(
    [switch]$Remove,
    [int]$Port = 8897,
    [string]$Python = "C:\Python314\pythonw.exe"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$startup = [Environment]::GetFolderPath("Startup")
$shortcut = Join-Path $startup "Atlas.vbs"
$taskName = "Atlas ensure"

function Say($ok, $what) {
    $mark = if ($ok) { "ok  " } else { "FAIL" }
    Write-Host ("{0} {1}" -f $mark, $what)
}

if ($Remove) {
    if (Test-Path $shortcut) { Remove-Item $shortcut -Force }
    Say (-not (Test-Path $shortcut)) "startup entry removed"

    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & schtasks /Delete /TN $taskName /F 2>&1 | Out-Null
    & schtasks /Query /TN $taskName 2>&1 | Out-Null
    $gone = $LASTEXITCODE -ne 0
    $ErrorActionPreference = $previous
    Say $gone "scheduled task removed"

    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*$here*board.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Say $true "board stopped"
    return
}

if (-not (Test-Path $Python)) { throw "python not found at $Python; pass -Python" }
if (-not (Test-Path (Join-Path $here "board.py"))) { throw "board.py is not beside install.ps1" }

# pythonw writes nothing to a console, so the reporting below uses the console
# build beside it when there is one. The installed wrappers keep pythonw, because
# they must not flash a window; their failures land in logs/servers.log.
$console = $Python
$probe = $Python -replace "pythonw\.exe$", "python.exe"
if ($probe -ne $Python -and (Test-Path $probe)) { $console = $probe }

# 1. Startup entry. The template carries __DIR__ so the folder can move.
$template = Get-Content (Join-Path $here "launch.vbs") -Raw
$template = $template.Replace("__DIR__", $here)
Set-Content -Path $shortcut -Value $template -Encoding ASCII
Say (Test-Path $shortcut) "startup entry: $shortcut"

# 2. The one-minute task, through a wrapper so the path needs no quoting games.
#    The servers come first: they must be up whether or not a window is open, so
#    a link you paste is never dead. The board follows, and only starts when an
#    Atlas window is actually asking for it.
$wrapper = Join-Path $here "ensure.vbs"
$ensure = @"
' Atlas ensure - run every minute by the "Atlas ensure" task.
' Starts every server in servers.json marked auto, then the board itself, which
' only starts when an Atlas window is open and the board is not answering.
Set shell = CreateObject("WScript.Shell")
shell.Run """$Python"" ""$here\servers.py"" --ensure", 0, False
shell.Run """$Python"" ""$here\board.py"" --ensure", 0, False
"@
Set-Content -Path $wrapper -Value $ensure -Encoding ASCII

$run = "wscript.exe `"$wrapper`""
& schtasks /Create /TN $taskName /TR $run /SC MINUTE /MO 1 /F 2>&1 | Out-Null
$created = ((& schtasks /Query /TN $taskName 2>&1) -match "Atlas ensure")
Say $created "scheduled task: $taskName, every minute"

# 3. Start the servers this machine expects, then the board.
$serversPy = Join-Path $here "servers.py"
if (Test-Path $serversPy) {
    & $console $serversPy --ensure 2>&1 | ForEach-Object { if ($_ -match "^\s*(started|failed|skipped):") { Write-Host ("     " + $_) } }
    Say ($LASTEXITCODE -eq 0) "servers ensured from servers.json"
}

$answering = $false
try { $answering = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/health" -TimeoutSec 2).StatusCode -eq 200 } catch {}
if (-not $answering) {
    Start-Process -FilePath $Python -ArgumentList "`"$here\board.py`" --port $Port" -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 250
        try {
            if ((Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/health" -TimeoutSec 2).StatusCode -eq 200) { $answering = $true; break }
        } catch {}
    }
}
Say $answering "board answering on http://127.0.0.1:$Port/"

$health = try { (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/health" -TimeoutSec 3).Content | ConvertFrom-Json } catch { $null }
if ($health) { Say ([bool]$health.up) "OpenCode server reachable" }

if (Test-Path $serversPy) {
    Write-Host ""
    & $console $serversPy --status 2>&1 | ForEach-Object { Write-Host ("     " + $_) }
}