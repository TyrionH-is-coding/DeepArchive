[CmdletBinding()]
param([string] $History, [int] $MaxMiB = 5)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $repo
try {
    $exe = Join-Path $repo '.venv\Scripts\deeparchive.exe'
    if (-not (Test-Path -LiteralPath $exe)) { Write-Warning '请先按锁同步依赖。'; exit 3 }
    $parameters = @('git-check','--max-mib',$MaxMiB)
    if ($History) { $parameters += @('--history',$History) }
    & $exe @parameters
    exit $LASTEXITCODE
} catch {
    Write-Warning $_.Exception.Message
    exit 3
} finally {
    Pop-Location
}
