"""Windows adapter classification, Wi-Fi gating and management-NIC protection.

The real PowerShell functions are extracted from clients/windows and run under
mocked Get-NetAdapter / Get-NetIPAddress / Get-NetRoute / Connect-WifiPsk, so the
tests check behaviour, not text. Skips when PowerShell is not installed (run on
Windows, or on Linux CI with pwsh), the same way the wifi profile XML tests do.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WINDOWS = Path(__file__).resolve().parents[2] / "clients/windows"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

FUNCTIONS = {
    "common.ps1": [
        "Get-AdapterMediaType", "Test-ApipaAdapter", "Select-SimAdapter",
        "Get-WlanAdapter", "Get-EthAdapter", "Get-DefaultRouteIfIndex",
        "Test-ManagementAdapter", "Test-SimAdapterEnableAllowed", "Get-PhyType", "Get-EffectiveSimPhy",
        "Test-SimTransportAvailable",
    ],
    "network_common.ps1": ["Get-WifiAdapter", "Get-EthernetAdapter", "Test-WifiAllowed"],
    "simulation.ps1": ["Connect-Wifi", "Manage-Connection", "Get-AdapterInventory", "Send-Status"],
}

# Hardware metadata shapes. Names are deliberately NOT used by the classifier, so a
# test NIC's name is free to mislead.
WIFI = dict(media="Native 802.11", phy="Native 802.11", ndis=9)
ETH = dict(media="802.3", phy="802.3", ndis=14)

# Mocks for the Windows cmdlets and the sim's side effects. They record every
# enable, disable and connect attempt so tests can assert "no radio mutation".
PRELUDE = r"""
$ErrorActionPreference = 'Continue'
$script:calls = New-Object System.Collections.ArrayList
function Write-SimDebug { param([string]$Message) }
function Write-SimLog { param([string]$Message) [void]$script:calls.Add('log') }
function Start-Sleep { param($Seconds, $Milliseconds) }
# The process-table stop is covered by test_standard_sim_lifecycle; here it is a no-op.
function Stop-StandardSims { param($ScriptRoot) $true }
function Get-TargetSsid { 'lab' }
function Get-WifiStandard { '802.11ax' }
function Connect-WifiPsk { [void]$script:calls.Add('connect'); $true }
function Enable-NetAdapter { [CmdletBinding()] param([string]$Name, $Confirm) [void]$script:calls.Add("enable:$Name") }
function Disable-NetAdapter { [CmdletBinding()] param([string]$Name, $Confirm) [void]$script:calls.Add("disable:$Name") }
function Get-NetAdapter {
    [CmdletBinding()] param([string]$Name, [int]$InterfaceIndex, [switch]$Physical)
    $filter = $PSBoundParameters.ContainsKey('InterfaceIndex')
    $script:adapters | Where-Object { -not $filter -or $_.ifIndex -eq $InterfaceIndex }
}
function Get-NetIPAddress {
    [CmdletBinding()] param([int]$InterfaceIndex, [string]$AddressFamily)
    $script:ips | Where-Object { $_.ifIndex -eq $InterfaceIndex }
}
function Get-NetRoute { [CmdletBinding()] param([string]$DestinationPrefix) $script:routes }
"""


def _function(source: str, name: str) -> str:
    """Return one top-level PowerShell function (from its line to the closing brace)."""
    match = re.search(rf"^function {re.escape(name)} \{{\n.*?^\}}\n", source, re.S | re.M)
    assert match, name
    return match.group(0)


@pytest.mark.parametrize("filename", ["simulation.ps1", "startup.ps1", "dashboard.ps1", "dhcp_fail.ps1"])
def test_complete_orchestrator_parses(tmp_path, filename):
    """Whole scripts must parse, not just the individual extracted helpers."""
    path = str(WINDOWS / filename).replace("'", "''")
    body = ("$tokens=$null; $parseErrors=$null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{path}',"
            "[ref]$tokens,[ref]$parseErrors); ")
    assert _run(tmp_path, body + _emit("errors = @($parseErrors | ForEach-Object { $_.Message })"))["errors"] == []


@pytest.mark.parametrize("content,current,expected", [
    (None, "wired", "ethernet"), (None, "wireless", "wireless"),
    (b"sim_phy=wired\n", "wireless", "ethernet"),
    (b"sim_phy=ethernet\n", "wireless", "ethernet"),
    (b"sim_phy=wireless\r\n", "ethernet", "wireless"),
    (b"", "wireless", "unknown"), (b"sim_phy=other\n", "wireless", "unknown"),
    (b"sim_phy=wired\0", "wireless", "unknown"),
    (b"sim_phy=wireless\n\n", "wireless", "unknown"),
    (b"sim_phy=wireless\nsim_phy=wired\n", "wireless", "unknown"),
    (b"sim_phy=$(throw 'executed')\n", "wireless", "unknown"),
])
def test_effective_usb_phy_is_data_and_wins_on_refresh(tmp_path, content, current, expected):
    """Every refresh applies the USB flag after server/user intent, without execution."""
    hint = tmp_path / "usb-phy-override.conf"
    if content is not None:
        hint.write_bytes(content)
    quoted = str(hint).replace("'", "''")
    call = f"(Get-EffectiveSimPhy -Current '{current}' -Path '{quoted}')"
    out = _run(tmp_path, _emit(f"result = @({call}; {call})"))
    assert out["result"] == [expected, expected]
    assert bool(out["calls"]) is (expected == "unknown")


@pytest.mark.parametrize("phy,has_radio", [("ethernet", True), ("wireless", False),
                                          ("unknown", True)])
@pytest.mark.parametrize("file,function", [
    ("connect_psk.ps1", "Connect-WifiPsk"),
    ("connect_psk.ps1", "Connect-WifiPskFail"),
    ("connect_open.ps1", "Connect-WifiOpen"),
    ("connect_1x.ps1", "Connect-Wifi1x"),
    ("connect_1x.ps1", "Connect-Wifi1xFail"),
])
def test_direct_auth_helpers_cannot_bypass_media_gate(tmp_path, phy, has_radio, file, function):
    """Direct PSK/open/1X paths return before profile, radio, or credential operations."""
    actual = _function((WINDOWS / file).read_text(), function)
    body = actual + f"$script:sim_phy='{phy}'; $script:ReconnectFails=3\n"
    body += _emit(f"result = [bool]({function}); failures = $script:ReconnectFails")
    adapters = [_adapter("Radio", 2, **WIFI)] if has_radio else []
    out = _run(tmp_path, body, adapters=adapters)
    assert out["result"] is False
    assert out["failures"] == 3
    assert out["calls"] == []


@pytest.mark.parametrize("tag,expected,active", [
    ("wired", "ethernet", ["dns_fail", "auth_fail"]),
    ("wireless", "wireless", ["dns_fail", "auth_fail"]),
    ("other", "unknown", []),
])
def test_real_status_payload_carries_the_resolved_usb_flag(tmp_path, tag, expected, active):
    """The Windows beacon and connection dispatcher consume the same USB hint.

    A valid tag reports its configured-on sims as active. An unknown transport
    runs no sim, so it reports none as active, while the config flags stay on.
    """
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_text(f"sim_phy={tag}\n")
    quoted = str(hint).replace("'", "''")
    body = _function((WINDOWS / "simulation.ps1").read_text(), "Send-Status")
    body += r"""
