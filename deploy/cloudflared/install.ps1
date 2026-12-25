$ErrorActionPreference = "Stop"
$workspace = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$tools = Join-Path $workspace "tools"
$target = Join-Path $tools "cloudflared.exe"
New-Item -ItemType Directory -Force -Path $tools | Out-Null
Write-Host "Downloading cloudflared from the official Cloudflare release..."
Invoke-WebRequest -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe" -OutFile $target
& $target --version
if ($LASTEXITCODE -ne 0) { throw "cloudflared download verification failed." }
Write-Host "Installed to: $target"
