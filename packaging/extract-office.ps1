# Called by the bootstrap under its installation lock. Never register the MSI.
param([Parameter(Mandatory=$true)][string]$Work)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\runtime'))
$folder = Get-Item -LiteralPath $Work -Force
if ($folder.Parent.FullName -ne $root -or $folder.Name -cnotmatch '^lo-[a-z0-9_]{8}$' -or
    ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
    (Get-ChildItem -LiteralPath $Work -Force | Select-Object -First 1)) {
    throw 'Unsafe Office staging directory.'
}
$pin = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'public-office.lock.json')) | ConvertFrom-Json
if ($pin.url -cnotmatch '^https://download\.documentfoundation\.org/libreoffice/stable/[0-9.]+/win/x86_64/LibreOffice_[0-9.]+_Win_x86-64\.msi$' -or
    $pin.sha256 -cnotmatch '^[a-f0-9]{64}$' -or $pin.publisher -cne 'The Document Foundation' -or
    $pin.bytes -lt 1 -or $pin.bytes -gt 512MB) {
    throw 'Invalid Office release pin.'
}
$msi = Join-Path $Work 'engine.msi'
$image = Join-Path $Work 'image'
$system = [Environment]::SystemDirectory
Push-Location -LiteralPath $Work
try {
    & (Join-Path $system 'curl.exe') -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --connect-timeout 20 --retry 2 --retry-max-time 120 --max-time 600 --max-filesize $pin.bytes --output engine.msi $pin.url
    if ($LASTEXITCODE -ne 0) { exit 10 }
} finally { Pop-Location }
if ((Get-Item -LiteralPath $msi).Length -ne $pin.bytes -or
    (Get-FileHash -LiteralPath $msi -Algorithm SHA256).Hash -ne $pin.sha256) {
    exit 11
}
$signature = Get-AuthenticodeSignature -LiteralPath $msi
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.GetNameInfo('SimpleName', $false) -cne $pin.publisher) {
    exit 12
}
$process = Start-Process -FilePath (Join-Path $system 'msiexec.exe') -WindowStyle Hidden -Wait -PassThru -ArgumentList @(
    '/a', ('"{0}"' -f $msi), '/qn', '/norestart', ('TARGETDIR="{0}"' -f $image))
if ($process.ExitCode -ne 0) { exit 13 }
