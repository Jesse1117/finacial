param([string]$Python = "python", [string]$OutputDirectory)

$ErrorActionPreference = "Stop"
$workspace = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$destination = if ($OutputDirectory) { [IO.Path]::GetFullPath($OutputDirectory) } else { $workspace }
$executable = Join-Path $destination "FinanceNAV.exe"
$running = Get-Process -Name FinanceNAV -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $executable }
if ($running) { throw "Stop FinanceNAV.exe before rebuilding it." }

$stdlib = & $Python -c "import sysconfig; print(sysconfig.get_path('stdlib'))"
if ($LASTEXITCODE -ne 0) { throw "Could not locate the Python standard library." }
$bundleData = @('--add-data', "$(Join-Path $workspace 'web');web")
# This Python distribution loads the companion file from beside its ssl module.
$rejectedCAs = Join-Path $stdlib "codex-rejected-cas.pem"
if (Test-Path -LiteralPath $rejectedCAs -PathType Leaf) {
    $bundleData += '--add-data', "$rejectedCAs;."
}

$buildPath = Join-Path ([IO.Path]::GetTempPath()) ("finance-nav-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $buildPath | Out-Null
try {
    & $Python -m PyInstaller --onedir --windowed --name FinanceNAV --contents-directory FinanceNAV.runtime `
        --distpath $buildPath --workpath (Join-Path $buildPath "work") --specpath $buildPath `
        --paths $workspace --hidden-import pystray._win32 @bundleData `
        (Join-Path $PSScriptRoot "finance_app.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

    $package = Join-Path $buildPath "FinanceNAV"
    New-Item -ItemType Directory -Path $destination -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $package "FinanceNAV.runtime") -Destination $destination -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $package "FinanceNAV.exe") -Destination $executable -Force
    Write-Host "Built $executable"
} finally {
    $resolvedBuild = (Resolve-Path -LiteralPath $buildPath).ProviderPath
    $tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).ProviderPath.TrimEnd('\')
    if ($resolvedBuild -eq $buildPath -and (Split-Path -Parent $resolvedBuild) -eq $tempRoot) {
        Remove-Item -LiteralPath $resolvedBuild -Recurse -Force
    }
}
