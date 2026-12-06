param(
    [string]$RemoteUrl = "",
    [switch]$AddToUserPath
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

function Find-Executable {
    param(
        [string]$CommandName,
        [string[]]$FallbackPaths
    )
    $cmd = Get-Command $CommandName -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
        return $cmd.Source
    }
    foreach ($p in $FallbackPaths) {
        if (Test-Path $p) {
            return $p
        }
    }
    return $null
}

$GitExe = Find-Executable -CommandName "git" -FallbackPaths @(
    "C:\Program Files\Git\cmd\git.exe",
    "C:\Program Files (x86)\Git\cmd\git.exe",
    "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe",
    "$env:USERPROFILE\.workbuddy\binaries\PortableGit\versions\1.2.0\cmd\git.exe",
    "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\git\cmd\git.exe"
)

$UvExe = Find-Executable -CommandName "uv" -FallbackPaths @(
    "$env:USERPROFILE\.local\bin\uv.exe",
    "$env:LOCALAPPDATA\uv\uv.exe"
)

if (-not $GitExe) {
    throw "未找到 git.exe，请先安装 Git for Windows。"
}
if (-not $UvExe) {
    throw "未找到 uv.exe，请先安装 uv (Python 包管理器)。"
}

Write-Host "==> [1/5] 工具链检测完成" -ForegroundColor Cyan
Write-Host "    Git : $GitExe"
Write-Host "    uv  : $UvExe"

if ($AddToUserPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $dirsToAdd = @(
        (Split-Path $GitExe -Parent),
        (Split-Path $UvExe -Parent)
    )
    $updated = $false
    foreach ($dir in $dirsToAdd) {
        if (($userPath -split ";") -notcontains $dir) {
            $userPath = if ($userPath) { "$userPath;$dir" } else { $dir }
            $updated = $true
            Write-Host "    已添加到当前用户 PATH: $dir" -ForegroundColor Green
        }
    }
    if ($updated) {
        [Environment]::SetEnvironmentVariable("Path", $userPath, "User")
    }
}

Write-Host "==> [2/5] 初始化本地运行目录与环境变量文件" -ForegroundColor Cyan
$dirs = @("data\db", "data\raw", "data\images", "data\exports", "logs")
foreach ($d in $dirs) {
    $full = Join-Path $ProjectRoot $d
    if (-not (Test-Path $full)) {
        New-Item -ItemType Directory -Path $full -Force | Out-Null
    }
}

$envFile = Join-Path $ProjectRoot ".env"
$envExample = Join-Path $ProjectRoot ".env.example"
if ((-not (Test-Path $envFile)) -and (Test-Path $envExample)) {
    Copy-Item $envExample $envFile
    Write-Host "    已根据 .env.example 生成本地 .env 配置文件" -ForegroundColor Green
} else {
    Write-Host "    本地 .env 已存在，跳过覆盖"
}

Write-Host "==> [3/5] 使用 uv 初始化/同步 Python 3.12 虚拟环境 (.venv)" -ForegroundColor Cyan
& $UvExe sync
if ($LASTEXITCODE -ne 0) {
    throw "uv sync 执行失败，退出码: $LASTEXITCODE"
}

Write-Host "==> [4/5] 初始化本地 Git 仓库与编码配置" -ForegroundColor Cyan
if (-not (Test-Path (Join-Path $ProjectRoot ".git"))) {
    & $GitExe init -b main
    if ($LASTEXITCODE -ne 0) {
        throw "git init 失败"
    }
}
# 避免中文路径在 git status 中显示为八进制转义
& $GitExe config core.quotepath false
& $GitExe config core.autocrlf true

$gitUser = & $GitExe config user.name
$gitEmail = & $GitExe config user.email
Write-Host "    Git 提交身份: $gitUser <$gitEmail>"

Write-Host "==> [5/5] 检查远程 Git 仓库配置" -ForegroundColor Cyan
$remotes = @(& $GitExe remote)
$hasOrigin = $remotes -contains "origin"
if ($RemoteUrl) {
    if ($hasOrigin) {
        & $GitExe remote set-url origin $RemoteUrl
        Write-Host "    已更新远程仓库 origin -> $RemoteUrl" -ForegroundColor Green
    } else {
        & $GitExe remote add origin $RemoteUrl
        Write-Host "    已绑定远程仓库 origin -> $RemoteUrl" -ForegroundColor Green
    }
} elseif ($hasOrigin) {
    $existingOrigin = & $GitExe remote get-url origin
    Write-Host "    当前已绑定 origin: $existingOrigin" -ForegroundColor Green
} else {
    Write-Host "    暂未绑定远程仓库 origin（后续可通过 -RemoteUrl 参数绑定）" -ForegroundColor Yellow
}

Write-Host "`n初始化完成！当前项目已准备就绪。" -ForegroundColor Green