function netsh { '' }
function Invoke-WebRequest {
    [CmdletBinding()] param($Uri,$Method,$ContentType,$Body,$TimeoutSec,[switch]$UseBasicParsing)
    $script:sent = $Body | ConvertFrom-Json
}
$hostname='test-client'; $script:web_server='on'; $script:server_url='https://example.invalid'
$script:dns_fail='on'; $script:auth_fail='on'
"""
    body += f"$script:sim_phy = Get-EffectiveSimPhy -Current 'wireless' -Path '{quoted}'\n"
    body += "Send-Status -Iteration 0\n"
    body += _emit("result = $script:sent.config.usb_sim_phy; actual = $script:sim_phy; "
                  "active = @($script:sent.active_simulations); "
                  "dns = $script:sent.config.dns_fail; auth = $script:sent.config.auth_fail")
    # Matching hardware for each valid hint: presence is what makes the transport ready.
    matching = {"wired": [_adapter("Ethernet", 1, **ETH)], "wireless": [_adapter("Wi-Fi", 2, **WIFI)]}
    out = _run(tmp_path, body, adapters=matching.get(tag, []))
    assert out["result"] == out["actual"] == expected
    assert out["active"] == active
    assert out["dns"] == "on" and out["auth"] == "on"


def _adapter(name, idx, status="Up", media="802.3", phy="802.3", ndis=14,
             virtual=False, hw=True):
    """PowerShell literal for one NetAdapter-shaped object."""
    def b(flag):
        return "$true" if flag else "$false"
    return (f"[pscustomobject]@{{Name='{name}';ifIndex={idx};Status='{status}';"
            f"MediaType='{media}';PhysicalMediaType='{phy}';NdisPhysicalMedium={ndis};"
            f"Virtual={b(virtual)};HardwareInterface={b(hw)};InterfaceDescription='{name}'}}")


def _ip(idx, address):
    """PowerShell literal for one IPv4 address on an interface index."""
    return f"[pscustomobject]@{{ifIndex={idx};IPAddress='{address}'}}"


def _route(idx, nexthop="10.0.0.1"):
    """PowerShell literal for one default route."""
    return f"[pscustomobject]@{{InterfaceIndex={idx};NextHop='{nexthop}';RouteMetric=10}}"


def _emit(fields):
    """Body tail: print the given fields plus the recorded calls as one JSON object."""
    return ("[pscustomobject]@{" + fields + "; calls = @($script:calls)} "
            "| ConvertTo-Json -Compress -Depth 4")


def _script(body, adapters=(), ips=(), routes=(), phy="$null"):
    """Assemble one runnable scenario: mocks, real functions, fixtures, then the body."""
    funcs = "".join(_function((WINDOWS / f).read_text(encoding="utf-8"), n)
                    for f, names in FUNCTIONS.items() for n in names)
    return "\n".join([
        PRELUDE,
        funcs,
        f"$script:adapters = @({', '.join(adapters)})",
        f"$script:ips = @({', '.join(ips)})",
        f"$script:routes = @({', '.join(routes)})",
        f"$script:sim_phy = {phy}",
        body,
    ])


def _run(tmp_path, body, **fixtures):
    """Run one scenario in PowerShell and return its parsed JSON output."""
    if POWERSHELL is None:
        pytest.skip("PowerShell is not installed; run on Windows or Linux CI with pwsh")
    path = tmp_path / "scenario.ps1"
    path.write_text(_script(body, **fixtures), encoding="utf-8")
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(path)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


CLASSIFY = [
    ("native wireless with a wired-sounding name", dict(name="Ethernet 3", **WIFI), "wireless"),
    ("wired NIC with a Wi-Fi-sounding name", dict(name="Wi-Fi Helper", **ETH), "ethernet"),
    ("virtual switch", dict(name="vEthernet (Default Switch)", virtual=True, **ETH), "other"),
    ("cellular WWAN", dict(name="Cellular 1", media="Wireless WAN", phy="Wireless WAN", ndis=7), "other"),
    ("unknown medium without positive evidence", dict(name="Mystery", media="Unknown", phy="Unknown", ndis=0), "unknown"),
    ("unknown strings with WirelessLan NDIS", dict(name="Ethernet", media="Unknown", phy="Unknown", ndis=1), "wireless"),
    ("unknown strings with Native802_11 NDIS", dict(name="Ethernet", media="Unknown", phy="Unknown", ndis=9), "wireless"),
    ("unknown strings with 802_3 NDIS", dict(name="Wi-Fi", media="Unknown", phy="Unknown", ndis=14), "ethernet"),
    ("underscore native 802.11 spelling", dict(name="Ethernet 3", media="Native802_11", phy="Native802_11", ndis=0), "wireless"),
    ("underscore 802_3 spelling", dict(name="Wi-Fi Helper", media="802_3", phy="802_3", ndis=0), "ethernet"),
    ("no positive metadata", dict(name="Unknown 1", media="Unspecified", phy="Unspecified", ndis=0), "unknown"),
]


@pytest.mark.parametrize("label,nic,expected", CLASSIFY, ids=[c[0] for c in CLASSIFY])
def test_media_type_comes_from_metadata_not_name(tmp_path, label, nic, expected):
    """One shared classifier: hardware metadata decides, the name never does."""
    out = _run(tmp_path, _emit("result = (Get-AdapterMediaType -Adapter $script:adapters[0])"),
               adapters=[_adapter(idx=2, **nic)])
    assert out["result"] == expected


def test_wlan_picks_native_wifi_even_with_misleading_name(tmp_path):
    """Get-WlanAdapter ignores a 'Wi-Fi'-named wired NIC and returns the native 802.11 one."""
    out = _run(tmp_path, _emit("result = (Get-WlanAdapter)"),
               adapters=[_adapter("Wi-Fi Helper", 1, **ETH), _adapter("Ethernet 3", 4, **WIFI)])
    assert out["result"] == "Ethernet 3"


def test_eth_skips_up_apipa_adapter(tmp_path):
    """A live link-local (APIPA) Ethernet NIC is never the sim uplink."""
    out = _run(tmp_path, _emit("result = (Get-EthAdapter)"),
               adapters=[_adapter("Ethernet", 2, **ETH),
                         _adapter("Ethernet 2", 3, status="Disconnected", **ETH)],
               ips=[_ip(2, "169.254.10.5")])
    assert out["result"] == "Ethernet 2"


def test_disabled_management_nic_never_becomes_the_sim_target(tmp_path):
    """A Down NIC holding a 169.254 management address is excluded regardless of status."""
    out = _run(tmp_path, _emit("result = (Get-EthAdapter)"),
               adapters=[_adapter("Ethernet", 2, status="Down", **ETH),
                         _adapter("Ethernet 2", 3, status="Disconnected", **ETH)],
               ips=[_ip(2, "169.254.1.9")])
    assert out["result"] == "Ethernet 2"


def test_ordinary_down_nic_stays_eligible_for_recovery(tmp_path):
    """A Down NIC with no management address can still be picked so recovery can enable it."""
    out = _run(tmp_path, _emit("result = (Get-EthAdapter)"),
               adapters=[_adapter("Ethernet", 2, status="Down", **ETH)])
    assert out["result"] == "Ethernet"


def test_wifi_apipa_remains_eligible_for_dhcp_recovery(tmp_path):
    """A radio with a failed DHCP lease is not a wired management NIC."""
    body = _emit("wlan = (Get-WlanAdapter); wifi = (Get-WifiAdapter).Name")
    out = _run(tmp_path, body,
               adapters=[_adapter("Ethernet 3", 5, status="Up", **WIFI),
                         _adapter("Ethernet 4", 6, status="Disconnected", **WIFI)],
               ips=[_ip(5, "169.254.7.7")])
    assert out["wlan"] == "Ethernet 3"
    assert out["wifi"] == "Ethernet 3"



def test_management_is_the_apipa_address_not_the_default_route(tmp_path):
    """A wired default-route NIC without a 169.254 address is NOT management; the APIPA one is."""
    body = _emit("route_nic = [bool](Test-ManagementAdapter -Adapter $script:adapters[0]); "
                 "apipa_nic = [bool](Test-ManagementAdapter -Adapter $script:adapters[1])")
    out = _run(tmp_path, body,
               adapters=[_adapter("Ethernet", 2, **ETH), _adapter("Ethernet 3", 5, **ETH)],
               ips=[_ip(5, "169.254.9.9")],
               routes=[_route(2)])
    assert out["route_nic"] is False
    assert out["apipa_nic"] is True


@pytest.mark.parametrize("nic_phy,nic_ips,phy,expected", [
    (ETH, [], "ethernet", True),            # wired NIC, no APIPA: ordinary
    (WIFI, ["169.254.2.2"], "ethernet", False),  # failed Wi-Fi DHCP is not management
    (WIFI, [], "ethernet", False),          # wired/unknown client never enables Wi-Fi
    (WIFI, [], "unknown", False),
    (WIFI, [], "wireless", True),
    (ETH, [], "unknown", True),
], ids=["wired", "mgmt-wifi", "wired-client-wifi", "unknown-client-wifi", "wireless-wifi", "unknown-client-wired"])
def test_startup_enable_skips_wifi_on_wired_or_unknown_client(tmp_path, nic_phy, nic_ips, phy, expected):
    """Startup enables Wi-Fi only for a wireless client; management NICs are always enabled."""
    ips = [_ip(2, address) for address in nic_ips]
    out = _run(tmp_path, _emit(f"result = [bool](Test-SimAdapterEnableAllowed -Adapter $script:adapters[0] -Phy '{phy}')"),
               adapters=[_adapter("Radio", 2, **nic_phy)], ips=ips)
    assert out["result"] is expected


def test_inventory_uses_the_shared_classifier_not_the_name(tmp_path):
    """Get-AdapterInventory reports media from metadata: a misleading name does not decide it."""
    body = _emit("inv = ((@(Get-AdapterInventory)) | ForEach-Object { \"$($_.name)=$($_.media_type)\" }) -join ';'")
    out = _run(tmp_path, body,
               adapters=[_adapter("Ethernet 3", 4, **WIFI), _adapter("Wi-Fi Helper", 5, **ETH),
                         _adapter("Unidentified", 6, media="Unknown", phy="Unknown", ndis=0),
                         _adapter("Virtual", 7, virtual=True, **ETH)])
    assert out["inv"] == "Ethernet 3=wireless;Wi-Fi Helper=wired;Unidentified=unknown;Virtual=other"


@pytest.mark.parametrize("route_idx,ip,expected", [
    (2, "10.0.0.5", "ethernet"),       # wired uplink with a real address
    (2, "169.254.3.3", "unknown"),     # APIPA-only: never classify off it
    (4, "10.0.0.6", "unknown"),        # virtual default route
    (5, "10.0.0.7", "802.11ax"),       # native Wi-Fi default route
], ids=["wired", "apipa-only", "virtual", "wifi"])
def test_phy_type_uses_the_same_classifier(tmp_path, route_idx, ip, expected):
    """Get-PhyType reads the default route's adapter through the shared classifier."""
    out = _run(tmp_path, _emit("result = (Get-PhyType)"),
               adapters=[_adapter("Ethernet", 2, **ETH),
                         _adapter("vEthernet", 4, virtual=True, **ETH),
                         _adapter("Ethernet 3", 5, **WIFI)],
               ips=[_ip(route_idx, ip)],
               routes=[_route(route_idx)])
    assert out["result"] == expected


