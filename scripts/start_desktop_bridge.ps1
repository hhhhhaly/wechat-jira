param(
    [string]$CollectorUrl = "http://127.0.0.1:8000",
    [string]$ClientId = $env:DESKTOP_BRIDGE_CLIENT_ID
)

$ErrorActionPreference = "Stop"
$projectDir = Split-Path -Parent $PSScriptRoot
Set-Location $projectDir

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    throw "未找到 .venv，请先在 Windows 项目目录创建虚拟环境并安装 requirements.txt"
}

if (-not $env:DESKTOP_BRIDGE_TOKEN) {
    throw "请先设置 DESKTOP_BRIDGE_TOKEN，值必须与采集器 .env 一致"
}

$argsList = @("-m", "desktop_bridge", "--url", $CollectorUrl)
if ($ClientId) { $argsList += @("--client-id", $ClientId) }
& ".\.venv\Scripts\python.exe" @argsList
