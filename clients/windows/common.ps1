# ============================================================================ #
# common.ps1 — shared helpers for the Windows sim client scripts.               #
#                                                                               #
# PowerShell port of clients/linux/common.sh (canonical: clients/lib/common.sh).#
# Keep the two in functional parity — every helper here mirrors a bash helper   #
# of (almost) the same name so behavior is identical across platforms.          #
#                                                                               #
# Deployed flat to C:\Scripts\common.ps1 (the /api/scripts/<platform> list, the #
# GitHub windows\*.ps1 sync and install all ship every top-level .ps1, so it    #
# always travels with the scripts that dot-source it). Dot-source AFTER         #
# ini-parser.ps1 (Apply-SimOverride reads the parsed config via get_value) and  #
# AFTER $global:iniConfig has been populated by Parse-IniFile.                   #
#                                                                               #
# Target: Windows PowerShell 5.1 (Desktop) — avoid 7-only syntax/params.        #
# ============================================================================ #
$version = '0.01'

$script:ScriptsRoot = 'C:\Scripts'
$script:SimLog      = Join-Path $script:ScriptsRoot 'sim.log'

# ── logging ─────────────────────────────────────────────────────────────────
function Write-SimLog {
    param([string]$Message)
    try { Add-Content -LiteralPath $script:SimLog -Value $Message -ErrorAction SilentlyContinue } catch {}
    Write-Host $Message
}