@pytest.mark.parametrize("phy,has_wifi,expected", [
    ("'ethernet'", True, False),   # wired client never gets Wi-Fi, even with a radio
    ("'wireless'", True, True),
    ("'wireless'", False, False),  # wireless PHY but no native Wi-Fi adapter
    ("'Wireless'", True, False),   # 'exactly wireless'
    ("$null", True, True),         # unset defaults to wireless
    ("''", True, True),
], ids=["ethernet", "wireless", "wireless-no-radio", "case", "unset", "blank"])
def test_wifi_allowed_needs_exact_wireless_phy_and_a_radio(tmp_path, phy, has_wifi, expected):
    adapters = [_adapter("Ethernet", 2, **ETH)]
    if has_wifi:
        adapters.append(_adapter("Ethernet 3", 5, **WIFI))
    out = _run(tmp_path, _emit("result = [bool](Test-WifiAllowed)"), adapters=adapters, phy=phy)
    assert out["result"] is expected


@pytest.mark.parametrize("has_wifi", [True, False])
def test_connect_wifi_on_wired_never_associates(tmp_path, has_wifi):
    """Connect-Wifi on a wired client returns false and never reaches the Wi-Fi connect."""
    adapters = [_adapter("Ethernet", 2, **ETH)]
    if has_wifi:
        adapters.append(_adapter("Ethernet 3", 5, **WIFI))
    out = _run(tmp_path, _emit("result = [bool](Connect-Wifi)"), adapters=adapters, phy="'ethernet'")
    assert out["result"] is False
    assert out["calls"] == []


