@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
set "STOCK_SETUP_FILE=%~f0"
set "STOCK_SETUP_SKIP_REMOTE="
if /i "%~1"=="-SkipRemoteCheck" set "STOCK_SETUP_SKIP_REMOTE=1"
set "STOCK_SETUP_KEY_ONLY="
if /i "%~1"=="-SetApiKey" set "STOCK_SETUP_KEY_ONLY=1"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; $content = Get-Content -LiteralPath $env:STOCK_SETUP_FILE -Encoding UTF8 -Raw; $parts = $content -split '(?m)^# POWERSHELL\r?$', 2; if ($parts.Count -ne 2) { throw '找不到内嵌的安装脚本。' }; & ([scriptblock]::Create($parts[1]))"
set "result=%errorlevel%"
echo.
if not "%result%"=="0" goto setup_failed
if defined STOCK_SETUP_KEY_ONLY goto key_complete
echo ============================================================
echo [成功] 环境配置完成。
goto setup_done
:key_complete
echo ============================================================
echo [成功] API Key 配置完成。
goto setup_done
:setup_failed
echo ============================================================
echo [失败] 脚本执行失败，退出码 %result%。
:setup_done
if "%~1"=="" cmd.exe /d /k "@echo off"
exit /b %result%

# POWERSHELL
$SkipRemoteCheck = $env:STOCK_SETUP_SKIP_REMOTE -eq '1'

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $env:STOCK_SETUP_FILE)
$commit = '130b1e6b983864d8fea358ceb1a9019280937ad7'
$sdkParent = Join-Path $root '.sdk-source'
$sdkName = "Financial-API-$commit"
$sdk = Join-Path $sdkParent $sdkName
$sdkPython = Join-Path $sdk 'python'
$venv = Join-Path $root '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
$db = Join-Path $root 'data\market.duckdb'
$versionCheck = 'import sys; sys.exit(not (sys.version_info >= (3, 11) and sys.maxsize > 2**32))'

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments, [string]$Step)

    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Step 失败，退出码 $LASTEXITCODE。"
    }
}

function Find-Python {
    $ErrorActionPreference = 'Continue'
    $candidates = @(foreach ($command in (Get-Command 'python.exe' -All -CommandType Application -ErrorAction SilentlyContinue)) {
        if ($command.Source -notlike '*\Microsoft\WindowsApps\python.exe') {
            $command.Source
        }
    })
    foreach ($launcher in (Get-Command 'py.exe', 'pymanager.exe' -All -CommandType Application -ErrorAction SilentlyContinue)) {
        $candidates += @(& $launcher.Source -0p 2>$null | ForEach-Object {
            if ($_ -match '(?<path>[A-Z]:\\.*?python\.exe)\s*$') {
                $Matches.path
            }
        })
    }
    $localInstalls = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    $candidates += @(Get-ChildItem -LiteralPath $localInstalls -Directory -ErrorAction SilentlyContinue |
        ForEach-Object { Join-Path $_.FullName 'python.exe' })
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (Test-Python $candidate) {
            return $candidate
        }
    }
}

