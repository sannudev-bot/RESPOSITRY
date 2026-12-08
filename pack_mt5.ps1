<#
.SYNOPSIS
    Collects MT5 binaries, servers.dat, EAs (.ex5), and presets into mt5_files.zip
    (and mt5_stage/ folder) without including sensitive accounts.dat.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Stage = Join-Path $Root "mt5_stage"
$ZipPath = Join-Path $Root "mt5_files.zip"

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }

New-Item -ItemType Directory -Path (Join-Path $Stage "Config") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $Stage "MQL5\Experts") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $Stage "MQL5\Presets") -Force | Out-Null

function Test-ReadablePath {
    param([string]$Path)
    try { return (Test-Path -Path $Path -ErrorAction Stop) } catch { return $false }
}

function Copy-FirstFound {
    param([string[]]$Candidates, [string]$Dest, [string]$Label)
    foreach ($p in $Candidates) {
        try {
            if ($p -and (Test-Path -Path $p -ErrorAction Stop)) {
                Copy-Item -Path $p -Destination $Dest -Force
                $mb = [math]::Round((Get-Item $Dest).Length / 1MB, 2)
                Write-Host "[OK] $Label <- $p ($mb MB)" -ForegroundColor Green
                return $true
            }
        } catch {}
    }
    Write-Host "[MISSING] $Label not found or inaccessible." -ForegroundColor Yellow
    return $false
}

# 1. terminal64.exe
$termCandidates = @()
foreach ($pf in @("C:\Program Files", "C:\Program Files (x86)")) {
    if (Test-ReadablePath $pf) {
        $termCandidates += Get-ChildItem -Path $pf -Filter "terminal64.exe" -Recurse -Depth 2 -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty FullName
    }
}
$null = Copy-FirstFound -Candidates $termCandidates -Dest (Join-Path $Stage "terminal64.exe") -Label "terminal64.exe"

# 2. Config\servers.dat + MQL5\Experts\*.ex5 from MetaQuotes Data Folders
$mqRoot = Join-Path $env:APPDATA "MetaQuotes\Terminal"
$srvCandidates = @()
$s7Candidates = @((Join-Path $Root "SPX500_Shadow7_EA.ex5"))
$b1Candidates = @((Join-Path $Root "SPX500_Bridge_EA.ex5"))

if (Test-ReadablePath $mqRoot) {
    $dirs = Get-ChildItem -Path $mqRoot -Directory -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending
    foreach ($d in $dirs) {
        $srv = Join-Path $d.FullName "Config\servers.dat"
        if (Test-ReadablePath $srv) { $srvCandidates += $srv }
        $s7 = Join-Path $d.FullName "MQL5\Experts\SPX500_Shadow7_EA.ex5"
        if (Test-ReadablePath $s7) { $s7Candidates += $s7 }
        $b1 = Join-Path $d.FullName "MQL5\Experts\SPX500_Bridge_EA.ex5"
        if (Test-ReadablePath $b1) { $b1Candidates += $b1 }
    }
}

$null = Copy-FirstFound -Candidates $srvCandidates -Dest (Join-Path $Stage "Config\servers.dat") -Label "Config\servers.dat"
$null = Copy-FirstFound -Candidates $b1Candidates -Dest (Join-Path $Stage "MQL5\Experts\SPX500_Bridge_EA.ex5") -Label "SPX500_Bridge_EA.ex5"
$null = Copy-FirstFound -Candidates $s7Candidates -Dest (Join-Path $Stage "MQL5\Experts\SPX500_Shadow7_EA.ex5") -Label "SPX500_Shadow7_EA.ex5"

# 3. Preset (.set)
$setCandidates = @(
    (Join-Path $Root "spx500.set"),
    (Join-Path $Root "sdcsdc.set")
)
$null = Copy-FirstFound -Candidates $setCandidates -Dest (Join-Path $Stage "MQL5\Presets\spx500.set") -Label "MQL5\Presets\spx500.set"

# Create mt5_files.zip (never includes accounts.dat or .env)
$ProgressPreference = "SilentlyContinue"
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $Stage,
    $ZipPath,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $false
)
$zipMb = [math]::Round((Get-Item $ZipPath).Length / 1MB, 2)
Write-Host ""
Write-Host "Created: $ZipPath ($zipMb MB)" -ForegroundColor Cyan
if ($zipMb -gt 95) {
    Write-Host "[NOTE] File > 95 MB — upload via WinSCP/scp instead of GitHub (100 MB file limit)." -ForegroundColor Yellow
}
Write-Host "VPS upload: scp mt5_files.zip root@YOUR_VPS_IP:/opt/mt5/"
Write-Host "VPS unzip : apt install -y unzip && cd /opt/mt5 && unzip -o mt5_files.zip"