def test_connect_wifi_on_wireless_connects(tmp_path):
    """Control case: a wireless client with a radio still reaches the Wi-Fi connect."""
    out = _run(tmp_path, _emit("result = [bool](Connect-Wifi)"),
               adapters=[_adapter("Ethernet 3", 5, **WIFI)], phy="'wireless'")
    assert out["result"] is True
    assert out["calls"] == ["connect"]


def test_manage_connection_on_wired_never_enables_or_cycles_radio(tmp_path):
    """Manage-Connection up and down both return false with no enable, disable or connect."""
    body = ("$up = [bool](Manage-Connection -Action 'up' -WaitTime 1); "
            "$down = [bool](Manage-Connection -Action 'down' -WaitTime 1); "
            + _emit("up = $up; down = $down"))
    out = _run(tmp_path, body,
               adapters=[_adapter("Ethernet", 2, **ETH), _adapter("Ethernet 3", 5, **WIFI)],
               phy="'ethernet'")
    assert out["up"] is False
    assert out["down"] is False
    assert out["calls"] == []


def test_manage_connection_on_wireless_enables_then_connects(tmp_path):
    """Control case: a wireless client's up action enables the radio and then connects."""
    out = _run(tmp_path, _emit("result = [bool](Manage-Connection -Action 'up' -WaitTime 1)"),
               adapters=[_adapter("Ethernet 3", 5, **WIFI)], phy="'wireless'")
    assert out["result"] is True
    assert out["calls"] == ["enable:Ethernet 3", "connect"]


