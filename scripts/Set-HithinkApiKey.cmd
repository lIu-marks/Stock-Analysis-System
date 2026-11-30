@echo off
setlocal DisableDelayedExpansion
set "HITHINK_SETUP_SCRIPT=%~f0"
powershell.exe -NoLogo -NoProfile -Command "$ErrorActionPreference = 'Stop'; $content = Get-Content -LiteralPath $env:HITHINK_SETUP_SCRIPT -Encoding UTF8 -Raw; $parts = $content -split '(?m)^# POWERSHELL\r?$', 2; & ([scriptblock]::Create($parts[1]))"
set "result=%errorlevel%"
echo.
pause
exit /b %result%

# POWERSHELL
$secureKey = Read-Host '请输入同花顺 API Key' -AsSecureString
$key = [System.Net.NetworkCredential]::new('', $secureKey).Password
if ([string]::IsNullOrWhiteSpace($key)) {
    throw 'API Key 不能为空。'
}

[Environment]::SetEnvironmentVariable('HITHINK_FINANCE_API_KEY', $key, 'User')
$env:HITHINK_FINANCE_API_KEY = $key
Remove-Variable key, secureKey
Write-Host 'API Key 已保存。请在新打开的终端运行鉴权检查。'
