# Windows PowerShell owns maintenance. No Python or Git handle survives into setup.
param(
    [Parameter(Mandatory)][int]$DesktopId,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$Previous,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$Target
)

$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$record = Join-Path $root '.git\orsi-update'
$python = Join-Path $root 'runtime\python\python.exe'
$gate = $null
$setup = $null

function Save-Stage([string]$Stage) {
    $temp = $record + '.' + [IO.Path]::GetRandomFileName()
    try {
        [IO.File]::WriteAllText($temp, "$Previous $Target $Stage", [Text.Encoding]::ASCII)
        [IO.File]::Replace($temp, $record, [NullString]::Value)
    } finally {
        if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
    }
}

function Enter-Exclusive([string]$Name) {
    $path = Join-Path $root $Name
    if ([IO.File]::Exists($path) -and ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Unexpected link.'
    }
    return [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'None')
}

$recovery = 'Wait for other setup or desktop processes to finish. Reopen ORSI.cmd and check again.'
try {
    Set-Location -LiteralPath $root
    $gate = Enter-Exclusive '.git\orsi-update.lock'
    if ([IO.File]::ReadAllText($record).Trim() -cne "$Previous $Target approved") { throw 'Approval changed.' }
    Write-Host 'O.R.S.I. is closing. Keep this window open...'
    $desktop = Get-Process -Id $DesktopId -ErrorAction SilentlyContinue
    if ($desktop -and -not $desktop.WaitForExit(60000)) { throw 'The desktop is still running.' }

    $setup = Enter-Exclusive 'runtime\.bootstrap\install.lock'
    if (Test-Path -LiteralPath 'state\desktop_instance_v1.lock') { throw 'Desktop reopened.' }
    Save-Stage 'closed'
    $recovery = 'Close programs using this folder. Check Git status for incomplete changes before reopening ORSI.cmd and checking again.'
    Write-Host 'Checking the approved GitHub revision and updating application files...'
    & $python -I -B -m app.runtime.desktop_update apply $Previous $Target
    if ($LASTEXITCODE -ne 0) { throw 'Update stopped.' }
    Save-Stage 'updated'
    $setup.Dispose()
    $setup = $null

    $recovery = 'Check disk space and connectivity. Close other programs using the runtime, then reopen ORSI.cmd to retry setup. See runtime\.bootstrap\install.log.'
    Write-Host 'Verifying the application runtime...'
    & .\ORSI.cmd --verify-bootstrap
    if ($LASTEXITCODE -ne 0) { throw 'Setup failed.' }
    & $python -I -B -m app.runtime.desktop_update verify $Previous $Target
    if ($LASTEXITCODE -ne 0) { throw 'Verification failed.' }
    Save-Stage 'verified'
    $gate.Dispose()
    $gate = $null

    $recovery = 'The runtime was verified. Reopen ORSI.cmd from this folder to retry startup.'
    Write-Host 'Restarting O.R.S.I...'
    & .\ORSI.cmd
    if ($LASTEXITCODE -ne 0) { throw 'Startup failed.' }
    Save-Stage 'launched'
} catch {
    if ($setup) { $setup.Dispose(); $setup = $null }
    if ($gate) { $gate.Dispose(); $gate = $null }
    Write-Host "O.R.S.I. update stopped. $recovery"
    Write-Host 'Keep local files and profiles intact. See docs\getting-started.md for recovery.'
    if (-not [Console]::IsInputRedirected) { [void](Read-Host 'Press Enter to close') }
    exit 1
} finally {
    if ($setup) { $setup.Dispose() }
    if ($gate) { $gate.Dispose() }
}