# ---------------------------------------------------------------------------
# dhcp_fail.ps1: the child uses the PHY the parent resolved and fails closed on
# missing or invalid media. Only with no PHY and no USB hint does it keep the
# legacy wifi-first pick. The selection block is run from the real file with the
# hint path redirected into the test sandbox.
# ---------------------------------------------------------------------------

DHCP_FAIL_PS = WINDOWS / "dhcp_fail.ps1"
DHCP_HINT_LITERAL = r"'C:\Scripts\usb-phy-override.conf'"


def _dhcp_fail_selection(tmp_path, phy, hint=None):
    """Return a PowerShell body that runs dhcp_fail.ps1's adapter-selection block.

    The block is taken from the real file. Its hint path points at the sandbox, and
    `exit 1` becomes a catchable throw, so the scenario reports exited=true.
    """
    text = DHCP_FAIL_PS.read_text(encoding="utf-8")
    start = text.rfind("\n", 0, text.index("resolve the active uplink adapter")) + 1
    block = text[start:text.index("$adapter = Get-NetAdapter -Name $iface")]
    hint_file = tmp_path / "usb-phy-override.conf"
    if hint is not None:
        hint_file.write_text(hint)
    quoted = str(hint_file).replace("'", "''")
    block = block.replace(DHCP_HINT_LITERAL, f"'{quoted}'").replace("exit 1", "throw 'DHCP_FAIL_EXIT'")
    return (f"$Phy = {phy}\n$exited = $false\ntry {{\n{block}\n}} catch {{\n"
            "    if ($_.Exception.Message -ne 'DHCP_FAIL_EXIT') { throw }\n"
            "    $exited = $true\n}\n")


