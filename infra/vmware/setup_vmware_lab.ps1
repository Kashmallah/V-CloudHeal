<#
.SYNOPSIS
  Interactive VMware Workstation Pro Setup Helper for V-CloudHeal.
.DESCRIPTION
  Discovers VMware vmrun.exe, VMnet8 NAT subnet, and existing Ubuntu .vmx files on this Windows host,
  creates a protected Golden Base snapshot (golden-base-v1), provisions CoW linked clones
  (VM-APP-01, VM-APP-02) with host-safe RAM allocation, optionally boots them headlessly,
  and safely merges configuration into .env without overwriting unrelated settings.
#>

param(
    [string]$SourceVmx = "",
    [string]$BaseDir = "",
    [string]$SnapshotName = "golden-base-v1",
    [int]$CloneRamMb = 1536,
    [switch]$CreateLinkedClones,
    [switch]$StartClones
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $BaseDir) {
    $BaseDir = Join-Path $repoRoot "vms"
}

$vmrunCandidates = @(
    "C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe",
    "C:\Program Files\VMware\VMware Workstation\vmrun.exe"
)
$vmrun = $vmrunCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $vmrun) {
    $cmd = Get-Command vmrun -ErrorAction SilentlyContinue
    if ($cmd) { $vmrun = $cmd.Source }
}
if (-not $vmrun) {
    Write-Error "VMware vmrun.exe not found. Please install VMware Workstation Pro."
    exit 1
}
Write-Host "[OK] Found vmrun: $vmrun" -ForegroundColor Green

# Auto-detect VMware VMnet8 NAT subnet on this host
$appPrefix = "192.168.20."
$appSubnet = "192.168.20.0/24"
$vmnet8 = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -like "*VMnet8*" } |
    Select-Object -First 1
if ($vmnet8 -and $vmnet8.IPAddress -match '^(\d+\.\d+\.\d+)\.\d+$') {
    $appPrefix = "$($Matches[1])."
    $appSubnet = "$($Matches[1]).0/$($vmnet8.PrefixLength)"
    Write-Host "[OK] Detected VMware VMnet8 NAT subnet: $appSubnet" -ForegroundColor Green
}

if (-not $SourceVmx) {
    $searchRoots = @($BaseDir, "$env:USERPROFILE\Documents\Virtual Machines") | Where-Object { Test-Path $_ }
    $found = @()
    foreach ($root in $searchRoots) {
        $found += Get-ChildItem -Path $root -Recurse -Filter "*.vmx" -ErrorAction SilentlyContinue
    }
    $found = $found | Sort-Object FullName -Unique
    if (-not $found) {
        Write-Error "No .vmx files found. Pass -SourceVmx <path>."
        exit 1
    }
    Write-Host "`nDiscovered VMware Virtual Machines:" -ForegroundColor Cyan
    for ($i = 0; $i -lt $found.Count; $i++) {
        Write-Host "  [$i] $($found[$i].FullName)"
    }
    $choice = Read-Host "Select index of base Ubuntu VM to use as Golden Image (default 0)"
    if ([string]::IsNullOrWhiteSpace($choice)) { $choice = "0" }
    $SourceVmx = $found[[int]$choice].FullName
}

if (-not (Test-Path $SourceVmx)) {
    Write-Error "Source VMX not found: $SourceVmx"
    exit 1
}

Write-Host "`nChecking snapshots on $SourceVmx ..." -ForegroundColor Cyan
$snaps = & $vmrun -T ws listSnapshots "$SourceVmx" 2>&1
if ($snaps -notmatch [regex]::Escape($SnapshotName)) {
    Write-Host "Creating snapshot '$SnapshotName' on $SourceVmx ..." -ForegroundColor Yellow
    & $vmrun -T ws snapshot "$SourceVmx" "$SnapshotName"
} else {
    Write-Host "[OK] Snapshot '$SnapshotName' already exists." -ForegroundColor Green
}

New-Item -ItemType Directory -Force -Path $BaseDir | Out-Null

if ($CreateLinkedClones) {
    foreach ($cloneId in @("VM-APP-01", "VM-APP-02")) {
        $destDir = Join-Path $BaseDir $cloneId
        $destVmx = Join-Path $destDir "$cloneId.vmx"
        if (-not (Test-Path $destVmx)) {
            New-Item -ItemType Directory -Force -Path $destDir | Out-Null
            Write-Host "Creating CoW linked clone $cloneId -> $destVmx ..." -ForegroundColor Yellow
            & $vmrun -T ws clone "$SourceVmx" "$destVmx" linked -snapshot="$SnapshotName" -cloneName="$cloneId"
            if (Test-Path $destVmx) {
                $vmxContent = Get-Content $destVmx
                $vmxContent = $vmxContent -replace '^memsize\s*=.*', "memsize = `"$CloneRamMb`""
                $vmxContent = $vmxContent -replace '^displayName\s*=.*', "displayName = `"$cloneId`""
                $vmxContent | Set-Content -Path $destVmx -Encoding Default
                Write-Host "[OK] Tuned $cloneId RAM to $CloneRamMb MB." -ForegroundColor Green
            }
        } else {
            Write-Host "[OK] Clone already exists: $destVmx" -ForegroundColor Green
        }

        if ($StartClones -and (Test-Path $destVmx)) {
            Write-Host "Starting $cloneId headlessly (nogui)..." -ForegroundColor Cyan
            & $vmrun -T ws start "$destVmx" nogui
            $guestIp = & $vmrun -T ws getGuestIPAddress "$destVmx" -wait 2>&1
            Write-Host "[OK] $cloneId guest IP: $guestIp" -ForegroundColor Green
        }
    }
}

# Safely merge updates into .env without clobbering existing configuration keys
$envPath = Join-Path $repoRoot ".env"
$updates = [ordered]@{
    "VCLOUDHEAL_MODE"      = "vmware"
    "VMRUN_PATH"           = $vmrun
    "VMWARE_BASE_DIR"      = $BaseDir
    "GOLDEN_VMX_PATH"      = $SourceVmx
    "GOLDEN_SNAPSHOT_NAME" = $SnapshotName
    "CLONE_RAM_MB"         = "$CloneRamMb"
    "APP_IP_PREFIX"        = $appPrefix
    "APP_SUBNET"           = $appSubnet
    "HAPROXY_SOCKET_HOST"  = "127.0.0.1"
}

$existingLines = if (Test-Path $envPath) { Get-Content -Path $envPath } else { @() }
$remaining = [ordered]@{}
foreach ($k in $updates.Keys) { $remaining[$k] = $updates[$k] }

$merged = New-Object System.Collections.Generic.List[string]
foreach ($line in $existingLines) {
    if ($line -match '^\s*([A-Za-z0-9_]+)\s*=') {
        $key = $Matches[1]
        if ($remaining.Contains($key)) {
            $merged.Add("$key=$($remaining[$key])")
            $remaining.Remove($key)
            continue
        }
    }
    $merged.Add($line)
}
foreach ($k in $remaining.Keys) {
    $merged.Add("$k=$($remaining[$k])")
}
$merged | Set-Content -Path $envPath -Encoding UTF8

Write-Host "`n[DONE] Updated $envPath for live VMware Workstation Pro mode." -ForegroundColor Green
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "  1. Start V-CloudHeal: python run.py"
Write-Host "  2. Open http://127.0.0.1:8080 -> 'VMware & Cluster Setup' tab to verify/sync/deploy agents."
