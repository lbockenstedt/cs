. 'C:\Scripts\ini-parser.ps1'
. 'C:\Scripts\common.ps1'

$version = '0.01'
$logPath = 'C:\Scripts\sim.log'
$refreshRate = 5
# Hard-coded path is acceptable here: C:\Scripts is the canonical install location
# for all Windows sim clients (fleet rule 3.11: Linux is source of truth; Windows
# mirrors it). See issue #325.
$scriptRoot = 'C:\Scripts'
# The dashboard starts once at logon and runs forever, so it kept showing its
# launch-time code after an update replaced it. Watch this file and the files it
# dot-sources; when one changes, start the new code in this console and end this
# process (the window was opened with -NoExit, so a plain exit would leave a prompt).
$watchedFiles = @($PSCommandPath, 'C:\Scripts\common.ps1', 'C:\Scripts\ini-parser.ps1')
function Get-WatchedStamp {
    # One write time per watched file, joined in a fixed order.
    ($watchedFiles | ForEach-Object { (Get-Item -LiteralPath $_ -ErrorAction SilentlyContinue).LastWriteTimeUtc.Ticks }) -join ','
}
$startStamp = Get-WatchedStamp

function Restart-IfChanged {
    # Relaunch into the new code once every watched file parses cleanly.
    if ((Get-WatchedStamp) -eq $startStamp) { return }
    foreach ($file in $watchedFiles) {
        $errors = $null
        [System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$errors) | Out-Null
        if ($errors) { return }
    }
    Start-Process -FilePath 'powershell.exe' -NoNewWindow `
        -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    [Environment]::Exit(0)
}

$excludeScripts = @('dashboard.ps1','startup.ps1','simulation.ps1','ini-parser.ps1','sys_mon.ps1','common.ps1','network_common.ps1')

function Get-SimulationId {
    # Bucket via crc32(hostname) % 10 (common.ps1 Get-SimBucket) — MUST match the
    # Linux client + the spoke (was SHA256%10, which diverged cross-platform).
    $bucketNum = Get-SimBucket
    $username = Get-SimUsername
    $userSimId = get_value $username 'simulation_id'
    if (-not [string]::IsNullOrWhiteSpace($userSimId)) { return $userSimId }
    return "s$bucketNum"
}

function Apply-Override {
    param([string]$Section, [string]$Name, [hashtable]$Config)

    $overrideValue = get_value $Section $Name
    if (-not [string]::IsNullOrWhiteSpace([string]$overrideValue)) {
        $Config[$Name] = $overrideValue
    }
}

function Get-ConnectedSsid {
    $output = netsh wlan show interfaces 2>$null
    foreach ($line in $output) {
        if ($line -match '^\s*SSID\s*:\s*(.+)$' -and $line -notmatch 'BSSID') {
            $ssid = $matches[1].Trim()
            if ($ssid) {
                return $ssid
            }
        }
    }
    return $null
}

function Get-WifiConnected {
    # Association state straight from the adapter. Returns $true / $false, or
    # $null when the State line is absent (non-English Windows, no wlan adapter)
    # so the caller can fall back rather than guess.
    $output = netsh wlan show interfaces 2>$null
    foreach ($line in $output) {
        if ($line -match '^\s*State\s*:\s*(.+)$') {
            return ($matches[1].Trim() -ieq 'connected')
        }
    }
    return $null
}

function Get-WifiStatus {
    # Ask the adapter whether it is ASSOCIATED; use the SSID only as a label.
    # Treating "no SSID" as "disconnected" reports DISCONNECTED on a hidden
    # network while the client is associated and the gateway is answering --
    # the same contradiction fixed on the Linux dashboard, where an empty scan
    # cache caused it too.
    $connected = Get-WifiConnected
    $ssid = Get-ConnectedSsid
    if ($connected -eq $true) {
        if ($ssid) { return "CONNECTED ($ssid)" }
        return 'CONNECTED (SSID unknown)'
    }
    if ($null -eq $connected) {
        # State unreadable -- fall back to the previous SSID-presence behaviour
        # rather than reporting a state we did not actually observe.
        if ($ssid) { return "CONNECTED ($ssid)" }
    }
    return 'DISCONNECTED'
}

function Get-GatewayStatus {
    $gateway = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Where-Object { $_.NextHop -and $_.NextHop -ne '0.0.0.0' } |
        Sort-Object RouteMetric |
        Select-Object -First 1 -ExpandProperty NextHop)

    if (-not $gateway) {
        return 'NOT FOUND'
    }

    # Shared 5-ping / tolerant-timeout probe (common.ps1) so the dashboard matches
    # the sim's liveness logic — the old single Test-Connection read a slow-but-alive
    # gateway (RTT >1s under load) as OFFLINE.
    if (Test-DnsGatewayAlive $gateway) {
        return "ONLINE ($gateway)"
    }

    return "OFFLINE ($gateway)"
}

function Get-RunningScriptRows {
    $scriptFiles = @(Get-ChildItem -LiteralPath $scriptRoot -Filter '*.ps1' -ErrorAction SilentlyContinue |
        Where-Object { $excludeScripts -notcontains $_.Name } |
        Sort-Object Name)

    foreach ($file in $scriptFiles) {
        $processPattern = '*' + $file.Name + '*'
        $process = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like $processPattern } |
            Select-Object -First 1

        if ($process) {
            $creation = [System.Management.ManagementDateTimeConverter]::ToDateTime($process.CreationDate)
            $runtime = New-TimeSpan -Start $creation -End (Get-Date)
            [pscustomobject]@{
                STATUS  = 'RUNNING'
                SCRIPT  = $file.Name
                PID     = $process.ProcessId
                RUNTIME = ('{0:00}:{1:00}:{2:00}' -f $runtime.Hours, $runtime.Minutes, $runtime.Seconds)
            }
        } else {
            [pscustomobject]@{
                STATUS  = 'STOPPED'
                SCRIPT  = $file.Name
                PID     = '-'
                RUNTIME = '-'
            }
        }
    }
}

while ($true) {
    Restart-IfChanged
    $global:iniConfig = Parse-IniFile 'C:\Scripts\simulation.conf'
    $username = ($env:COMPUTERNAME -split '-')[0]
    $simulationId = Get-SimulationId

    $config = @{
        kill_switch      = get_value 'simulation' 'kill_switch'
        rapid_update     = get_value 'simulation' 'rapid_update'
        sim_load         = get_value 'simulation' 'sim_load'
        public_repo      = get_value 'simulation' 'public_repo'
        repo_location    = get_value 'simulation' 'repo_location'
        vh_server        = get_value 'simulation' 'vh_server'
        site_based_ssid  = get_value 'simulation' 'site_based_ssid'
        iperf_bw         = get_value 'simulation' 'iperf_bw'
        auth_fail        = get_value 'simulation' 'auth_fail'
        ssidpw_fail      = get_value 'simulation' 'ssidpw_fail'
        mac_auth_fail    = get_value 'simulation' 'mac_auth_fail'
        allow_offline    = get_value 'simulation' 'allow_offline'
        wsite            = get_value $simulationId 'wsite'
        sim_phy          = get_value $simulationId 'sim_phy'
        ssid             = get_value $simulationId 'ssid'
        ssidpw           = get_value $simulationId 'ssidpw'
        dhcp_fail        = get_value $simulationId 'dhcp_fail'
        dns_fail         = get_value $simulationId 'dns_fail'
        dns_latency      = get_value $simulationId 'dns_latency'
        assoc_fail       = get_value $simulationId 'assoc_fail'
        port_flap        = get_value $simulationId 'port_flap'
        ping_test        = get_value $simulationId 'ping_test'
        download         = get_value $simulationId 'download'
        iperf            = get_value $simulationId 'iperf'
        www_traffic      = get_value $simulationId 'www_traffic'
        rogue_dns        = get_value $simulationId 'rogue_dns'
        rogue_dns_burst  = get_value $simulationId 'rogue_dns_burst'
        www_discover     = get_value $simulationId 'www_discover'
        collab           = get_value $simulationId 'collab'
    }

    foreach ($key in @('kill_switch','sim_load','public_repo','repo_location','vh_server','site_based_ssid','iperf_bw','wsite','sim_phy','ssid','ssidpw','dhcp_fail','dns_fail','dns_latency','assoc_fail','port_flap','ping_test','download','iperf','www_traffic','www_discover','rogue_dns','rogue_dns_burst','collab','ssidpw_fail','auth_fail','mac_auth_fail')) {
        Apply-Override -Section $username -Name $key -Config $config
    }
    # Effective PHY after overrides, the same resolver simulation.ps1 and startup.ps1 use.
    $config.sim_phy = Get-EffectiveSimPhy -Current $config.sim_phy

    $wifiAdapter = Get-WlanAdapter

    Clear-Host
    Write-Host '            SIMULATION DASHBOARD (LIVE)              '
    Write-Host "Time:        $(Get-Date)"
    Write-Host "Hostname:    $($env:COMPUTERNAME)"
    Write-Host "WiFi Status: $(Get-WifiStatus)"
    Write-Host "Gateway:     $(Get-GatewayStatus)"
    Write-Host '--------------------------------------------------'
    Write-Host 'Simulation Details:'
    Write-Host "Simulation Load: $($config.sim_load)"
    Write-Host "Site: $($config.wsite) || Site Based SSID: $($config.site_based_ssid)"
    Write-Host "Phy: $($config.sim_phy)"
    Write-Host "VH Server: $($config.vh_server)"
    Write-Host "Adapter: $(if ($wifiAdapter) { $wifiAdapter } else { 'N/A' })"

    foreach ($label in @(
        @{ Name = 'Kill Switch'; Value = $config.kill_switch },
        @{ Name = 'DHCP Fail'; Value = $config.dhcp_fail },
        @{ Name = 'DNS Fail'; Value = $config.dns_fail },
        @{ Name = 'DNS Latency'; Value = $config.dns_latency },
        @{ Name = 'WWW Traffic'; Value = $config.www_traffic },
        @{ Name = 'Rogue DNS'; Value = $config.rogue_dns },
        @{ Name = 'Rogue DNS Burst'; Value = $config.rogue_dns_burst },
        @{ Name = 'WWW Discover'; Value = $config.www_discover },
        @{ Name = 'Collab'; Value = $config.collab },
        @{ Name = 'Ping Test'; Value = $config.ping_test },
        @{ Name = 'iPerf'; Value = $config.iperf },
        @{ Name = 'Download'; Value = $config.download },
        @{ Name = 'Port Flap'; Value = $config.port_flap },
        @{ Name = 'Assoc Fail'; Value = $config.assoc_fail },
        @{ Name = 'Incorrect SSID PW'; Value = $config.ssidpw_fail },
        @{ Name = 'Auth Fail'; Value = $config.auth_fail },
        @{ Name = 'MAC Auth Fail'; Value = $config.mac_auth_fail }
    )) {
        if ($label.Value -eq 'on') {
            Write-Host "$($label.Name): on"
        }
    }

    Write-Host '--------------------------------------------------'
    Get-RunningScriptRows | Format-Table -AutoSize | Out-String | Write-Host
    Write-Host '--------------------------------------------------'
    Write-Host 'Last Log Entries:'
    if (Test-Path -LiteralPath $logPath) {
        Get-Content -LiteralPath $logPath -Tail 10
    }
    Write-Host '--------------------------------------------------'
    Start-Sleep -Seconds $refreshRate
}
