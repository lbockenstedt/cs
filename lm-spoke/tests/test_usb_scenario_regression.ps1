#Requires -Version 5.1
<#
.SYNOPSIS
    PowerShell regression tests for USB transport scenarios (rule 9.1).
.DESCRIPTION
    Covers four hardware topologies that must behave correctly:
      1. Wired USB present  - sims activate on ethernet transport
      2. Wireless only       - sims activate on wireless transport
      3. Missing USB + Wi-Fi - wireless-only client runs sims over Wi-Fi
      4. Management-only     - no transport is ready; sims are gated off
.NOTES
    Run from the repo root:  pwsh lm-spoke/tests/test_usb_scenario_regression.ps1
    Exits 0 on success, 1 on failure.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$Windows = Join-Path $Root 'clients' 'windows'

# ── helpers ─────────────────────────────────────────────────────────────────────

$script:passed = 0
$script:failed = 0

function Assert-Equal {
    param([string]$Label, $Expected, $Actual)
    if ($Expected -eq $Actual) {
        $script:passed++
        Write-Host "  PASS: $Label" -ForegroundColor Green
    } else {
        $script:failed++
        Write-Host "  FAIL: $Label  (expected '$Expected', got '$Actual')" -ForegroundColor Red
    }
}

function Assert-True {
    param([string]$Label, $Condition)
    if ($Condition) {
        $script:passed++
        Write-Host "  PASS: $Label" -ForegroundColor Green
    } else {
        $script:failed++
        Write-Host "  FAIL: $Label" -ForegroundColor Red
    }
}

function Get-FunctionSource {
    param([string]$File, [string]$Name)
    $text = Get-Content $File -Raw -Encoding utf8
    $pattern = "(?ms)^function $([regex]::Escape($Name)) \{\n.*?^\}\n"
    if ($text -match $pattern) {
        return $Matches[0]
    }
    throw "Function '$Name' not found in $File"
}

# ── shared fixtures ────────────────────────────────────────────────────────────

$ETH = @{ MediaType = '802.3'; PhysicalMediaType = '802.3'; NdisPhysicalMedium = 14 }
$WIFI = @{ MediaType = 'Native802_11'; PhysicalMediaType = 'Native802_11'; NdisPhysicalMedium = 9 }

function New-AdapterLiteral {
    param([string]$Name, [int]$Idx, [hashtable]$Props)
    return ("[pscustomobject]@{Name='$Name';ifIndex=$Idx;Status='Up';"
            "MediaType='$($Props.MediaType)';PhysicalMediaType='$($Props.PhysicalMediaType)';"
            "NdisPhysicalMedium=$($Props.NdisPhysicalMedium);Virtual=`$false;"
            "HardwareInterface=`$true;InterfaceDescription='$Name'}")
}

function New-IPLiteral {
    param([int]$Idx, [string]$Address)
    return "[pscustomobject]@{ifIndex=$Idx;IPAddress='$Address'}"
}

