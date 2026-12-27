[CmdletBinding()]
param([string] $DataRoot, [switch] $Offline)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if ($DataRoot) { $DataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot) }
Push-Location -LiteralPath $repo
try {
    $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $uv) {
        Write-Warning '未找到 uv。请先安装 Git 和 uv，然后重新打开终端。可使用 winget install --id astral-sh.uv -e'
        exit 3
    }
    $sync = @('sync','--locked','--python','3.12')
    if ($Offline) { $sync += @('--offline','--no-python-downloads') }
    & $uv.Source @sync
    if ($LASTEXITCODE -ne 0) { Write-Warning '依赖同步失败。离线安装需本机已有 Python 3.12 和完整的 uv 缓存。'; exit 3 }
    $exe = Join-Path $repo '.venv\Scripts\deeparchive.exe'
    $common = @()
    if ($DataRoot) { $common += @('--home', $DataRoot) }
    if ($Offline) { $common += '--offline' }
    & $exe doctor @common
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $exe init @common
    exit $LASTEXITCODE
} catch {
    Write-Warning $_.Exception.Message
    exit 3
} finally {
    Pop-Location
}