function Find-PythonManager {
    $manager = Get-Command 'pymanager.exe' -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($manager) {
        return $manager.Source
    }
    $aliases = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    foreach ($directory in @('', 'PythonSoftwareFoundation.PythonManager_qbz5n2kfra8p0',
            'PythonSoftwareFoundation.PythonManager_3847v3x7pw1km')) {
        $candidate = Join-Path (Join-Path $aliases $directory) 'pymanager.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
}

function Test-Python {
    param([string]$Executable)

    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        return $false
    }
    $ErrorActionPreference = 'Continue'
    & $Executable -B -c $versionCheck 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Write-SetupSection {
    param([string]$Title)

    Write-Host ''
    Write-Host "── $Title ──" -ForegroundColor Cyan
}

function Read-HiThinkApiKey {
    $existing = $env:HITHINK_FINANCE_API_KEY
    if ([string]::IsNullOrWhiteSpace($existing)) {
        $existing = [Environment]::GetEnvironmentVariable('HITHINK_FINANCE_API_KEY', 'User')
    }
    if ([string]::IsNullOrWhiteSpace($existing)) {
        Write-Host '  KEY状态：API KEY 未配置'
        Write-Host '  跳过配置：直接按 Enter'
        $prompt = '  请输入 Key（留空跳过）'
    } else {
        Write-Host '  KEY状态：API KEY 已配置'
        $prompt = '  请输入新 Key（留空回车不修改key）'
    }
    Write-Host '  获取新 Key：https://fuyao.aicubes.cn/admin/'
    Write-Host ''
    $secureKey = Read-Host $prompt -AsSecureString
    if ($null -eq $secureKey -or $secureKey.Length -eq 0) {
        return $existing
    }
    try {
        $newKey = [System.Net.NetworkCredential]::new('', $secureKey).Password
        if ([string]::IsNullOrWhiteSpace($newKey)) {
            return $existing
        }
        [Environment]::SetEnvironmentVariable('HITHINK_FINANCE_API_KEY', $newKey, 'User')
        Write-Host '  同花顺 API Key 已保存到当前 Windows 用户环境。'
        return $newKey
    } finally {
        $secureKey.Dispose()
    }
}

if ($env:STOCK_SETUP_KEY_ONLY -eq '1') {
    Write-SetupSection '同花顺 API Key'
    $key = Read-HiThinkApiKey
    if ([string]::IsNullOrWhiteSpace($key)) {
        throw '未输入 API Key。'
    }
    Write-Host '  同花顺 API Key 配置完成。'
    return
}

Push-Location -LiteralPath $root
try {
    Write-SetupSection 'Python 环境'
    $existingVenv = Test-Path -LiteralPath $venv
    if ($existingVenv -and -not (Test-Path -LiteralPath $venv -PathType Container)) {
        throw "虚拟环境路径被文件占用：$venv"
    }
    if (-not (Test-Python $python)) {
        $base = Find-Python
        if (-not $base) {
            $manager = Find-PythonManager
            if (-not $manager) {
                $winget = Get-Command 'winget.exe' -CommandType Application -ErrorAction SilentlyContinue
                if (-not $winget) {
                    throw '请安装 Python 安装管理器或 Windows 程序包管理器（winget），然后重试。'
                }
                Write-Host '  正在安装官方 Python 安装管理器……'
                $installArgs = @('install', '--id', '9NQ7512CXL7T', '--exact', '--source', 'msstore',
                    '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
                Invoke-Checked $winget.Source $installArgs '安装 Python 安装管理器'
                $manager = Find-PythonManager
                if (-not $manager) {
                    throw '安装后未找到 Python 安装管理器。请重新打开脚本。'
                }
            }

            Write-Host '  未找到符合要求的 Python，正在为当前用户安装最新稳定版 Python 3……'
            Invoke-Checked $manager @('install', '--update', '3') '安装最新稳定版 Python'
            $base = Invoke-Checked $manager @('list', '--one', '--only-managed', '--format=exe', '3') '查找已安装的 Python'
            if (-not (Test-Python $base)) {
                throw '已安装的 Python 不满足项目要求（64 位 Python 3.11 或更高版本）。'
            }
        } else {
            Write-Host "  正在使用已有的 Python：$base"
        }
        if ($existingVenv) {
            $backup = Join-Path $root ('.venv.backup-' + [guid]::NewGuid().ToString('N'))
            Move-Item -LiteralPath $venv -Destination $backup
            Write-Host "  旧虚拟环境已备份至：$backup"
        }
        Invoke-Checked $base @('-m', 'venv', $venv) '创建 .venv 虚拟环境'
    } else {
        Write-Host "  复用现有虚拟环境：$venv"
    }

    Write-SetupSection '项目依赖'
    if (-not (Test-Path -LiteralPath $sdk)) {
        Write-Host "  正在下载固定版本的同花顺 SDK（$commit）……"
        $null = New-Item -ItemType Directory -Path $sdkParent -Force
        $staging = Join-Path $sdkParent ([guid]::NewGuid().ToString())
        $null = New-Item -ItemType Directory -Path $staging
        $archive = Join-Path $staging 'sdk.zip'
        $uri = "https://github.com/Hithink-Tech-Org/Financial-API/archive/$commit.zip"
        Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $archive -TimeoutSec 120
        Expand-Archive -LiteralPath $archive -DestinationPath $staging
        Move-Item -LiteralPath (Join-Path $staging $sdkName) -Destination $sdk
        Remove-Item -LiteralPath $archive
        Remove-Item -LiteralPath $staging
    }

    $manifest = Join-Path $sdkPython 'pyproject.toml'
    $client = Join-Path $sdkPython 'toolkit\fuyao\scripts\fuyao_client.py'
    if (-not (Test-Path -LiteralPath $manifest -PathType Leaf) -or
        -not (Test-Path -LiteralPath $client -PathType Leaf)) {
        throw "固定版本的同花顺 SDK 不完整，请移走该目录后重试：$sdk"
    }

    Write-Host '  正在安装项目和 SDK 依赖……'
    & $python -B -m pip --version 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Invoke-Checked $python @('-m', 'ensurepip', '--upgrade') '在虚拟环境中安装 pip'
    }
    # pip builds local SDK packages in place. Stage only package sources so
    # old build or egg-info directories cannot affect a repeated setup.
    $tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
    $build = New-Item -ItemType Directory -Path (Join-Path $tempRoot ('stock-sdk-build-' + [guid]::NewGuid().ToString('N')))
    try {
        foreach ($entry in @('pyproject.toml', 'README.md', 'marketdb')) {
            Copy-Item -LiteralPath (Join-Path $sdkPython $entry) -Destination $build.FullName -Recurse
        }
        # Normalize the pinned SDK's license metadata in the build copy only.
        $buildManifest = Join-Path $build.FullName 'pyproject.toml'
        $manifestText = [IO.File]::ReadAllText($buildManifest)
        $legacyLicense = '(?m)^license[ \t]*=[ \t]*\{[ \t]*text[ \t]*=[ \t]*"Proprietary"[ \t]*\}[ \t]*(?=\r?$)'
        if ($manifestText -match $legacyLicense) {
            $manifestText = $manifestText -replace $legacyLicense, 'license = "LicenseRef-Proprietary"'
            $manifestText = $manifestText.Replace('"setuptools>=68"', '"setuptools>=77"')
            [IO.File]::WriteAllText($buildManifest, $manifestText)
        }

        $previousPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $pipOutput = & $python -m pip install --quiet --disable-pip-version-check -e $root $build.FullName 2>&1
            $pipExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        if ($pipExit -ne 0) {
            $pipOutput | ForEach-Object { Write-Host $_ }
            throw "安装依赖失败，退出码 $pipExit。"
        }
        if ($pipOutput -match 'project\.license.*TOML table is deprecated') {
            Write-Host '  [提示] SDK 使用旧版许可证声明格式，本次安装已通过。'
        } elseif ($pipOutput) {
            $pipOutput | ForEach-Object { Write-Host $_ }
        }
    } finally {
        if ($build.Parent.FullName -eq $tempRoot -and
            $build.Name -match '^stock-sdk-build-[0-9a-f]{32}$') {
            Remove-Item -LiteralPath $build.FullName -Recurse -Force
        }
    }
    Write-Host '  [通过] 项目和 SDK 依赖安装'
    Write-Host '  正在检查 Python 包依赖……'
    Invoke-Checked $python @('-m', 'pip', 'check') '检查依赖' | Out-Null
    Write-Host '  [通过] Python 包依赖检查'
    $sdkCheck = 'from stock_analysis.providers.hithink import HiThinkProvider; HiThinkProvider().sdk_status()'
    Invoke-Checked $python @('-B', '-c', $sdkCheck) '加载固定版本的同花顺 SDK'
    if (-not (Test-Path -LiteralPath $db)) {
        Invoke-Checked $python @('-B', '-m', 'stock_analysis', '--db', $db, 'init') '初始化 DuckDB'
    }

    if ($SkipRemoteCheck) {
        Write-Host '  本地配置已完成，已跳过远程鉴权。'
        return
    }

    Write-SetupSection '同花顺 API Key'
    $key = Read-HiThinkApiKey
    if ([string]::IsNullOrWhiteSpace($key)) {
        Write-Host '  本地配置已完成。未提供 API Key，已跳过远程鉴权。'
        return
    }

    $previousKey = $env:HITHINK_FINANCE_API_KEY
    try {
        $env:HITHINK_FINANCE_API_KEY = $key
        Write-SetupSection '运行检查'
        $doctorOutput = & $python -B -m stock_analysis --db ':memory:' doctor
        $doctorExit = $LASTEXITCODE
        $checks = ($doctorOutput -join [Environment]::NewLine) | ConvertFrom-Json
        $results = @(
            @{ Label = 'Python'; Check = $checks.python; Detail = $checks.python.version }
            @{ Label = 'DuckDB（内存）'; Check = $checks.database; Detail = $checks.database.version }
            @{ Label = '同花顺 SDK'; Check = $checks.sdk; Detail = $checks.sdk.version }
            @{ Label = 'API 鉴权'; Check = $checks.authentication; Detail = '' }
        )
        foreach ($entry in $results) {
            $status = if ($entry.Check.ok) { '[通过]' } else { '[失败]' }
            $detail = if ($entry.Check.ok) { $entry.Detail } else { $entry.Check.error }
            $color = if ($entry.Check.ok) { 'Green' } else { 'Red' }
            $suffix = if ([string]::IsNullOrWhiteSpace($detail)) { '' } else { "  $detail" }
            Write-Host "  $status " -ForegroundColor $color -NoNewline
            Write-Host "$($entry.Label)$suffix"
        }
        if ($doctorExit -ne 0) {
            throw "运行环境或鉴权检查失败，退出码 $doctorExit。"
        }
    } finally {
        $env:HITHINK_FINANCE_API_KEY = $previousKey
    }
    Write-Host '  本地配置和远程鉴权检查已完成。'
} finally {
    Pop-Location
}