function Build-TestScript {
    param([string]$Body, [array]$Adapters = @(), [array]$IPs = @(), [string]$Phy = '$null')
    $common = Get-Content (Join-Path $Windows 'common.ps1') -Raw -Encoding utf8
    $simulation = Get-Content (Join-Path $Windows 'simulation.ps1') -Raw -Encoding utf8

    $arrayMatch = [regex]::Match($common, '(?ms)^\$script:StandardSimScripts = @\(\n.*?^\)\n')
    if (-not $arrayMatch.Success) { throw 'StandardSimScripts not found' }

    $adapterLines = ($Adapters | ForEach-Object { $_ }) -join ",`n"
    $ipLines = ($IPs | ForEach-Object { $_ }) -join ",`n"

    $fakes = @"
`$scriptRoot = 'C:\Scripts'
`$script:statusErrors = @()
`$script:events = @()
`$script:noop = `$false
`$script:ready = `$true
`$script:started = 0
`$script:posted = `$null
`$script:logs = @()
`$script:calls = [System.Collections.ArrayList]::new()
`$script:adapters = @($adapterLines)
`$script:ips = @($ipLines)
`$script:routes = @()
`$script:sim_phy = $Phy
function Join-Path { param(`$Path, `$ChildPath) return "$Path\$ChildPath" }
function Write-SimLog { param([string]$Message) `$script:logs += `$Message }
function Get-CimInstance { return `$script:adapters }
function taskkill { `$script:calls.Add('kill:' + `$args[0]) }
function netsh { `$script:calls.Add('netsh') }
function Invoke-WebRequest {
    [CmdletBinding()] param(`$Uri,`$Method,`$ContentType,`$Body,`$TimeoutSec,[switch]`$UseBasicParsing)
    `$script:posted = `$Body | ConvertFrom-Json
}
function Start-Process { param(`$FilePath, `$ArgumentList, `$WindowStyle) `$script:calls.Add([string]`$ArgumentList[-1]) }

# Extract functions from source
$commonSrc = Get-Content '$(Join-Path $Windows 'common.ps1')' -Raw -Encoding utf8
$simSrc = Get-Content '$(Join-Path $Windows 'simulation.ps1')' -Raw -Encoding utf8

# Pull the functions we need
`$funcNames = @('Get-AdapterMediaType','Get-WlanAdapter','Get-EthAdapter','Get-WifiAdapter',
    'Get-EthernetAdapter','Test-ManagementAdapter','Test-SimAdapterEnableAllowed',
    'Test-SimTransportAvailable','Test-WifiAllowed','Get-EffectiveSimPhy','Get-PhyType',
    'Get-AdapterInventory','Connect-Wifi','Manage-Connection','Send-Status')
foreach (`$fn in `$funcNames) {
    `$text = if (`$commonSrc -match "(?ms)^function `$fn \{\n.*?^\}\n") { `$Matches[0] }
            elseif (`$simSrc -match "(?ms)^function `$fn \{\n.*?^\}\n") { `$Matches[0] }
            else { '' }
    if (`$text) { Invoke-Expression `$text }
}

$Phy = $Phy
$Body
"@
    return $fakes
}

function Run-Scenario {
    param([string]$Body, [array]$Adapters = @(), [array]$IPs = @(), [string]$Phy = '$null')
    $scriptText = Build-TestScript -Body $Body -Adapters $Adapters -IPs $IPs -Phy $Phy
    $tmp = [System.IO.Path]::GetTempFileName()
    $psFile = "$tmp.ps1"
    Set-Content -Path $psFile -Value $scriptText -Encoding utf8
    try {
        $output = & pwsh -NoProfile -NonInteractive -File $psFile 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "PowerShell exited with code $LASTEXITCODE: $output"
        }
        return ($output | Select-Object -Last 1) | ConvertFrom-Json
    } finally {
        Remove-Item $psFile -ErrorAction SilentlyContinue
    }
}

# ── Test 1: Wired USB present ─────────────────────────────────────────────────

Write-Host "`n=== Scenario 1: Wired USB present ===" -ForegroundColor Cyan

$wiredAdapters = @((New-AdapterLiteral -Name 'Ethernet' -Idx 1 -Props $ETH))

# Transport readiness should be true for ethernet
$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters $wiredAdapters -Phy "'ethernet'"
Assert-Equal 'Wired USB: transport ready' $true $result.r

# Media classification should be ethernet
$result = Run-Scenario -Body "[pscustomobject]@{m=(Get-AdapterMediaType -Adapter `$script:adapters[0])}" `
    -Adapters $wiredAdapters
Assert-Equal 'Wired USB: media type' 'ethernet' $result.m

# PHY type from default route
$result = Run-Scenario -Body "[pscustomobject]@{p=(Get-PhyType)}" `
    -Adapters $wiredAdapters -IPs @((New-IPLiteral -Idx 1 -Address '10.0.0.5'))
Assert-Equal 'Wired USB: phy type is ethernet' 'ethernet' $result.p

# Wi-Fi should NOT be allowed on a wired client
$result = Run-Scenario -Body "[pscustomobject]@{w=[bool](Test-WifiAllowed)}" `
    -Adapters $wiredAdapters -Phy "'ethernet'"
Assert-Equal 'Wired USB: Wi-Fi not allowed' $false $result.w

# ── Test 2: Wireless only ──────────────────────────────────────────────────────

Write-Host "`n=== Scenario 2: Wireless only ===" -ForegroundColor Cyan

$wirelessAdapters = @((New-AdapterLiteral -Name 'Wi-Fi' -Idx 2 -Props $WIFI))

# Transport readiness should be true for wireless
$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters $wirelessAdapters -Phy "'wireless'"
Assert-Equal 'Wireless: transport ready' $true $result.r

# Media classification should be wireless
$result = Run-Scenario -Body "[pscustomobject]@{m=(Get-AdapterMediaType -Adapter `$script:adapters[0])}" `
    -Adapters $wirelessAdapters
Assert-Equal 'Wireless: media type' 'wireless' $result.m

# Wi-Fi should be allowed
$result = Run-Scenario -Body "[pscustomobject]@{w=[bool](Test-WifiAllowed)}" `
    -Adapters $wirelessAdapters -Phy "'wireless'"
Assert-Equal 'Wireless: Wi-Fi allowed' $true $result.w

# Connect-Wifi should succeed
$result = Run-Scenario -Body "`$r = [bool](Connect-Wifi); `$c = `$script:calls.Count; [pscustomobject]@{r=`$r;c=`$c}" `
    -Adapters $wirelessAdapters -Phy "'wireless'"
Assert-Equal 'Wireless: Connect-Wifi succeeds' $true $result.r
Assert-True 'Wireless: connect call recorded' ($result.c -gt 0)

# ── Test 3: Missing USB dongle with Wi-Fi available ───────────────────────────

Write-Host "`n=== Scenario 3: Missing USB with Wi-Fi ===" -ForegroundColor Cyan

# When phy is 'ethernet' but only a Wi-Fi adapter is present, transport is NOT ready
$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters $wirelessAdapters -Phy "'ethernet'"
Assert-Equal 'Missing USB + Wi-Fi: ethernet transport not ready' $false $result.r

# When phy is 'wireless', the Wi-Fi adapter IS ready
$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters $wirelessAdapters -Phy "'wireless'"
Assert-Equal 'Missing USB + Wi-Fi: wireless transport ready' $true $result.r

# Manage-Connection on wireless should enable and connect
$result = Run-Scenario -Body "`$r = [bool](Manage-Connection -Action 'up' -WaitTime 1); `$c = `$script:calls.Count; [pscustomobject]@{r=`$r;c=`$c}" `
    -Adapters $wirelessAdapters -Phy "'wireless'"
Assert-Equal 'Missing USB + Wi-Fi: Manage-Connection succeeds' $true $result.r
Assert-True 'Missing USB + Wi-Fi: calls recorded' ($result.c -gt 0)

# Manage-Connection on ethernet (no wired adapter) should fail
$result = Run-Scenario -Body "`$r = [bool](Manage-Connection -Action 'up' -WaitTime 1); `$c = `$script:calls.Count; [pscustomobject]@{r=`$r;c=`$c}" `
    -Adapters $wirelessAdapters -Phy "'ethernet'"
Assert-Equal 'Missing USB + Wi-Fi: ethernet manage fails' $false $result.r

# ── Test 4: Management-only (APIPA, no usable transport) ──────────────────────

Write-Host "`n=== Scenario 4: Management-only ===" -ForegroundColor Cyan

# An APIPA-addressed NIC is management, not a usable transport
$mgmtAdapters = @((New-AdapterLiteral -Name 'Ethernet' -Idx 1 -Props $ETH))
$mgmtIPs = @((New-IPLiteral -Idx 1 -Address '169.254.10.4'))

$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters $mgmtAdapters -IPs $mgmtIPs -Phy "'ethernet'"
Assert-Equal 'Management-only: transport not ready' $false $result.r

# Test-ManagementAdapter should identify the APIPA NIC
$result = Run-Scenario -Body "[pscustomobject]@{m=[bool](Test-ManagementAdapter -Adapter `$script:adapters[0])}" `
    -Adapters $mgmtAdapters -IPs $mgmtIPs
Assert-Equal 'Management-only: adapter identified as management' $true $result.m

# No adapters at all: transport not ready
$result = Run-Scenario -Body "`$r = [bool](Test-SimTransportAvailable); [pscustomobject]@{r=`$r}" `
    -Adapters @() -Phy "'ethernet'"
Assert-Equal 'Management-only: no adapters means not ready' $false $result.r

# Wi-Fi not allowed when phy is ethernet and no wired adapter
$result = Run-Scenario -Body "[pscustomobject]@{w=[bool](Test-WifiAllowed)}" `
    -Adapters @() -Phy "'ethernet'"
Assert-Equal 'Management-only: Wi-Fi not allowed' $false $result.w

# ── Summary ─────────────────────────────────────────────────────────────────────

Write-Host "`n=== Results: $($script:passed) passed, $($script:failed) failed ===" -ForegroundColor $(if ($script:failed -gt 0) { 'Red' } else { 'Green' })
if ($script:failed -gt 0) { exit 1 }
exit 0