# ── script version reporting ─────────────────────────────────────────────────
# Mirrors common.sh _sim_deploy_version / sim_version_banner / sim_versions_report.
# The deployed VERSION file (C:\Scripts\VERSION) is CI/spoke-maintained and can't
# drift, so it anchors each script's hand-bumped $version.
function Get-SimDeployVersion {
    $v = ''
    try { $v = (Get-Content -LiteralPath (Join-Path $script:ScriptsRoot 'VERSION') -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
    if ([string]::IsNullOrWhiteSpace($v)) { '?' } else { $v.Trim() }
}
function Write-SimVersionBanner {
    param([string]$Name = 'script', [string]$Version = '?')
    Write-SimLog "[$Name v$Version . deploy $(Get-SimDeployVersion)] running"
}
function Write-SimVersionsReport {
    Write-SimLog "=== client script versions (deploy $(Get-SimDeployVersion)) ==="
    Get-ChildItem -LiteralPath $script:ScriptsRoot -Filter '*.ps1' -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object {
        $v = '-'
        $m = Select-String -LiteralPath $_.FullName -Pattern '^\$version\s*=\s*[''"]?([^''"\s]+)' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($m) { $v = $m.Matches[0].Groups[1].Value }
        Write-SimLog ("  {0,-24} v{1}" -f $_.Name, $v)
    }
}

# ── username ─────────────────────────────────────────────────────────────────
# $username = hostname prefix before the first '-' (whole name when no dash).
# Mirrors common.sh derive_username (${HOSTNAME%%-*}).
function Get-SimUsername {
    $h = $env:COMPUTERNAME
    if ([string]::IsNullOrEmpty($h)) { $h = [System.Net.Dns]::GetHostName() }
    ($h -split '-', 2)[0]
}

# ── s0-s9 bucket ─────────────────────────────────────────────────────────────
# $bucket (0-9) via zlib.crc32(hostname) % 10 — MUST stay identical to
# sim_config.bucket_for() on the spoke AND to the Linux client (common.sh:72).
# The old Windows code used SHA256(host)%10, which put the SAME host in a
# DIFFERENT bucket than Linux/the spoke — fixed here to crc32.
$script:BucketCache = Join-Path $script:ScriptsRoot 'client-sim-bucket.cache'
function Get-Crc32 {
    param([string]$Text)
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
    # Standard IEEE/zlib CRC32 (reflected, poly 0xEDB88320, init/xorout 0xFFFFFFFF).
    $table = New-Object 'System.UInt32[]' 256
    for ($i = 0; $i -lt 256; $i++) {
        [uint32]$c = [uint32]$i
        for ($k = 0; $k -lt 8; $k++) {
            if ($c -band 1) { $c = (0xEDB88320 -bxor ($c -shr 1)) } else { $c = ($c -shr 1) }
        }
        $table[$i] = $c
    }
    [uint32]$crc = 0xFFFFFFFF
    foreach ($b in $bytes) {
        $crc = ($table[(($crc -bxor $b) -band 0xFF)]) -bxor ($crc -shr 8)
    }
    ($crc -bxor 0xFFFFFFFF)
}
function Get-SimBucket {
    $h = $env:COMPUTERNAME
    if ([string]::IsNullOrEmpty($h)) { $h = [System.Net.Dns]::GetHostName() }
    # cache keyed by hostname (crc32 is a constant per boot)
    if (Test-Path -LiteralPath $script:BucketCache) {
        try {
            $line = (Get-Content -LiteralPath $script:BucketCache -ErrorAction SilentlyContinue | Select-Object -First 1)
            if ($line) {
                $parts = $line -split '\s+', 2
                if ($parts.Count -eq 2 -and $parts[0] -eq $h -and $parts[1] -match '^[0-9]$') { return [int]$parts[1] }
            }
        } catch {}
    }
    $b = [int]((Get-Crc32 $h) % 10)
    try { Set-Content -LiteralPath $script:BucketCache -Value "$h $b" -ErrorAction SilentlyContinue } catch {}
    $b
}

# ── adapter / PHY detection ──────────────────────────────────────────────────
# Get-WlanAdapter / Get-EthAdapter return the interface NAME of the wifi / wired
# NIC. Get-PhyType classifies the interface that owns the DEFAULT ROUTE (the real
# uplink) — mirrors common.sh detect_phy_type: wireless→negotiated 802.11 std,
# ethernet→"ethernet", never guess "ethernet" for a gateway-less/APIPA NIC.
# Get-AdapterMediaType — the ONE Wi-Fi / wired / other classifier for the sim.
# It reads hardware metadata only (MediaType, PhysicalMediaType, NdisPhysicalMedium,
# Virtual, HardwareInterface). It never uses a vendor list or the interface name, so
# an adapter called "Ethernet 3" that is really native 802.11 is still wireless, and
# a "Wi-Fi" named wired NIC is still wired. Returns 'wireless', 'ethernet', 'other'
# (positively virtual, cellular or non-network) or 'unknown' (no positive evidence).
function Get-AdapterMediaType {
    param($Adapter)
    if ($null -eq $Adapter) { return 'unknown' }
    $media = "$($Adapter.MediaType) $($Adapter.PhysicalMediaType)"
    $ndis = [int]$Adapter.NdisPhysicalMedium
    # Positively virtual, cellular and non-network media come first: such a NIC is
    # never a Wi-Fi or wired target, whatever its media string says.
    if ($Adapter.Virtual -eq $true -or $Adapter.HardwareInterface -eq $false -or
        $media -match 'WWAN|Wireless WAN|Cellular|Mobile Broadband|Tunnel|Loopback' -or $ndis -eq 7) {
        return 'other'
    }
    # Metadata spellings: dotted ('802.11', 'Native 802.11') and underscore ('Native802_11',
    # '802_3'). NDIS 9 = Native802_11, 1 = WirelessLan; NDIS 14 = 802_3. Numeric NDIS
    # applies when the string is absent.
    if ($media -match '802[._]11' -or $ndis -in @(1, 9)) { return 'wireless' }
    if ($media -match '802[._]3(?![0-9])' -or $ndis -eq 14) { return 'ethernet' }
    return 'unknown'
}

# Test-ApipaAdapter — does this adapter hold a link-local 169.253/169.254 IPv4 address?
function Test-ApipaAdapter {
    param($Adapter)
    $ips = Get-NetIPAddress -InterfaceIndex $Adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue
    return [bool]($ips | Where-Object { $_.IPAddress -match '^169\.25[34]\.' })
}

# Select-SimAdapter — deterministic single target of one media type: Up first, then
# Disconnected, then the rest, ties broken by name. -SkipApipa excludes management NICs
# (169.253/169.254 address) REGARDLESS of status, so a disabled management NIC never
# becomes the sim target. Ordinary Down/Disconnected NICs stay eligible for recovery.
function Select-SimAdapter {
    param([string]$Media, [switch]$SkipApipa)
    Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { (Get-AdapterMediaType -Adapter $_) -eq $Media } |
        Where-Object { -not ($SkipApipa -and (Test-ManagementAdapter -Adapter $_)) } |
        Sort-Object @{ Expression = { if ($_.Status -eq 'Up') { 0 } elseif ($_.Status -eq 'Disconnected') { 1 } else { 2 } } }, Name |
        Select-Object -First 1
}

function Get-WlanAdapter {
    $a = Select-SimAdapter -Media 'wireless'
    if ($a) { $a.Name } else { '' }
}
function Get-EthAdapter {
    $a = Select-SimAdapter -Media 'ethernet' -SkipApipa
    if ($a) { $a.Name } else { '' }
}

# Test-SimAdapterEnableAllowed — startup brings adapters online, but a wired or unknown
# client must not enable a Wi-Fi radio. Management NICs are always enabled.
function Test-SimAdapterEnableAllowed {
    param($Adapter, [string]$Phy)
    if (Test-ManagementAdapter -Adapter $Adapter) { return $true }
    if ((Get-AdapterMediaType -Adapter $Adapter) -eq 'wireless' -and $Phy -cne 'wireless') { return $false }
    return $true
}

# Test-ManagementAdapter — an adapter holding a 169.253/169.254 address is a known
# management NIC: never the sim target, never disabled by the sim. This is the address
# test, NOT the default-route NIC, because a wired default route is often the uplink.
function Test-ManagementAdapter {
    param($Adapter)
    if ($null -eq $Adapter) { return $false }
    return ((Get-AdapterMediaType -Adapter $Adapter) -eq 'ethernet' -and (Test-ApipaAdapter -Adapter $Adapter))
}

# Test-SimTransportAvailable — presence-only readiness for the current sim_phy, the same
# rule as the Linux sim_transport_available helper. wireless needs a non-empty
# Get-WlanAdapter, ethernet a non-empty Get-EthAdapter; any other phy (unknown or
# invalid) is unavailable. It reads $script:sim_phy and changes no state: the selectors
# return names only. No carrier, DHCP, gateway, route or enabled-state checks.
function Test-SimTransportAvailable {
    switch ($script:sim_phy) {
        'wireless' { return [bool](Get-WlanAdapter) }
        'ethernet' { return [bool](Get-EthAdapter) }
        default { return $false }
    }
}
# Standard sim scripts that Run-Simulation launches. Discovery and stop match the exact
# full path of each one (the invoke token below), never a substring of a command line.
# www_traffic is included because Run-Simulation launches it too.
$script:StandardSimScripts = @(
    'dns_fail.ps1','dns_latency.ps1','dhcp_fail.ps1','collab.ps1','iperf.ps1','download.ps1',
    'ping_test.ps1','www_traffic.ps1','www_discover.ps1','rogue_dns.ps1','rogue_dns_burst.ps1'
)

# Return the exact command-line fragment Run-Simulation writes for one script:
# ". '<full path>'", with single quotes in the path doubled.
function Get-StandardSimInvokeToken {
    param([string]$ScriptRoot, [string]$ScriptName)
    $path = Join-Path $ScriptRoot $ScriptName
    return ". '" + ($path -replace "'", "''") + "'"
}

# True when the command line really INVOKES the token, the way Run-Simulation writes it:
# the token starts the -Command text or follows "; ", and ends the line, a ";" or the
# " -Phy" argument. A token that is merely quoted or logged inside other text (for
# example after a quote or an echo) does not match. Literal, case-insensitive.
function Test-StandardSimInvocation {
    param([string]$CommandLine, [string]$Token)
    $pattern = '(?:\s-Command\s+|;\s+)' + [regex]::Escape($Token) + '(?:$|\s+-Phy\s|;)'
    return [regex]::IsMatch($CommandLine, $pattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
}

# Return the standard sim worker roots and their process tree, from ONE Win32_Process
# snapshot. A root is a powershell.exe/pwsh.exe whose command line contains the exact
# invoke token. The tree is the roots' descendants by ParentProcessId. A child that
# is created before its parent is skipped, because that means the parent PID was
# reused. This shell and its ancestors are never returned. OnlyScript limits the roots
# to one script name.
function Get-StandardSimTree {
    param([string]$ScriptRoot, [string]$OnlyScript = '')
    $procs = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $names = if ($OnlyScript) { @($OnlyScript) } else { @($script:StandardSimScripts) }
    $tokens = @($names | ForEach-Object { Get-StandardSimInvokeToken -ScriptRoot $ScriptRoot -ScriptName $_ })
    $byId = @{}
    foreach ($p in $procs) { $byId[[int]$p.ProcessId] = $p }
    # Protect this shell and its ancestors, so the orchestrator is never a target.
    $protected = @{}
    $cur = [int]$PID
    while ($cur -and $byId.ContainsKey($cur) -and -not $protected.ContainsKey($cur)) {
        $protected[$cur] = $true
        $cur = [int]$byId[$cur].ParentProcessId
    }
    $roots = @()
    foreach ($p in $procs) {
        if ($p.Name -notin @('powershell.exe', 'pwsh.exe')) { continue }
        if ($protected.ContainsKey([int]$p.ProcessId) -or -not $p.CommandLine) { continue }
        foreach ($token in $tokens) {
            if (Test-StandardSimInvocation -CommandLine $p.CommandLine -Token $token) { $roots += $p; break }
        }
    }
    # Breadth-first descendants by ParentProcessId, with the PID-reuse guard.
    $tree = @{}
    $queue = New-Object System.Collections.Queue
    foreach ($r in $roots) { $tree[[int]$r.ProcessId] = $r; $queue.Enqueue($r) }
    while ($queue.Count -gt 0) {
        $parent = $queue.Dequeue()
        foreach ($c in $procs) {
            $cid = [int]$c.ProcessId
            if ([int]$c.ParentProcessId -ne [int]$parent.ProcessId -or $tree.ContainsKey($cid) -or $protected.ContainsKey($cid)) { continue }
            if ($c.CreationDate -lt $parent.CreationDate) { continue }
            $tree[$cid] = $c
            $queue.Enqueue($c)
        }
    }
    return @($tree.Values)
}

# Stop every standard sim tree by EXPLICIT guarded IDs, deepest first. There is no
# taskkill /T: it would re-enumerate children and kill a reused-parent-ID process the
# tree guard excluded. Each kill is preceded by a fresh PID + creation-time check, so a
# reused PID is never killed. One verify-and-retry pass follows. Returns $true when
# nothing remains, otherwise logs the survivors (or the error) and returns $false. It
# never throws: a status report must still publish.
function Stop-StandardSims {
    param([string]$ScriptRoot)
    try {
        $tree = @(Get-StandardSimTree -ScriptRoot $ScriptRoot)
        if ($tree.Count -eq 0) { return $true }
        # Depth = how many tree members are above it; deeper members go first.
        $byId = @{}
        foreach ($m in $tree) { $byId[[int]$m.ProcessId] = $m }
        $ordered = @($tree | Sort-Object -Descending {
            $d = 0; $c = $_
            while ($byId.ContainsKey([int]$c.ParentProcessId) -and $d -lt 64) { $d++; $c = $byId[[int]$c.ParentProcessId] }
            $d
        })
        for ($attempt = 0; $attempt -lt 2; $attempt++) {
            foreach ($m in $ordered) {
                if (@(Get-StandardSimSurvivors -Members @($m)).Count -eq 0) { continue }
                & taskkill /PID ([int]$m.ProcessId) /F | Out-Null
            }
            if (@(Get-StandardSimSurvivors -Members $tree).Count -eq 0) { return $true }
        }
        $left = @(Get-StandardSimSurvivors -Members $tree | ForEach-Object { [int]$_.ProcessId })
        Write-SimLog "standard sims still running after stop: $($left -join ',')"
        return $false
    } catch {
        Write-SimLog "standard sims: stop failed: $($_.Exception.Message)"
        return $false
    }
}

# Return the members that are still running on a fresh snapshot. A match needs the same
# PID and the same creation time, so a reused PID is not counted.
function Get-StandardSimSurvivors {
    param([object[]]$Members)
    $now = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $found = @()
    foreach ($m in $Members) {
        $hit = $now | Where-Object { [int]$_.ProcessId -eq [int]$m.ProcessId -and $_.CreationDate -eq $m.CreationDate }
        if ($hit) { $found += $m }
    }
    return $found
}
function Get-DefaultRouteIfIndex {
    $r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
         Where-Object { $_.NextHop -and $_.NextHop -ne '0.0.0.0' } |
         Sort-Object RouteMetric | Select-Object -First 1
    if ($r) { $r.InterfaceIndex } else { $null }
}
function Get-PhyType {
    $idx = Get-DefaultRouteIfIndex
    if ($null -eq $idx) { return 'unknown' }
    # never classify off an APIPA-only (169.254) interface
    $hasReal = Get-NetIPAddress -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
               Where-Object { $_.IPAddress -notmatch '^169\.25[34]\.' }
    if (-not $hasReal) { return 'unknown' }
    $ad = Get-NetAdapter -InterfaceIndex $idx -ErrorAction SilentlyContinue
    if (-not $ad) { return 'unknown' }
    # Same classifier as Get-WlanAdapter / Get-EthAdapter (metadata, not names).
    $media = Get-AdapterMediaType -Adapter $ad
    if ($media -eq 'wireless') { return (Get-WifiStandard) }
    if ($media -eq 'ethernet') { return 'ethernet' }
    return 'unknown'
}
# Negotiated 802.11 standard from `netsh wlan show interfaces` (Radio type row).
function Get-WifiStandard {
    try {
        $out = netsh wlan show interfaces 2>$null
        $radio = ($out | Select-String -Pattern 'Radio type\s*:\s*(.+)$')
        if ($radio) {
            $rt = $radio.Matches[0].Groups[1].Value.Trim()
            switch -Regex ($rt) {
                '802\.11ax' { return '802.11ax' }
                '802\.11ac' { return '802.11ac' }
                '802\.11n'  { return '802.11n'  }
                '802\.11g'  { return '802.11g'  }
                '802\.11a'  { return '802.11a'  }
                '802\.11b'  { return '802.11b'  }
                default     { return 'wireless' }
            }
        }
    } catch {}
    'wireless'
}

# ── per-user override ────────────────────────────────────────────────────────
# CS_OVERRIDE_KEYS mirrors common.sh exactly (the SUPERSET). Apply-SimOverride
# reads the [$username] section (get_value) and, when set, overrides the
# bucket/global value in the caller's scope. Requires ini-parser.ps1 +
# $global:iniConfig populated and $username set (Get-SimUsername).
$script:CS_OVERRIDE_KEYS = @(
    'kill_switch','sim_load','github_repo','repo_location','site_based_ssid','iperf_bw',
    'wsite','sim_phy','ssid','ssidpw','ssid_auth','dhcp_fail','dns_fail','dns_latency','assoc_fail','port_flap','ping_test','download','iperf',
    'www_traffic','www_discover','ssidpw_fail','auth_fail','mac_auth_fail','mac_auth_fail_mac','smb_address','ping_address',
    'rogue_dns','rogue_dns_server','rogue_dns_dhcp_interval','rogue_dns_duration','rogue_dns_browse_interval',
    'rogue_dns_burst','rogue_dns_burst_server','rogue_dns_burst_dhcp_interval','rogue_dns_burst_duration',
    'rogue_dns_burst_browse_interval','rogue_dns_burst_rate','rogue_dns_burst_max_pending','rogue_dns_burst_domains',
    'dns_bad_ip_1','dns_bad_ip_2','dns_bad_ip_3','dns_bad_record_1','dns_bad_record_2',
    'dns_bad_record_3','iperf_server','dot1x_password',
    'collab','collab_app','collab_bw','collab_time','collab_server','web_server','client_offline'
)
# Returns the override value for a key ($null when unset). Callers assign it to
# their own variable — PowerShell scoping makes an in-place declare -g awkward,
# so this is the idiomatic form: $x = Apply-SimOverride 'x' $x
function Apply-SimOverride {
    param([string]$Key, $Current)
    $u = Get-SimUsername
    $val = get_value $u $Key
    if (-not [string]::IsNullOrEmpty($val)) { return $val }
    return $Current
}
# Bulk-apply: returns a hashtable of key→effective value for every override key
# that is SET in the [$username] section (unset keys omitted). Sims merge this
# over their config.
function Get-SimOverrides {
    $u = Get-SimUsername
    $out = @{}
    foreach ($k in $script:CS_OVERRIDE_KEYS) {
        $v = get_value $u $k
        if (-not [string]::IsNullOrEmpty($v)) { $out[$k] = $v }
    }
    $out
}

# Apply the provisioned USB type last; the legacy file is data, never a script.
function Get-EffectiveSimPhy {
    param([string]$Current, [string]$Path = (Join-Path $script:ScriptsRoot 'usb-phy-override.conf'))
    $script:usb_sim_phy = ''
    $value = $Current
    if ([string]::IsNullOrEmpty($value)) { $value = 'wireless' }
    if (Test-Path -LiteralPath $Path) {
        $script:usb_sim_phy = 'unknown'
        try {
            $raw = [IO.File]::ReadAllText($Path)
        } catch [IO.IOException], [UnauthorizedAccessException] {
            Write-SimLog '[phy] unreadable USB hint; network actions disabled'
            return 'unknown'
        }
        $match = [regex]::Match($raw, '\Asim_phy=(wired|ethernet|wireless)(?:\r?\n)?\z')
        if (-not $match.Success) {
            Write-SimLog '[phy] invalid USB hint; network actions disabled'
            return 'unknown'
        }
        $value = $match.Groups[1].Value
        $script:usb_sim_phy = if ($value -ceq 'wired') { 'ethernet' } else { $value }
    }
    switch -CaseSensitive ($value) {
        'wired' { return 'ethernet' }
        'ethernet' { return 'ethernet' }
        'wireless' { return 'wireless' }
        default {
            Write-SimLog '[phy] invalid transport configuration; network actions disabled'
            return 'unknown'
        }
    }
}

# ── JSON string escaping ─────────────────────────────────────────────────────
function ConvertTo-SimJsonString {
    param([string]$Value = '')
    $v = $Value -replace '\\','\\\\'
    $v = $v -replace '"','\"'
    $v = $v -replace "`n",'\n'
    $v = $v -replace "`r",'\r'
    $v = $v -replace "`t",'\t'
    $v
}

# ── DNS flood self-throttle (gateway circuit-breaker) ────────────────────────
# Faithful port of common.sh dns_ceiling_* + gateway helpers. ONE shared ceiling
# for both DNS sims. Down-only in Phase 1 (up-probe is Phase-2 learning-mode).
# See common.sh:184-296 for the full rationale (AIMD, "I've DOSed myself" bail).
# BOOT-VOLATILE ON PURPOSE (mirrors the Linux move to /dev/shm). Kept in TEMP
# rather than C:\Scripts so it no longer survives reboots: a bail multiplies the
# rate by 0.8 EVERY time while the up-probe fires on only ~1 in 5 clean bursts,
# so a persisted ceiling made the ratchet effectively one-way and a client that
# had a bad period never returned to the configured rate.
#
# Windows does NOT clear TEMP at boot the way tmpfs does, so volatility is not
# free here -- Reset-DnsCeilingOnBoot below does it explicitly, comparing against
# last boot time. The legacy C:\Scripts copy is removed rather than migrated:
# carrying its value forward would preserve exactly the state we are discarding.
$script:DNS_CEILING_FILE = Join-Path $env:TEMP 'dns_ceiling.state'
$script:DNS_CEILING_FILE_LEGACY = Join-Path $script:ScriptsRoot 'dns_ceiling.state'
$script:DNS_CEILING_BOOT_MARK   = Join-Path $env:TEMP 'dns_ceiling.boot'
$script:DNS_RATE_FLOOR   = 0
$script:DNS_UPPROBE_EVERY = 5

function Reset-DnsCeilingOnBoot {
    # Clear the ceiling once per boot. A marker holding the last-seen boot time
    # is compared with the current one; when they differ this is a new boot and
    # the ceiling is discarded, so the client starts every boot at its CONFIGURED
    # rate. Cheap enough to call from any entry point, and idempotent within a
    # boot (the marker is only rewritten when the boot time actually changes).
    try {
        # Drop the pre-TEMP copy wherever we find it — never migrated.
        if (Test-Path -LiteralPath $script:DNS_CEILING_FILE_LEGACY) {
            Remove-Item -LiteralPath $script:DNS_CEILING_FILE_LEGACY -Force -ErrorAction SilentlyContinue
        }
        $boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime.ToString('o')
        $seen = $null
        if (Test-Path -LiteralPath $script:DNS_CEILING_BOOT_MARK) {
            $seen = (Get-Content -LiteralPath $script:DNS_CEILING_BOOT_MARK -ErrorAction SilentlyContinue |
                     Select-Object -First 1)
        }
        if ($seen -ne $boot) {
            Remove-Item -LiteralPath $script:DNS_CEILING_FILE -Force -ErrorAction SilentlyContinue
            Set-Content -LiteralPath $script:DNS_CEILING_BOOT_MARK -Value $boot -ErrorAction SilentlyContinue
        }
    } catch {
        # Never fatal: a client that cannot determine boot time keeps whatever
        # ceiling it has rather than losing the throttle entirely.
    }
}

function Get-DnsDefaultGateway {
    $r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
         Where-Object { $_.NextHop -and $_.NextHop -ne '0.0.0.0' } |
         Sort-Object RouteMetric | Select-Object -First 1
    if ($r) { $r.NextHop } else { '' }
}
# [simulation] gw_ping_timeout_s — per-ping gateway ICMP timeout in seconds
# (default 4). Mirror of common.sh gw_ping_timeout_s: under load the gateway RTT
# climbs past ~1.5s, so a short timeout reads a slow-but-alive gateway as dead.
function Get-GwPingTimeoutSec {
    $t = get_value 'simulation' 'gw_ping_timeout_s'
    if ($t -match '^[0-9]+$') { return [int]$t }
    return 4
}
# Gateway UP? Send 5 pings; UP if ANY replies. Uses .NET Ping for a real per-ping
# timeout (Test-Connection on PS 5.1 has no timeout knob). One slow/dropped echo
# under load never reads as down — the flood keeps firing while the gateway is alive.
function Test-DnsGatewayAlive {
    param([string]$Gw)
    if ([string]::IsNullOrEmpty($Gw)) { return $false }
    $timeoutMs = (Get-GwPingTimeoutSec) * 1000
    try {
        $p = New-Object System.Net.NetworkInformation.Ping
        for ($i = 0; $i -lt 5; $i++) {
            try { if ($p.Send($Gw, $timeoutMs).Status -eq 'Success') { return $true } } catch { }
            Start-Sleep -Milliseconds 300
        }
        return $false
    } catch { return $false }
}
# "Really offline?" — a SECOND independent 5-ping round; offline ONLY when all miss.
# Paired with Test-DnsGatewayAlive in the bail condition, a down verdict needs
# 10/10 loss across two rounds = a real outage, not a high-RTT blip.
function Test-DnsGatewayConfirmedDown {
    param([string]$Gw)
    if ([string]::IsNullOrEmpty($Gw)) { return $true }
    return -not (Test-DnsGatewayAlive $Gw)
}
# RECOVERY HOLD: gateway STABLY up = N consecutive single pings all reply, ~gap apart.
function Test-DnsGatewayStable {
    param([string]$Gw, [int]$N = 4, [int]$Gap = 2)
    if ([string]::IsNullOrEmpty($Gw)) { return $false }
    for ($i = 0; $i -lt $N; $i++) {
        if (-not (Test-DnsGatewayAlive $Gw)) { return $false }
        if ($i -lt ($N - 1)) { Start-Sleep -Seconds $Gap }
    }
    return $true
}
function Get-DnsCeilingSaved {
    if (Test-Path -LiteralPath $script:DNS_CEILING_FILE) {
        $s = (Get-Content -LiteralPath $script:DNS_CEILING_FILE -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($s -match '^[0-9]+$') { return [int]$s }
    }
    return $null
}
# Effective per-burst rate = min(configured target, persisted self-throttle).
# >= 0 so a persisted ceiling of 0 (sidelined client) is HONORED.
function Get-DnsCeilingRate {
    param([int]$Configured)
    # Discard a ceiling left over from a previous boot before reading it, so the
    # first burst after a reboot runs at the CONFIGURED rate. Done here rather
    # than in each sim script so every caller gets it (matches Linux, where the
    # legacy cleanup lives in _dns_ceiling_saved).
    Reset-DnsCeilingOnBoot
    $saved = Get-DnsCeilingSaved
    if ($null -ne $saved -and $saved -ge 0 -and $saved -lt $Configured) { return $saved }
    return $Configured
}
function Set-DnsCeiling {
    param([int]$Rate)
    try { Set-Content -LiteralPath $script:DNS_CEILING_FILE -Value ([string]$Rate) -ErrorAction SilentlyContinue } catch {}
}
# AIMD multiplicative DECREASE: persist (rate * 0.8), floored; returns new rate.
function Invoke-DnsCeilingPenalize {
    param([int]$Achieved)
    $next = [int][math]::Floor($Achieved * 0.8)
    if ($next -lt $script:DNS_RATE_FLOOR) { $next = $script:DNS_RATE_FLOOR }
    Set-DnsCeiling $next
    return $next
}
# Phase-2 additive up-probe: nudge ~+20% while throttled below target; clears the
# throttle when it reaches the target. Returns next rate.
function Invoke-DnsCeilingUpprobe {
    param([int]$Cur, [int]$Configured)
    $next = [int][math]::Floor($Cur * 1.2 + 1)
    if ($next -ge $Configured) { Reset-DnsCeiling; return $Configured }
    Set-DnsCeiling $next
    return $next
}
# Drop the self-throttle entirely — back to the CONFIGURED rate. Clears the
# legacy C:\Scripts path too, so calling this on a client that has not yet had
# that copy removed still fully resets it (mirrors dns_ceiling_reset).
function Reset-DnsCeiling {
    try { Remove-Item -LiteralPath $script:DNS_CEILING_FILE -Force -ErrorAction SilentlyContinue } catch {}
    try { Remove-Item -LiteralPath $script:DNS_CEILING_FILE_LEGACY -Force -ErrorAction SilentlyContinue } catch {}
}

# ── DNS-latency server selection (self-healing) ──────────────────────────────
# Faithful port of common.sh dns_lat_* (:298-348). Keeps a POOL of servers and
# uses ONE confirmed slow (>= threshold), rotating to the next when the current
# drops below threshold. A TIMEOUT counts as slow (kept); only a FAST response
# rotates. Persists the current so a good one STICKS.
$script:DNS_LAT_STATE_FILE = Join-Path $script:ScriptsRoot 'dns_latency_server.state'
$script:DNS_LAT_MAX_PROBES = 10

function Get-DnsLatThresholdMs {
    $t = get_value 'simulation' 'dns_latency_threshold_ms'
    if ($t -match '^[0-9]+$') { return [int]$t }
    return 500
}
function Get-DnsLatRecheckS {
    $s = get_value 'simulation' 'dns_latency_recheck_s'
    if ($s -match '^[0-9]+$') { return [int]$s }
    return 30
}
# Wall-clock ms of ONE lookup against $Server (record $Record). A fast answer
# reads < threshold; a slow answer OR a ~1s timeout both read high (both keep the
# server) — mirrors common.sh dns_lat_probe_ms (dig +time=1 +tries=1).
function Measure-DnsLatProbeMs {
    param([string]$Server, [string]$Record = 'example.com')
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        Resolve-DnsName -Name $Record -Server $Server -Type A -QuickTimeout -DnsOnly -ErrorAction SilentlyContinue | Out-Null
    } catch {}
    $sw.Stop()
    [int]$sw.ElapsedMilliseconds
}
# True when $Server's lookups are still slow enough (>= threshold) to feed the alert.
function Test-DnsLatOk {
    param([string]$Server, [string]$Record = 'example.com')
    if ([string]::IsNullOrEmpty($Server)) { return $false }
    return ((Measure-DnsLatProbeMs $Server $Record) -ge (Get-DnsLatThresholdMs))
}
function Get-DnsLatSaved {
    if (Test-Path -LiteralPath $script:DNS_LAT_STATE_FILE) {
        $v = (Get-Content -LiteralPath $script:DNS_LAT_STATE_FILE -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($v) { return ($v -replace '[\r\n\s]', '') }
    }
    return ''
}
function Set-DnsLatSaved {
    param([string]$Server)
    try { Set-Content -LiteralPath $script:DNS_LAT_STATE_FILE -Value $Server -ErrorAction SilentlyContinue } catch {}
}
# Pick a server from $Pool whose lookups clear the threshold. Starts from the
# persisted current (STICKS), then walks the rest (capped). Persists + returns the
# chosen server; if none clears, keeps current (else first) best-effort.
function Select-DnsLatServer {
    param([string]$Record, [string[]]$Pool)
    if (-not $Pool -or $Pool.Count -eq 0) { return '' }
    $cur = Get-DnsLatSaved
    $ordered = New-Object System.Collections.Generic.List[string]
    if ($cur) { foreach ($s in $Pool) { if ($s -eq $cur) { $ordered.Add($s) } } }
    foreach ($s in $Pool) { if ($s -ne $cur) { $ordered.Add($s) } }
    $n = 0
    foreach ($s in $ordered) {
        if ($n -ge $script:DNS_LAT_MAX_PROBES) { break }
        $n++
        if (Test-DnsLatOk $s $Record) { Set-DnsLatSaved $s; return $s }
    }
    $best = if ($cur) { $cur } else { $Pool[0] }
    Set-DnsLatSaved $best
    return $best
}

# ── Keep the sim VM awake + un-blanked ───────────────────────────────────────
# Sleep / monitor-off / hibernate DISABLED (machine-wide, persistent via powercfg)
# and the SCREEN SAVER off (per-user registry — powercfg does NOT control the
# saver). Idempotent, so install.ps1 (once), update.ps1 (every cycle — self-heals
# a GPO/user reset) and startup.ps1 (each logon) all call it. Windows-specific
# (Linux does the equivalent via xset/desktop in its startup path).
function Set-NoSleepNoScreensaver {
    try {
        powercfg /change standby-timeout-ac 0 2>$null | Out-Null
        powercfg /change standby-timeout-dc 0 2>$null | Out-Null
        powercfg /change monitor-timeout-ac 0 2>$null | Out-Null
        powercfg /change monitor-timeout-dc 0 2>$null | Out-Null
        powercfg /change disk-timeout-ac 0    2>$null | Out-Null
        powercfg /change disk-timeout-dc 0    2>$null | Out-Null
        powercfg /hibernate off               2>$null | Out-Null
    } catch { }
    # Screen saver off for the RUNNING user (HKCU) + the .DEFAULT hive (login
    # screen + fresh profiles). ScreenSaveActive=0 disables it; clearing
    # SCRNSAVE.EXE removes the configured saver so nothing can re-arm it.
    foreach ($p in @('HKCU:\Control Panel\Desktop',
                     'Registry::HKEY_USERS\.DEFAULT\Control Panel\Desktop')) {
        try {
            if (-not (Test-Path $p)) { New-Item -Path $p -Force | Out-Null }
            Set-ItemProperty -Path $p -Name 'ScreenSaveActive'    -Value '0' -ErrorAction SilentlyContinue
            Set-ItemProperty -Path $p -Name 'ScreenSaveTimeOut'   -Value '0' -ErrorAction SilentlyContinue
            Set-ItemProperty -Path $p -Name 'ScreenSaverIsSecure' -Value '0' -ErrorAction SilentlyContinue
            Remove-ItemProperty -Path $p -Name 'SCRNSAVE.EXE' -ErrorAction SilentlyContinue
        } catch { }
    }
}
