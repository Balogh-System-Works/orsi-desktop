# Compatibility entry point. Use the same install lock, pins and repair
# checks as normal setup, including the offline rendering tests.
$ErrorActionPreference = 'Stop'
$launcher = Join-Path (Split-Path -Parent $PSScriptRoot) 'ORSI.cmd'
& $launcher --verify-bootstrap
if ($LASTEXITCODE -ne 0) { throw 'Desktop and Office runtime verification failed.' }
