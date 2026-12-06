param(
    [int]$Port = 8765,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    Write-Host "未检测到虚拟环境 .venv，正在自动执行初始化..." -ForegroundColor Yellow
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "init_env.ps1")
}

$Url = "http://127.0.0.1:$Port"
Write-Host "====================================================" -ForegroundColor Cyan
Write-Host "  AMZ Watch · 选品监控系统正在启动: $Url" -ForegroundColor Green
Write-Host "  (关闭此黑框窗口即可停止后台监控服务)" -ForegroundColor Gray
Write-Host "====================================================" -ForegroundColor Cyan

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($TargetUrl)
        Start-Sleep -Seconds 2
        Start-Process $TargetUrl
    } -ArgumentList $Url | Out-Null
}

& $PythonExe -m fbm_automation.step1_selection.server
