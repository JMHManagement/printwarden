# Install PrintWarden on a Windows PC: a "PrintWarden" app in the Start Menu that runs in the background with a
# tray icon (Open dashboard, Start when I log in, Run setup again, Open settings folder, View log, Quit). The first launch opens the setup page.
#
#   Double-click "Install PrintWarden.cmd", or:  powershell -ExecutionPolicy Bypass -File .\install.ps1
#
#   -Uninstall      remove the shortcuts and the program's .venv (asks before touching your settings and history)
#   -Foreground     the old behaviour: no tray, run in this window (other arguments go to the program: -Foreground setup)
#   -StartAtLogin / -NoStartAtLogin   answer the "start when I log in" question
#   -NoLaunch       install but don't start it
#   -DeleteData / -KeepData           with -Uninstall: answer the question about your settings and history
#
# Keep this folder: the Start Menu shortcut runs PrintWarden from it. Nothing here needs administrator rights.
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [switch]$Foreground,
    [switch]$StartAtLogin,
    [switch]$NoStartAtLogin,
    [switch]$NoLaunch,
    [switch]$DeleteData,
    [switch]$KeepData,
    [Parameter(ValueFromRemainingArguments = $true)] [string[]]$Rest
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$venvPythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"

function Invoke-Native {
    # Run a program, show its output, and return only its exit code (stderr text is not an error by itself).
    param([string]$Exe, [string[]]$Arguments)
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Exe @Arguments | Out-Host; return $LASTEXITCODE }
    catch { Write-Host $_.Exception.Message; return -1 }       # the program couldn't even be started
    finally { $ErrorActionPreference = $old }
}

function Ask-Yes {
    # y/n in the console. Returns $Default if nobody can answer (no console).
    param([string]$Question, [bool]$Default)
    $hint = if ($Default) { "[Y/n]" } else { "[y/N]" }
    try { $answer = Read-Host "$Question $hint" } catch { return $Default }
    if ([string]::IsNullOrWhiteSpace($answer)) { return $Default }
    return $answer.Trim().ToLower().StartsWith("y")
}

function Test-StoreStub {
    # Windows ships a "python.exe" in WindowsApps that is only a shortcut to the Microsoft Store. It opens the Store
    # instead of running Python, so it must not be run. A Python really installed from the Store lives behind the
    # same name, so look for the installed package.
    param([string]$Path)
    if (-not $Path -or $Path -notlike "*\Microsoft\WindowsApps\*") { return $false }
    try { return -not (Get-AppxPackage -Name "PythonSoftwareFoundation.Python.3*" -ErrorAction Stop) } catch { return $true }
}

$script:SkippedStoreStub = $false

function Find-Python {
    # The first Python 3.12 or newer: $env:PYTHON, then python, then the py launcher. Skips Microsoft's Store stub.
    $candidates = @()
    if ($env:PYTHON) { $candidates += , @($env:PYTHON) }
    $candidates += , @("python")
    $candidates += , @("py", "-3")
    foreach ($c in $candidates) {
        $old = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $exe = $c[0]
            $extra = @($c | Select-Object -Skip 1)
            $where = Get-Command $exe -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($where -and (Test-StoreStub $where.Source)) { $script:SkippedStoreStub = $true; continue }
            $found = & $exe @extra -c "import sys; sys.exit(0) if sys.version_info >= (3, 12) else sys.exit(1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $path = & $exe @extra -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $path) { return ($path | Select-Object -First 1).Trim() }
            }
        } catch { } finally { $ErrorActionPreference = $old }
    }
    return $null
}

function Update-PathFromSystem {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}

$script:StopTimeoutCode = 3     # what `tray --stop` exits with when a tray was asked to quit and didn't (tray.STOP_TIMEOUT_CODE)

