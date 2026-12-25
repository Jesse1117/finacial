param(
  [Parameter(Mandatory = $true)]
  [string]$Hostname,
  [string]$TunnelName = "finance-radar"
)

$ErrorActionPreference = "Stop"
$configDir = Join-Path $env:USERPROFILE ".cloudflared"
$configPath = Join-Path $configDir "config.yml"
$certPath = Join-Path $configDir "cert.pem"
$localCloudflared = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "tools\cloudflared.exe"
$cloudflared = if (Test-Path $localCloudflared) { $localCloudflared } else { (Get-Command cloudflared -ErrorAction SilentlyContinue).Source }

if (-not $cloudflared) { throw "cloudflared is not installed. Run install.ps1 first." }

New-Item -ItemType Directory -Force -Path $configDir | Out-Null
if (-not (Test-Path $certPath)) {
  Write-Host "A browser will open. Sign in to Cloudflare and authorize this account."
  & $cloudflared tunnel login
  if ($LASTEXITCODE -ne 0) { throw "Cloudflare login was not completed." }
} else {
  Write-Host "Cloudflare authorization already exists; reusing $certPath"
}

$existing = @((& $cloudflared tunnel list --output json) | ConvertFrom-Json)
$tunnels = if ($existing.tunnels) { @($existing.tunnels) } else { $existing }
$tunnel = @($tunnels | Where-Object { $_.name -eq $TunnelName }) | Select-Object -First 1
if (-not $tunnel) {
  & $cloudflared tunnel create $TunnelName
  if ($LASTEXITCODE -ne 0) { throw "Tunnel creation failed." }
  $existing = @((& $cloudflared tunnel list --output json) | ConvertFrom-Json)
  $tunnels = if ($existing.tunnels) { @($existing.tunnels) } else { $existing }
  $tunnel = @($tunnels | Where-Object { $_.name -eq $TunnelName }) | Select-Object -First 1
}
if (-not $tunnel) { throw "Could not read the new Tunnel id." }

$tunnelId = $tunnel.id
$credentials = Join-Path $configDir "$tunnelId.json"
if (-not (Test-Path $credentials)) { throw "Tunnel credentials not found: $credentials" }

$previousHost = if (Test-Path $configPath) {
  Select-String -LiteralPath $configPath -Pattern "^  - hostname: (.+)$" |
    Select-Object -First 1 -ExpandProperty Matches | ForEach-Object { $_.Groups[1].Value }
}

$config = @"
tunnel: $tunnelId
credentials-file: $($credentials.Replace('\', '\\'))

ingress:
  - hostname: $Hostname
    service: http://127.0.0.1:8080
  - service: http_status:404
"@
Set-Content -LiteralPath $configPath -Value $config -Encoding UTF8

if ($previousHost -ne $Hostname) {
  & $cloudflared tunnel route dns $tunnelId $Hostname
  if ($LASTEXITCODE -ne 0) { throw "DNS route creation failed." }
} else {
  Write-Host "DNS route already configured for $Hostname"
}

Write-Host "Tunnel configured: $Hostname -> http://127.0.0.1:8080"
Write-Host "Next: .\deploy\cloudflared\start.ps1"