def _select_dhcp_adapter(tmp_path, phy, adapters, ips=(), hint=None):
    """Run the selection block with the given adapters and return iface and exited."""
    body = _dhcp_fail_selection(tmp_path, phy, hint) + _emit("iface = $iface; exited = $exited")
    return _run(tmp_path, body, adapters=adapters, ips=ips)


BOTH_ADAPTERS = [_adapter("Ethernet", 2, **ETH), _adapter("Ethernet 3", 5, **WIFI)]


@pytest.mark.parametrize("phy,iface", [("'ethernet'", "Ethernet"), ("'wireless'", "Ethernet 3")],
                         ids=["ethernet", "wireless"])
def test_dhcp_fail_explicit_phy_selects_that_media(tmp_path, phy, iface):
    """Dual-adapter box: the parent's PHY picks that adapter, not the radio first."""
    out = _select_dhcp_adapter(tmp_path, phy, BOTH_ADAPTERS)
    assert out["iface"] == iface
    assert out["exited"] is False


@pytest.mark.parametrize("phy,adapters,ips", [
    ("'ethernet'", [_adapter("Ethernet 3", 5, **WIFI)], []),   # no wired NIC
    ("'wireless'", [_adapter("Ethernet", 2, **ETH)], []),      # no radio
    ("'ethernet'", BOTH_ADAPTERS, [_ip(2, "169.254.5.5")]),    # wired NIC is management
], ids=["no-wire", "no-radio", "wire-is-management"])
def test_dhcp_fail_missing_requested_media_exits_without_fallback(tmp_path, phy, adapters, ips):
    """A requested PHY with no matching adapter exits: no other media, no management NIC."""
    out = _select_dhcp_adapter(tmp_path, phy, adapters, ips=ips)
    assert not out["iface"]
    assert out["exited"] is True


@pytest.mark.parametrize("phy", ["'bogus'", "'unknown'"])
def test_dhcp_fail_unknown_requested_phy_exits(tmp_path, phy):
    """An unknown PHY exits before any adapter is chosen, even with both media present."""
    out = _select_dhcp_adapter(tmp_path, phy, BOTH_ADAPTERS)
    assert not out["iface"]
    assert out["exited"] is True


def test_dhcp_fail_invalid_usb_hint_exits(tmp_path):
    """A malformed USB hint with no supplied PHY exits before any adapter is chosen."""
    out = _select_dhcp_adapter(tmp_path, "''", BOTH_ADAPTERS, hint="sim_phy=other\n")
    assert not out["iface"]
    assert out["exited"] is True


@pytest.mark.parametrize("phy,hint,iface", [
    ("'wireless'", "sim_phy=wired\n", "Ethernet"),
    ("'ethernet'", "sim_phy=wireless\n", "Ethernet 3"),
], ids=["wired-hint-beats-wireless", "wireless-hint-beats-ethernet"])
def test_dhcp_fail_usb_hint_wins_over_contrary_phy(tmp_path, phy, hint, iface):
    """A valid USB hint is authoritative: the real resolver overrides a contrary PHY."""
    out = _select_dhcp_adapter(tmp_path, phy, BOTH_ADAPTERS, hint=hint)
    assert out["iface"] == iface
    assert out["exited"] is False


def test_dhcp_fail_standalone_without_phy_or_hint_is_wifi_first(tmp_path):
    """Legacy standalone run (no PHY, no hint) still prefers the radio when both exist."""
    out = _select_dhcp_adapter(tmp_path, "''", BOTH_ADAPTERS)
    assert out["iface"] == "Ethernet 3"
    assert out["exited"] is False


def test_dhcp_fail_standalone_wired_only_uses_the_wired_nic(tmp_path):
    """Legacy standalone run on a wired-only box falls through to the wired NIC."""
    out = _select_dhcp_adapter(tmp_path, "''", [_adapter("Ethernet", 2, **ETH)])
    assert out["iface"] == "Ethernet"


