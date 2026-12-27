[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string] $DataRoot,
    [switch] $Night,
    [int] $MaxMiB,
    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')] [string] $At
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $repo '.venv\Scripts\deeparchive.exe'
if ($DataRoot) { $DataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot) }
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { Write-Warning '请先运行 Setup.ps1'; exit 3 }
if (($Night -or $PSBoundParameters.ContainsKey('MaxMiB')) -and $MaxMiB -le 0) {
    Write-Warning '夜间任务须指定正数预算 -MaxMiB'
    exit 3
}
if (-not $At) { $At = if ($Night) { '01:00' } else { '10:00' } }
$who = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'DeepArchive-' + $(if ($Night) { 'Night-' } else { 'Daily-' }) + $who.User.Value
$tag = 'DeepArchive v1 | ' + $repo
$oldEncoding = [Console]::OutputEncoding
try {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $params = @('doctor','--json')
    if ($DataRoot) { $params += @('--home',$DataRoot) }
    $out = & $exe @params
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $details = $out | ConvertFrom-Json
    if (-not $details.initialized -or $details.home.Contains('"')) { Write-Warning '须先初始化本地资料库'; exit 3 }
    $paramsText = 'run --profile national --home "' + $details.home + '" --scheduled'
    if ($MaxMiB -gt 0) { $paramsText += ' --max-mib ' + $MaxMiB }
    $preview = "$exe $paramsText  Daily $At  StartWhenAvailable  IgnoreNew  WakeToRun=False"
    if ($PSCmdlet.ShouldProcess($name, $preview)) {
        $existing = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
        if ($existing) { Write-Warning '同名任务已存在，请先核对并移除本项目旧任务。'; exit 3 }
        $action = New-ScheduledTaskAction -Execute $exe -Argument $paramsText -WorkingDirectory $repo
        $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.Add([timespan]::Parse($At)))
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([timespan]::Zero)
        $principal = New-ScheduledTaskPrincipal -UserId $who.Name -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $tag
    }
    exit 0
} catch {
    Write-Warning $_.Exception.Message
    exit 3
} finally {
    [Console]::OutputEncoding = $oldEncoding
}
