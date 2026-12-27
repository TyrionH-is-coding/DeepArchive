[CmdletBinding()]
param(
    [string] $DataRoot,
    [ValidateSet('national')] [string] $Profile = 'national',
    [string] $Term,
    [switch] $CatalogOnly,
    [switch] $Offline,
    [switch] $NoOpen,
    [int] $MaxFiles,
    [double] $MaxMiB
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if ($DataRoot) { $DataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot) }
Push-Location -LiteralPath $repo
try {
    $exe = Join-Path $repo '.venv\Scripts\deeparchive.exe'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        & (Join-Path $PSScriptRoot 'Setup.ps1') -DataRoot $DataRoot -Offline:$Offline
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    $parameters = @('run','--profile',$Profile)
    if ($DataRoot) { $parameters += @('--home',$DataRoot) }
    if ($Term) { $parameters += @('--term',$Term) }
    if ($CatalogOnly) { $parameters += '--catalog-only' }
    if ($Offline) { $parameters += '--offline' }
    if (-not $NoOpen) { $parameters += '--open' }
    if ($PSBoundParameters.ContainsKey('MaxFiles')) { $parameters += @('--max-files',$MaxFiles) }
    if ($PSBoundParameters.ContainsKey('MaxMiB')) {
        $parameters += @('--max-mib',$MaxMiB.ToString([Globalization.CultureInfo]::InvariantCulture))
    }
    & $exe @parameters
    exit $LASTEXITCODE
} catch {
    Write-Warning $_.Exception.Message
    exit 3
} finally {
    Pop-Location
}