def test_dhcp_fail_declares_phy_param_as_first_statement():
    """-Phy is the first executable statement, before the dot-sourcing lines."""
    code = [line.strip() for line in DHCP_FAIL_PS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")]
    assert code[0] == "param([string]$Phy = '')"


def test_run_simulation_passes_resolved_phy_only_to_dhcp_fail(tmp_path):
    """Run-Simulation appends -Phy for dhcp_fail.ps1 and leaves other children unchanged."""
    source = (WINDOWS / "simulation.ps1").read_text(encoding="utf-8")
    body = (_function(source, "Convert-ToSingleQuotedLiteral") + _function(source, "Run-Simulation")
            + "function Start-Process { param($FilePath, $ArgumentList, $WindowStyle)"
              " [void]$script:calls.Add([string]$ArgumentList[-1]) }\n"
            + "function Test-SimTransportAvailable { $true }\n"
            + f"$scriptRoot = '{WINDOWS}'\n$script:sim_phy = 'ethernet'\n"
              "$script:ping_address = '10.0.0.1'\n$script:iperf_server = '10.0.0.2'\n"
              "Run-Simulation -ScriptName 'dhcp_fail.ps1'\n"
              "Run-Simulation -ScriptName 'dns_fail.ps1'\n")
    out = _run(tmp_path, body + _emit("n = 0"))
    dhcp_cmd, dns_cmd = out["calls"]
    assert "dhcp_fail.ps1" in dhcp_cmd
    assert dhcp_cmd.endswith(" -Phy 'ethernet'")
    assert "-Phy" not in dns_cmd


# ── Readiness (Test-SimTransportAvailable), inventory is_management, Send-Status ──
# Presence only: a matching physical adapter is enough, with no address, route or
# carrier test. A wired management NIC (APIPA) never counts as ethernet transport.

APIPA = "169.254.10.4"


def _ready(tmp_path, phy, adapters, ips=()):
    """Return Test-SimTransportAvailable for sim_phy = phy over the given hardware."""
    body = f"$script:sim_phy = '{phy}'\n$r = [bool](Test-SimTransportAvailable)\n"
    out = _run(tmp_path, body + _emit("r = $r"), adapters=adapters, ips=ips)
    return out["r"]


@pytest.mark.parametrize("phy,adapters,ips,expected", [
    ("ethernet", [_adapter("Ethernet", 1, **ETH)], [], True),
    ("wireless", [_adapter("Wi-Fi", 2, **WIFI)], [], True),
    ("ethernet", [_adapter("Ethernet", 1, status="Disconnected", **ETH)], [], True),
    ("ethernet", [_adapter("Ethernet", 1, **ETH)], [_ip(1, "10.0.0.5")], True),
    ("wireless", [_adapter("Wi-Fi", 2, **WIFI)], [_ip(2, APIPA)], True),
    ("ethernet", [_adapter("Ethernet", 1, **ETH)], [_ip(1, APIPA)], False),
    ("ethernet", [_adapter("Wi-Fi", 2, **WIFI)], [], False),
    ("wireless", [_adapter("Ethernet", 1, **ETH)], [], False),
    ("ethernet", [], [], False),
    ("wireless", [], [], False),
    ("unknown", [_adapter("Ethernet", 1, **ETH), _adapter("Wi-Fi", 2, **WIFI)], [], False),
    ("bogus", [_adapter("Ethernet", 1, **ETH)], [], False),
])
def test_transport_readiness_is_presence_only(tmp_path, phy, adapters, ips, expected):
    """Matching physical hardware is ready; management-only, mismatched, missing or unknown is not."""
    assert _ready(tmp_path, phy, adapters, ips) is expected


def test_transport_readiness_does_not_mutate_adapters_or_globals(tmp_path):
    """The check only reads: no enable or disable call, and sim_phy is left unchanged."""
    body = ("$script:sim_phy = 'wireless'\n"
            "$r = [bool](Test-SimTransportAvailable)\n"
            "$after = $script:sim_phy\n")
    out = _run(tmp_path, body + _emit("r = $r; after = $after"),
               adapters=[_adapter("Wi-Fi", 2, **WIFI)])
    assert out["r"] is True and out["after"] == "wireless"
    assert not any(c.startswith(("enable:", "disable:")) for c in out["calls"])


def test_inventory_is_management_false_for_wired_nic_without_apipa(tmp_path):
    """A wired NIC with no APIPA address is not management. The APIPA cases are in the next test."""
    body = "$inv = @(Get-AdapterInventory)\n"
    out = _run(tmp_path, body + _emit("inv = $inv"), adapters=[_adapter("Ethernet", 1, **ETH)], ips=())
    assert out["inv"][0]["is_management"] is False


@pytest.mark.parametrize("name,adapter,ip,media,mgmt", [
    ("Ethernet", _adapter("Ethernet", 1, **ETH), _ip(1, APIPA), "wired", True),
    ("Ethernet", _adapter("Ethernet", 1, **ETH), _ip(1, "169.253.5.5"), "wired", True),
    ("Ethernet", _adapter("Ethernet", 1, **ETH), _ip(1, "10.0.0.5"), "wired", False),
    ("Wi-Fi", _adapter("Wi-Fi", 2, **WIFI), _ip(2, APIPA), "wireless", False),
])
def test_inventory_is_management_keeps_truthful_media_type(tmp_path, name, adapter, ip, media, mgmt):
    """is_management is additive: media_type stays truthful and wireless APIPA is never management."""
    out = _run(tmp_path, "$inv = @(Get-AdapterInventory)\n" + _emit("inv = $inv"),
               adapters=[adapter], ips=[ip])
    entry = out["inv"][0]
    assert entry["media_type"] == media
    assert entry["is_management"] is mgmt


PRELUDE_STATUS = r"""
$script:posted = $null
function netsh { }
function Invoke-WebRequest {
    [CmdletBinding()] param($Uri, $Method, $ContentType, $Body, $TimeoutSec, [switch]$UseBasicParsing)
    $script:posted = ConvertFrom-Json $Body
}
"""


def _status(tmp_path, phy, sims, adapters, ips=()):
    """Run the real Send-Status and return the payload it posted."""
    body = (PRELUDE_STATUS
            + "$script:web_server = 'on'\n$script:server_url = 'https://example.invalid'\n"
            + "$hostname = 'h'\n$script:simulation_id = 's1'\n"
            + f"$script:sim_phy = '{phy}'\n"
            + "".join(f"$script:{s} = 'on'\n" for s in sims)
            + "Send-Status -Iteration 0\n")
    out = _run(tmp_path, body + _emit("posted = $script:posted"),
               adapters=adapters, ips=ips)
    return out["posted"]


@pytest.mark.parametrize("phy,adapters,ips,ready", [
    ("ethernet", [_adapter("Ethernet", 1, **ETH)], [], True),
    ("ethernet", [_adapter("Ethernet", 1, status="Disconnected", **ETH)], [], True),
    ("wireless", [_adapter("Wi-Fi", 2, **WIFI)], [_ip(2, APIPA)], True),
    ("ethernet", [_adapter("Ethernet", 1, **ETH)], [_ip(1, APIPA)], False),
    ("ethernet", [_adapter("Wi-Fi", 2, **WIFI)], [], False),
    ("wireless", [_adapter("Ethernet", 1, **ETH)], [], False),
    ("ethernet", [], [], False),
])
def test_status_reports_readiness_and_gates_active(tmp_path, phy, adapters, ips, ready):
    """Send-Status reports a bool ready flag and lists configured-on sims only when ready."""
    posted = _status(tmp_path, phy, ["dns_fail", "auth_fail"], adapters, ips)
    assert posted["config"]["sim_transport_ready"] is ready
    assert posted["config"]["dns_fail"] == "on" and posted["config"]["auth_fail"] == "on"
    assert posted["config"]["sim_phy"] == phy
    if ready:
        assert sorted(posted["active_simulations"]) == ["auth_fail", "dns_fail"]
    else:
        assert posted["active_simulations"] == []


def test_status_adapters_carry_is_management_for_the_hub(tmp_path):
    """The posted adapter inventory carries the additive is_management boolean."""
    posted = _status(tmp_path, "ethernet", [], [_adapter("Ethernet", 1, **ETH)], [_ip(1, APIPA)])
    adapter = posted["adapters"][0]
    assert adapter["media_type"] == "wired"
    assert adapter["is_management"] is True


def test_outer_guard_blocks_missing_transport_before_connect():
    """Source wiring: the outer guard covers unknown or missing hardware before any Wi-Fi work."""
    text = (WINDOWS / "simulation.ps1").read_text(encoding="utf-8")
    guard = text.index("-not (Test-SimTransportAvailable)")
    connect = text.index("[void](Connect-Wifi)")
    assert guard < connect
    assert "Start-Sleep -Seconds 60" in text[guard:guard + 400]


def test_inner_loop_rechecks_transport_before_gateway_and_connect():
    """Source wiring: the inner loop rechecks after the rapid update, before gateway or connect work."""
    text = (WINDOWS / "simulation.ps1").read_text(encoding="utf-8")
    rapid = text.index(". 'C:\\Scripts\\update.ps1'", text.index("for ($z = 1"))
    recheck = text.index("if (-not (Test-SimTransportAvailable))", rapid)
    gateway = text.index("$gateway = Get-DefaultGateway", rapid)
    assert rapid < recheck < gateway
    window = text[recheck:recheck + 400]
    assert "Send-Status" in window and "Start-Sleep -Seconds 10" in window and "break" in window
    # Both caller globals are reselected after the successful check and before gateway work.
    reselect = text[recheck:gateway]
    assert "$wladapter = Get-WifiAdapter" in reselect and "$eadapter = Get-EthernetAdapter" in reselect
