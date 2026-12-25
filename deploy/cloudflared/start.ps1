param([switch]$SkipServer)

$ErrorActionPreference = "Stop"
$workspace = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$configPath = Join-Path $env:USERPROFILE ".cloudflared\config.yml"
$localCloudflared = Join-Path $workspace "tools\cloudflared.exe"
$cloudflared = if (Test-Path $localCloudflared) { $localCloudflared } else { (Get-Command cloudflared -ErrorAction SilentlyContinue).Source }

if (-not (Test-Path $configPath)) { throw "Config not found. Run setup.ps1 first." }
if (-not $cloudflared) { throw "cloudflared is not installed." }

if (-not $SkipServer) {
  $listener = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue
  if (-not $listener) {
    $app = Join-Path $workspace "FinanceNAV.exe"
    if (Test-Path -LiteralPath $app -PathType Leaf) {
      Start-Process -FilePath $app -ArgumentList "--host 127.0.0.1 --port 8080" -WorkingDirectory $workspace -WindowStyle Hidden
    } else {
      $python = Get-Command python -ErrorAction SilentlyContinue
      if (-not $python) { throw "python is not installed. Start the local server first." }
      Start-Process -FilePath $python.Source -ArgumentList "server.py --host 127.0.0.1 --port 8080" -WorkingDirectory $workspace -WindowStyle Hidden
    }
    $ready = $false
    1..15 | ForEach-Object {
      if (-not $ready) {
        try {
          $response = Invoke-WebRequest -Uri "http://127.0.0.1:8080/api/auth/status" -UseBasicParsing -TimeoutSec 2
          $ready = $response.StatusCode -eq 200
        } catch { Start-Sleep -Seconds 1 }
      }
    }
    if (-not $ready) { throw "Local server did not become ready at http://127.0.0.1:8080." }
  }
}

Write-Host "Starting Cloudflare Tunnel. Press Ctrl+C to stop."
& $cloudflared tunnel --config $configPath run
