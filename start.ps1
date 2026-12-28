param([switch]$KeepWindowOnError, [switch]$CheckOnly, [switch]$Replay)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$previousPath = $env:Path
$verify = 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32 else 1)'
Push-Location -LiteralPath $PSScriptRoot
try {
    if ($Replay) {
        $offline = Join-Path $PSScriptRoot 'build\frontend\replay.html'
        if (-not (Test-Path -LiteralPath $offline)) { throw 'Build the frontend first to use offline replay.' }
        Invoke-Item -LiteralPath $offline
        return
    }
    if (-not (Test-Path -LiteralPath $python)) {
        $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
        $executable = if ($launcher) { $launcher.Source } else { (Get-Command python.exe -ErrorAction Stop).Source }
        $version = if ($launcher) { '-3.12' } else { $null }
        $options = @()
        if ($version) { $options += $version }
        & $executable @options -B -c $verify
        if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12 x64 before creating .venv. See docs/01.' }
        if ($CheckOnly) {
            & $executable @options -B -X utf8 -m viewer.check
            exit $LASTEXITCODE
        }
        & $executable @options -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment creation failed.' }
    }
    # A double click starts a fresh shell. Prefer the tools installed for this checkout.
    $env:Path = (Split-Path -Parent $python) + ';' + $previousPath
    & $python -B -c $verify
    if ($LASTEXITCODE -ne 0) { throw 'Recreate .venv with Python 3.12 x64. Do not reuse a copied virtual environment.' }
    if ($CheckOnly) {
        & $python -B -X utf8 -m viewer.check
        exit $LASTEXITCODE
    }
    & $python -X utf8 viewer/native/build.py --development --ensure
    if ($LASTEXITCODE -ne 0) { throw 'Native build failed. Run start.ps1 -CheckOnly and see docs/06.' }
    & $python -X utf8 -m viewer.frontend.build --development --ensure
    if ($LASTEXITCODE -ne 0) { throw 'Vue frontend build failed. See the details above.' }
    & $python -X utf8 launch.py
    if ($LASTEXITCODE -ne 0) { throw 'Viewer startup or shutdown failed. See the details above.' }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    if ($KeepWindowOnError) {
        $null = Read-Host 'Press Enter to close this window'
    }
    exit 1
} finally {
    $env:Path = $previousPath
    Pop-Location
}
