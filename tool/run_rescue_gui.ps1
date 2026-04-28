param(
    [string]$PythonCommand = ""
)

$ErrorActionPreference = "Stop"

function Test-PythonTkinter {
    param([string]$Command)

    try {
        $result = & $Command -c "import sys; import tkinter; print(sys.version.split()[0])" 2>&1
        if ($LASTEXITCODE -ne 0) {
            return @{
                Ok = $false
                Detail = ($result | Out-String).Trim()
            }
        }
        return @{
            Ok = $true
            Detail = ($result | Out-String).Trim()
        }
    }
    catch {
        return @{
            Ok = $false
            Detail = $_.Exception.Message
        }
    }
}

function Find-UsablePython {
    param([string]$Preferred)

    $candidates = @()
    if ($Preferred) {
        $candidates += $Preferred
    }
    $candidates += @("python", "pythonw", "py", "pyw")

    foreach ($candidate in $candidates) {
        if (-not (Get-Command $candidate -ErrorAction SilentlyContinue)) {
            continue
        }
        $test = Test-PythonTkinter -Command $candidate
        if ($test.Ok) {
            return @{
                Command = $candidate
                Detail = $test.Detail
            }
        }
        Write-Warning "Python candidate '$candidate' is not usable for this GUI: $($test.Detail)"
    }

    return $null
}

function Show-DependencyWarning {
    param(
        [string]$Name,
        [string]$Command,
        [string]$InstallHint
    )

    if (-not (Get-Command $Command -ErrorAction SilentlyContinue)) {
        Write-Warning "$Name was not found. $InstallHint"
        return
    }

    try {
        $version = & $Command --version 2>&1
        Write-Host "${Name}: $($version | Select-Object -First 1)"
    }
    catch {
        Write-Warning "$Name exists but could not be checked: $($_.Exception.Message)"
    }
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $scriptDir
$guiScript = Join-Path $scriptDir "rescue_gui.py"
$codexHome = Join-Path $env:USERPROFILE ".codex"

if (-not (Test-Path $guiScript)) {
    throw "Missing GUI script: $guiScript"
}

$python = Find-UsablePython -Preferred $PythonCommand
if (-not $python) {
    throw "No usable Python with tkinter was found. Install Python 3 with tkinter, or run with -PythonCommand <path-to-python>."
}

Write-Host "Python: $($python.Command) $($python.Detail)"
# Dependency checks below intentionally cover: Get-Command node, Get-Command codex.
Show-DependencyWarning -Name "Node.js" -Command "node" -InstallHint "Node is needed for live Codex IPC actions."
Show-DependencyWarning -Name "Codex CLI" -Command "codex" -InstallHint "Codex CLI is needed for fallback compaction."

if (-not (Test-Path $codexHome)) {
    Write-Warning "Codex Home was not found at $codexHome. Open Codex Desktop at least once before using this tool."
}
else {
    Write-Host "Codex Home: $codexHome"
}

if ($python.Command -in @("pyw", "pythonw")) {
    Start-Process -FilePath $python.Command -ArgumentList @($guiScript) -WorkingDirectory $projectRoot | Out-Null
    exit 0
}

& $python.Command $guiScript
exit $LASTEXITCODE
