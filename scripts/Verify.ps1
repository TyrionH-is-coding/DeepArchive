[CmdletBinding()]
param([switch] $Real, [string] $DataRoot)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if ($DataRoot) { $DataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot) }
Push-Location -LiteralPath $repo
try {
    $python = Join-Path $repo '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) { Write-Warning '请先按锁同步依赖。'; exit 3 }
    $parameters = @('-X','utf8','-m','deeparchive.validation')
    if ($Real) { $parameters += '--real' }
    if ($DataRoot) { $parameters += @('--home',$DataRoot) }
    & $python @parameters
    exit $LASTEXITCODE
} catch {
    Write-Warning $_.Exception.Message
    exit 3
} finally {
    Pop-Location
}
