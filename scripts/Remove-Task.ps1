[CmdletBinding(SupportsShouldProcess = $true)]
param([switch] $Night)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$who = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'DeepArchive-' + $(if ($Night) { 'Night-' } else { 'Daily-' }) + $who.User.Value
try {
    if ($PSCmdlet.ShouldProcess($name, '仅注销当前用户在本项目注册的任务，保留全部资料和设置')) {
        $existing = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
        if (-not $existing) { Write-Output '未找到指定任务'; exit 0 }
        if ($existing.Description -ne ('DeepArchive v1 | ' + $repo) -or
            $existing.Actions.Count -ne 1 -or
            $existing.Actions[0].Execute -ne (Join-Path $repo '.venv\Scripts\deeparchive.exe')) {
            Write-Warning '与本项目登记信息不符，已保留任务。'
            exit 3
        }
        Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
    }
    exit 0
} catch {
    Write-Warning $_.Exception.Message
    exit 3
}