function Stop-Tray {
    # A running PrintWarden keeps its files open; ask it to quit first. Stops the script, saying so, only when it was
    # asked and didn't quit in time. Any other failure means the .venv itself can't run (its base Python was removed,
    # files corrupted): nothing is running from it, so carry on. Returns $true when the .venv's Python answered, and
    # $false when it didn't (the install then deletes and recreates the .venv).
    if (-not (Test-Path $venvPython)) { return $true }
    $code = Invoke-Native $venvPython @("-m", "printer_control", "tray", "--stop")
    if ($code -eq $script:StopTimeoutCode) {
        Write-Host "PrintWarden is still running and didn't quit when asked."
        Write-Host "Right-click its icon near the clock (click the ^ arrow if it's hidden) and choose Quit, then run this again."
        exit 1
    }
    if ($code -ne 0) {
        Write-Host "The program's .venv folder can't run Python (code $code), so there is nothing running from it to stop."
        return $false
    }
    return $true
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
    Write-Host "Removing PrintWarden..."
    $dataFolder = $null
    if ((Test-Path $venvPython) -and (Stop-Tray)) {
        [void](Invoke-Native $venvPython @("-m", "printer_control", "desktop", "uninstall"))
        $dataFolder = (& $venvPython -m printer_control desktop home | Select-Object -First 1)
    } else {
        $programs = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
        foreach ($lnk in @((Join-Path $programs "PrintWarden.lnk"), (Join-Path $programs "Startup\PrintWarden.lnk"))) {
            if (Test-Path $lnk) { Remove-Item $lnk -Force; Write-Host "Removed $lnk" }
        }
        $dataFolder = if ($env:PRINTWARDEN_HOME) { $env:PRINTWARDEN_HOME } else { Join-Path $env:APPDATA "PrintWarden" }
    }
    if (Test-Path (Join-Path $PSScriptRoot ".venv")) {
        try {
            Remove-Item (Join-Path $PSScriptRoot ".venv") -Recurse -Force -ErrorAction Stop
            Write-Host "Removed the program's .venv folder."
        } catch {
            Write-Host "Couldn't remove the .venv folder: something still has it open, almost certainly PrintWarden itself."
            Write-Host "Right-click the PrintWarden icon near the clock (click the ^ arrow if it's hidden), choose Quit, and run this again."
            exit 1
        }
    }
    $here = (Resolve-Path $PSScriptRoot).Path.TrimEnd("\")
    if ($dataFolder -and (Test-Path $dataFolder) -and ((Resolve-Path $dataFolder).Path.TrimEnd("\") -ne $here)) {
        Write-Host ""
        Write-Host "Your settings (printer address, access code, API key), history and timelapses are in:"
        Write-Host "    $dataFolder"
        $delete = if ($DeleteData) { $true } elseif ($KeepData) { $false } else { Ask-Yes "Delete that folder too? This cannot be undone." $false }
        if ($delete) {
            try { Remove-Item $dataFolder -Recurse -Force -ErrorAction Stop; Write-Host "Deleted $dataFolder" }
            catch { Write-Host "Couldn't delete $dataFolder (a file in it is open). Quit PrintWarden from its tray icon and delete the folder yourself." }
        } else { Write-Host "Kept $dataFolder (a later install picks it up again)." }
    } elseif ($dataFolder) {
        Write-Host "Your settings and history are inside this folder ($here), so they were left alone."
    }
    Write-Host ""
    Write-Host "Done. Delete this folder yourself if you no longer need it."
    exit 0
}

# ---------------------------------------------------------------- install
$python = Find-Python
if (-not $python) {
    Write-Host "PrintWarden needs Python 3.12 or newer, and it isn't installed on this PC."
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Windows can install it for you (winget install -e --id Python.Python.3.12), which also accepts Python's license terms."
        if (Ask-Yes "Install Python 3.12 now?" $false) {
            [void](Invoke-Native "winget" @("install", "-e", "--id", "Python.Python.3.12", "--accept-source-agreements", "--accept-package-agreements"))
            Update-PathFromSystem
            $python = Find-Python
            if (-not $python) {
                $guess = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
                if (Test-Path $guess) { $env:PYTHON = $guess; $python = Find-Python }
            }
        }
    }
    if (-not $python) {
        if ($script:SkippedStoreStub) {
            Write-Host "The 'python' on this PC is only Microsoft's Store shortcut (it opens the Store instead of running Python), so it was skipped."
        }
        Write-Host "Install Python 3.12 or newer from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this again."
        exit 1
    }
}
Write-Host "Using Python at $python"
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) { Write-Host "Note: curl is needed to list and send files to the printer's card." }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { Write-Host "Note: ffmpeg is optional (timelapse videos)." }

if (-not (Stop-Tray)) {
    try {
        Remove-Item (Join-Path $PSScriptRoot ".venv") -Recurse -Force -ErrorAction Stop
        Write-Host "Deleted the broken .venv folder; making a new one."
    } catch {
        Write-Host "Couldn't delete the broken .venv folder: something still has it open, almost certainly PrintWarden itself."
        Write-Host "Right-click the PrintWarden icon near the clock (click the ^ arrow if it's hidden), choose Quit, and run this again."
        exit 1
    }
}
if (-not (Test-Path $venvPython)) {
    Write-Host "Setting up PrintWarden's own Python environment..."
    if ((Invoke-Native $python @("-m", "venv", ".venv")) -ne 0) { Write-Host "Couldn't create the .venv folder. If PrintWarden is running, quit it from its tray icon first."; exit 1 }
}
Write-Host "Installing what PrintWarden needs (a minute or two the first time)..."
[void](Invoke-Native $venvPython @("-m", "pip", "install", "--quiet", "--upgrade", "pip"))
if ((Invoke-Native $venvPython @("-m", "pip", "install", "--quiet", "-r", "requirements.txt")) -ne 0) {
    Write-Host "Installing the requirements failed. Check your internet connection and run this again."
    exit 1
}

if ($Foreground) {
    & $venvPython -m printer_control @Rest
    exit $LASTEXITCODE
}

if ((Invoke-Native $venvPython @("-m", "printer_control", "desktop", "install")) -ne 0) { Write-Host "Couldn't create the Start Menu shortcut."; exit 1 }
$atLogin = if ($StartAtLogin) { $true } elseif ($NoStartAtLogin) { $false } else { Ask-Yes "Start PrintWarden automatically when you log in to Windows?" $true }
if ($atLogin) { [void](Invoke-Native $venvPython @("-m", "printer_control", "desktop", "autostart", "on")) }

Write-Host ""
Write-Host "PrintWarden is installed. Find it in the Start Menu as 'PrintWarden'; it runs in the background,"
Write-Host "with an icon near the clock (click the ^ arrow if it's hidden) that has Open dashboard, Run setup again, View log and Quit."
Write-Host ""
Write-Host "Windows Firewall will probably ask about 'Python' the first time it runs. Choose 'Private networks' and"
Write-Host "Allow access: that lets your phone and other computers at home open the dashboard. (The claude.ai"
Write-Host "connector needs nothing inbound if you use Tailscale Funnel later.) Public networks are not needed."
Write-Host ""
if ($NoLaunch) { Write-Host "Not started (-NoLaunch). Start it from the Start Menu."; exit 0 }
Write-Host "Windows sleep stops PrintWarden: set 'Sleep: Never' while plugged in (Settings, System, Power) while a print runs."
Write-Host ""
Write-Host "Starting it now. Your browser will open the setup page: you need the printer's access code"
Write-Host "(on the printer: Settings, then WLAN or LAN)."
Start-Process -FilePath $venvPythonw -ArgumentList @("-m", "printer_control", "tray") -WorkingDirectory $PSScriptRoot
