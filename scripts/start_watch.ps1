param(
    [int]$Port = 8765,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$env:NO_PROXY = "127.0.0.1,localhost"
$env:no_proxy = "127.0.0.1,localhost"

# 若目标端口已有旧实例残留，先自动清理释放端口
$existingConns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($existingConns) {
    foreach ($c in $existingConns) {
        if ($c.OwningProcess -and $c.OwningProcess -gt 4) {
            Write-Host "检测到端口 $Port 存在旧进程 (PID: $($c.OwningProcess))，正在重启替换..." -ForegroundColor Yellow
            Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 600
}

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    Write-Host "未检测到虚拟环境 .venv，正在自动执行初始化..." -ForegroundColor Yellow
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "init_env.ps1")
}

$Url = "http://127.0.0.1:$Port"
Write-Host "====================================================" -ForegroundColor Cyan
Write-Host "  AMZ Watch · 选品监控系统已启动: $Url" -ForegroundColor Green
Write-Host "  (已自动关闭控制台快速编辑防卡死模式，关闭窗口即停止)" -ForegroundColor Gray
Write-Host "====================================================" -ForegroundColor Cyan

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($TargetUrl)
        Start-Sleep -Seconds 2
        Start-Process $TargetUrl
    } -ArgumentList $Url | Out-Null
}

& $PythonExe -m fbm_automation.step1_selection.server
