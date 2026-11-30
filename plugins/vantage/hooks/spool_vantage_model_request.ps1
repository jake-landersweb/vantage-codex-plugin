$ErrorActionPreference = 'Stop'
$spool = Join-Path (Split-Path -Parent $PSScriptRoot) 'model-requests'
$id = [Guid]::NewGuid().ToString('N')
$pending = Join-Path $spool "pending.$id"

try {
    [IO.Directory]::CreateDirectory($spool) | Out-Null
    $stream = [IO.File]::Open($pending, [IO.FileMode]::CreateNew)
    try {
        [Console]::OpenStandardInput().CopyTo($stream)
    } finally {
        $stream.Dispose()
    }
    [IO.File]::Move($pending, (Join-Path $spool "request.$id"))
} catch {
    Remove-Item -LiteralPath $pending -ErrorAction SilentlyContinue
}
