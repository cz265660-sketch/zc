param(
    [Parameter(Position = 0)]
    [string]$Message = "",
    [string]$Branch = "main",
    [string]$RemoteUrl = "",
    [switch]$CommitOnly
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

function Find-GitExecutable {
    $cmd = Get-Command "git" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $fallbacks = @(
        "C:\Program Files\Git\cmd\git.exe",
        "C:\Program Files (x86)\Git\cmd\git.exe",
        "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe",
        "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\git\cmd\git.exe",
        "$env:USERPROFILE\.workbuddy\binaries\PortableGit\versions\1.2.0\cmd\git.exe"
    )
    foreach ($p in $fallbacks) {
        if (Test-Path $p) { return $p }
    }
    throw "未找到 git.exe，请先检查 Git 安装状态。"
}

$GitExe = Find-GitExecutable

if (-not (Test-Path (Join-Path $ProjectRoot ".git"))) {
    throw "当前目录尚未初始化 Git 仓库，请先运行 .\scripts\init_env.ps1"
}

if ($RemoteUrl) {
    $remotes = @(& $GitExe remote)
    if ($remotes -contains "origin") {
        & $GitExe remote set-url origin $RemoteUrl
    } else {
        & $GitExe remote add origin $RemoteUrl
    }
    Write-Host "==> 已设置远程仓库 origin -> $RemoteUrl" -ForegroundColor Green
}

Write-Host "==> 检查工作区变更并暂存文件 (git add -A)..." -ForegroundColor Cyan
& $GitExe add -A
if ($LASTEXITCODE -ne 0) {
    throw "git add 失败"
}

# 安全拦截：防止误把 .env 提交进版本库
$stagedFiles = & $GitExe diff --cached --name-only
if ($stagedFiles -contains ".env") {
    & $GitExe reset HEAD .env | Out-Null
    throw "安全拦截：检测到敏感文件 .env 被暂存，已自动取消暂存，请检查 .gitignore！"
}

$statusOutput = & $GitExe status --porcelain
if ($statusOutput) {
    if ([string]::IsNullOrWhiteSpace($Message)) {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        $Message = "chore: sync workspace ($timestamp)"
    }
    Write-Host "==> 执行本地提交 (Commit): $Message" -ForegroundColor Cyan
    & $GitExe commit -m $Message
    if ($LASTEXITCODE -ne 0) {
        throw "git commit 失败，退出码: $LASTEXITCODE"
    }
    Write-Host "    本地 Commit 成功！" -ForegroundColor Green
} else {
    Write-Host "==> 当前工作区无新增变更需要 Commit。" -ForegroundColor Yellow
}

if ($CommitOnly) {
    Write-Host "==> 已指定 -CommitOnly，跳过远程推送。" -ForegroundColor Green
    exit 0
}

$remotes = @(& $GitExe remote)
if (-not ($remotes -contains "origin")) {
    Write-Host "`n[提示] 本地 Commit 已完成，但尚未配置远程 Git 仓库地址 (origin)。" -ForegroundColor Yellow
    Write-Host "首次推送请执行：" -ForegroundColor Yellow
    Write-Host "  powershell -ExecutionPolicy Bypass -File .\scripts\git_sync.ps1 -RemoteUrl `"<你的远程仓库URL>`"" -ForegroundColor White
    exit 0
}
$originUrl = & $GitExe remote get-url origin

Write-Host "==> 正在推送到远程仓库 ($originUrl -> $Branch)..." -ForegroundColor Cyan
& $GitExe push -u origin $Branch
if ($LASTEXITCODE -ne 0) {
    throw "git push 推送失败，请检查远程仓库权限或网络连接。"
}

Write-Host "==> Git Commit & Push 全部完成！" -ForegroundColor Green
