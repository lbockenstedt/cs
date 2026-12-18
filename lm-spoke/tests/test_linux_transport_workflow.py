"""Linux transport guards for Client-Sim.

Wi-Fi is touched only when the sim's intent is exactly "wireless" and a real
wireless adapter is present. Wired, unknown and no-radio clients must not scan,
associate, cycle the radio, change a profile or count a reconnect failure, and
a management link (169.253.* or 169.254.*) must never be shut down.

Runtime checks execute the bash helpers with mocked nmcli/ip/sudo/rfkill on
PATH. The full orchestrator (simulation.sh) is too heavy to run here, so its
wiring is checked from source text.
"""

import pathlib
import json
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

LINUX = pathlib.Path(__file__).resolve().parents[2] / "clients" / "linux"

# Authoritative producer matrix. A USB hint file wins when present; without one
# the configured [simulation] sim_phy decides. Columns: USB file tag (None = no
# file), configured sim_phy, expected effective sim_phy, expected usb_sim_phy,
# expected active_simulations.
PHY_CASES = [
    ("wired", "wireless", "ethernet", "ethernet", ["dns_fail", "auth_fail"]),
    ("wireless", "wired", "wireless", "wireless", ["dns_fail", "auth_fail"]),
    ("other", "wireless", "unknown", "unknown", []),
    (None, "wireless", "wireless", "", ["dns_fail", "auth_fail"]),
    (None, "ethernet", "ethernet", "", ["dns_fail", "auth_fail"]),
    (None, "unknown", "unknown", "", []),
    (None, "bogus", "unknown", "", []),
]


def _media_ok_on(payload, sim_id):
    """Feed a captured producer payload (its real adapters AND config) to the engine gate."""
    src = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from sim_quota_engine import SimQuotaEngine
    return SimQuotaEngine.__new__(SimQuotaEngine)._media_ok(
        {"config": payload["config"], "adapters": payload.get("adapters") or []}, sim_id)


# Fake matching hardware for a valid-PHY fixture: one wired and one wireless
# non-management adapter. The readiness helper and the inventory both read these
# stubs, so a valid case reports real matching media.
HW_STUBS = """
detect_wlan_adapter() { wladapter=wlan0; }
detect_eth_adapter() { eadapter=eth0; }
detect_adapter_inventory() {
  adapters_json='[{"name":"eth0","media_type":"wired","is_management":false},{"name":"wlan0","media_type":"wireless","is_management":false}]'
}
"""


@pytest.mark.parametrize("usb,configured,sim,usb_expected,active", PHY_CASES)
def test_real_status_payload_carries_the_resolved_usb_flag(
        tmp_path, usb, configured, sim, usb_expected, active):
    """The producer reports the effective PHY it runs with, not only the USB hint.

    A valid PHY reports its configured-on sims as active. An unknown or invalid
    PHY runs no sim, so it reports none as active. The configured dns_fail and
    auth_fail stay on in config for diagnostics. The gate agrees with the PHY.
    """
    hint = tmp_path / "usb-phy-override.conf"
    if usb is not None:
        hint.write_text(f"sim_phy={usb}\n")
    status = tmp_path / "client-status.json"
    source = _read("simulation.sh")
    function = re.search(r"^report_status\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    function = function.replace("/usr/local/scripts/client-status.json", str(status))
    body = function + """
_dns_ceiling_saved() { printf 0; }
web_server=on; server_url=https://example.invalid; hostname=test-client; platform=linux
""" + HW_STUBS + f'sim_phy={configured}; wladapter=""; error_log=()\n' + """dns_fail=on; auth_fail=on
resolve_sim_phy || true
report_status 0
"""
    result, _ = _run(tmp_path, body, _CS_PHY_OVERRIDE_FILE=str(hint))
    assert result.returncode == 0, result.stderr
    payload = json.loads(status.read_text())
    cfg = payload["config"]
    assert cfg["sim_phy"] == sim
    assert cfg["usb_sim_phy"] == usb_expected
    assert payload["active_simulations"] == active
    assert cfg["dns_fail"] == "on" and cfg["auth_fail"] == "on"
    assert _media_ok_on(payload, "dns_fail") is (sim != "unknown")
    assert _media_ok_on(payload, "") is (sim != "unknown")





def test_dashboard_forwards_authoritative_status_unchanged(tmp_path):
    """A real simulation.sh status file is forwarded with its PHY and actives untouched."""
    authoritative = {
        "hostname": "test-client", "simulation_id": "s1", "platform": "linux",
        "iteration": 7, "connected_ssid": "", "gateway_reachable": False,
        "active_simulations": ["auth_fail"], "errors": [], "adapters": [],
        "config": {"sim_phy": "ethernet", "usb_sim_phy": "ethernet",
                   "dns_fail": "off", "auth_fail": "on"},
    }
    payload = _cache_worker_payload(tmp_path, usb=None, configured="unknown",
                                    status=authoritative)
    assert payload["iteration"] == 7
    assert payload["active_simulations"] == ["auth_fail"]
    assert payload["config"] == authoritative["config"]


def test_agent_fallback_status_marks_unknown_phy_and_reports_no_sims():
    """The agent's no-status fallback declares its PHY unknown and claims no sims.

    The fallback is built with no authoritative status. It must not look like a
    legacy client, and it must not qualify for any quota.
    """
    source = _read("agent.sh")
    match = re.search(r"^def fallback_status\(\):\n.*?(?=^def load_status)", source, re.M | re.S)
    assert match, "fallback_status not found in agent.sh"
    ns = {"hostname": "test-client", "platform": "linux",
          "detect_has_usb": lambda: False,
          "_iot_fields": lambda: {"iot_capable": False, "iot_capacity": 0}}
    exec(match.group(0), ns)
    st = ns["fallback_status"]()
    assert st["config"] == {"sim_phy": "unknown"}
    assert st["active_simulations"] == []
    assert _media_ok_on({"config": st["config"], "adapters": []}, "dns_fail") is False
    assert _media_ok_on({"config": st["config"], "adapters": []}, "") is False

# Records every nmcli call. `device show` reports $NM_TYPE (the media type the
# real helper reads), `device wifi list` reports $SSID_LIST, `device status`
# reports a disconnected wlan0. Everything else succeeds silently.
NMCLI_STUB = """#!/bin/bash
echo "nmcli $*" >> "$CALLS"
case "$*" in
  *"device show"*) echo "$NM_TYPE" ;;
  *"device wifi list"*) printf '%s\\n' "$SSID_LIST" ;;
  *"device status"*) echo "wlan0:disconnected" ;;
esac
exit 0
"""

# Records every ip call. `ip -br link` lists $LINKS (when set), `addr show` prints
# $IP_ADDR, and a 169.254 address for each name in $APIPA_IF (a management NIC).
IP_STUB = """#!/bin/bash
echo "ip $*" >> "$CALLS"
case "$*" in
  *"-br link"*) [ -n "$LINKS" ] && printf '%s\\n' "$LINKS" ;;
  *"addr show"*)
    for n in ${APIPA_IF:-}; do
      [[ "$*" == *"dev $n"* ]] && echo "    inet 169.254.1.2/16 scope link"
    done
    [ -n "$IP_ADDR" ] && echo "    inet $IP_ADDR scope global" ;;
esac
exit 0
"""

# Logs the command, then runs it so the inner stub logs its own call too.
SUDO_STUB = """#!/bin/bash
echo "sudo $*" >> "$CALLS"
exec "$@"
"""

LOG_ONLY_STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
exit 0
"""

# Any of these in the call log means Wi-Fi was touched.
WIFI_TOUCH = re.compile(
    r"device wifi|connection up|connection down|connection modify|"
    r"connection del|radio wifi|rfkill"
)


def _run(tmp_path, body, **env):
    """Run `body` after sourcing network_common.sh and recovery.sh.

    Returns (CompletedProcess, call_log_text). Stubs shadow the real commands.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stubs = {
        "nmcli": NMCLI_STUB,
        "ip": IP_STUB,
        "sudo": SUDO_STUB,
        "rfkill": LOG_ONLY_STUB,
    }
    for name, text in stubs.items():
        path = bindir / name
        path.write_text(text)
        path.chmod(0o755)
    calls = tmp_path / "calls.log"
    calls.write_text("")
    # common.sh supplies _adapter_media_type, which the Wi-Fi guard uses to
    # confirm the adapter really is wireless. Sourcing it here matches production,
    # where simulation.sh always sources it first.
    script = (
        f'source "{LINUX}/common.sh"\n'
        f'source "{LINUX}/network_common.sh"\n'
        f'source "{LINUX}/connect_psk.sh"\n'
        f'source "{LINUX}/connect_open.sh"\n'
        f'source "{LINUX}/connect_1x.sh"\n'
        f'source "{LINUX}/recovery.sh"\n' + body
    )
    base_env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "CALLS": str(calls),
        "LOG_FILE": str(tmp_path / "sim.log"),
        "_CS_SYS_CLASS_NET": str(tmp_path / "sys"),
        "NM_TYPE": "",
        "SSID_LIST": "",
        "IP_ADDR": "",
    }
    base_env.update(env)
    result = subprocess.run(
        ["bash", "-c", script],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, calls.read_text()


def _phy_line(phy):
    """Shell line that sets sim_phy; None leaves it unset (legacy default)."""
    return "" if phy is None else f'sim_phy="{phy}"\n'


# (sim_phy, wladapter, NM media type) combinations that must NOT touch Wi-Fi.
BLOCKED = [
    ("ethernet", "eth0", "ethernet"),  # explicit wired intent, wired NIC
    ("ethernet", "", ""),  # wired intent, no WLAN at all
    ("unknown", "wlan0", "wifi"),  # unresolved intent, even with a radio
    ("", "wlan0", "wifi"),  # empty intent is not "wireless"
    ("wireless", "", ""),  # wireless intent but no adapter (no-radio)
    ("wireless", "eth0", "ethernet"),  # wireless intent, adapter is really wired
]


@pytest.mark.parametrize("phy,adapter,media", BLOCKED)
def test_blocked_intents_touch_no_wifi(tmp_path, phy, adapter, media):
    """Wired, unknown and no-radio clients do no scans, association, radio
    cycles or profile changes, and their reconnect counter does not move."""
    body = (
        _phy_line(phy)
        + f'wladapter="{adapter}"\nssid="HomeSSID"\n'
        + "_reconnect_fails=3\n"
        + "manage_connection up 5 reset 5 0; rc_up=$?\n"
        + "manage_connection down 5; rc_down=$?\n"
        + 'echo "RC=${rc_up},${rc_down} FAILS=${_reconnect_fails}"\n'
    )
    result, calls = _run(
        tmp_path,
        body,
        NM_TYPE=media,
        SSID_LIST="HomeSSID",
    )
    assert result.returncode == 0, result.stderr
    assert "RC=1,1 FAILS=3" in result.stdout
    assert not WIFI_TOUCH.search(calls), calls


def test_unset_intent_defaults_to_wireless_and_progresses(tmp_path):
    """Legacy standalone helpers with sim_phy UNSET keep the wireless default."""
    body = (
        'wladapter="wlan0"\nssid="HomeSSID"\n'
        "manage_connection up 5; echo RC=$?\n"
    )
    result, calls = _run(tmp_path, body, NM_TYPE="wifi", SSID_LIST="HomeSSID")
    assert "RC=0" in result.stdout, result.stdout + result.stderr
    assert "device wifi rescan" in calls
    assert "connection up HomeSSID" in calls


def test_wireless_intent_progresses(tmp_path):
    """A wireless intent with a real wireless adapter may scan and associate."""
    body = (
        'sim_phy="wireless"\nwladapter="wlan0"\nssid="HomeSSID"\n'
        "_reconnect_fails=0\n"
        "manage_connection up 5; echo RC=$? FAILS=${_reconnect_fails}\n"
    )
    result, calls = _run(tmp_path, body, NM_TYPE="wifi", SSID_LIST="HomeSSID")
    assert "RC=0 FAILS=0" in result.stdout, result.stdout + result.stderr
    assert "device wifi rescan" in calls
    assert "connection up HomeSSID" in calls


@pytest.mark.parametrize("phy,adapter,media", BLOCKED)
@pytest.mark.parametrize("call", [
    "connect_wifi 1 reset", "connect_wifi_fail", "connect_open 1 reset",
    "connect_1x 1 reset", "connect_1x_fail",
])
def test_all_auth_entrypoints_reject_wired_or_missing_radio(tmp_path, phy, adapter, media, call):
    """Direct auth/failure entry points cannot bypass the orchestrator's media guard."""
    body = (
        _phy_line(phy) + f'wladapter="{adapter}"\nssid="HomeSSID"\n'
        + "_reconnect_fails=3\n" + call + "\n"
        + 'printf "RC=%s FAILS=%s" "$?" "$_reconnect_fails"\n'
    )
    result, calls = _run(tmp_path, body, NM_TYPE=media)
    assert result.returncode == 0, result.stderr
    assert "RC=1 FAILS=3" in result.stdout
    assert not WIFI_TOUCH.search(calls), calls


def test_normal_psk_connect_targets_the_selected_radio(tmp_path):
    """NM must not choose another radio independently of hardware classification."""
    result, calls = _run(tmp_path, """
sim_phy=wireless; wladapter=wlan0; ssid=HomeSSID; ssidpw=test-password
_wait_ssid_seen() { return 0; }
_connect_outcome() { wait "$2"; }
connect_wifi 1
""", NM_TYPE="wifi")
    assert result.returncode == 0, result.stderr
    assert "device wifi connect HomeSSID password test-password ifname wlan0" in calls




@pytest.mark.parametrize(
    "ip_addr",
    ["169.253.10.4/16", "169.254.10.4/16"],
)
def test_ea_down_protects_both_management_ranges(tmp_path, ip_addr):
    """ea_down must leave a wired link alone when it carries either management
    range, the legacy 169.253.* or the 169.254.* link-local range."""
    result, calls = _run(
        tmp_path,
        'eadapter="eth0"\nea_down\n',
        IP_ADDR=ip_addr,
    )
    assert result.returncode == 0, result.stderr
    assert "Blocked ethernet shutdown" in result.stdout
    assert "link set" not in calls, calls


def test_ea_down_still_shuts_a_normal_wired_link(tmp_path):
    """Control case: a non-management address is still shut down."""
    result, calls = _run(
        tmp_path,
        'eadapter="eth0"\nea_down\n',
        IP_ADDR="10.0.0.5/24",
    )
    assert result.returncode == 0, result.stderr
    assert "ip link set dev eth0 down" in calls


# ---------------------------------------------------------------------------
# Source wiring (simulation.sh is too heavy to execute). These pin the call
# sites the runtime tests cannot reach.
# ---------------------------------------------------------------------------

def _read(name):
    """Return the text of a clients/linux script."""
    return (LINUX / name).read_text()


def test_common_sh_is_watched_for_reexec():
    """common.sh must be in the mtime fingerprint so a deployed change re-execs."""
    text = _read("simulation.sh")
    block = re.search(r"_NET_SOURCE_FILES=\((.*?)\n\)", text, re.S)
    assert block, "_NET_SOURCE_FILES block not found"
    assert "/usr/local/scripts/common.sh" in block.group(1)


def test_initial_connect_is_wifi_gated():
    """The first connect_wifi runs only when _wifi_allowed."""
    text = _read("simulation.sh")
    assert re.search(r"if _wifi_allowed; then\s+connect_wifi 30\s+fi", text)


def _cache_worker_payload(tmp_path, *, usb=None, configured="wireless", status=None, extra=""):
    """Run dashboard.sh run_cache_worker for ONE iteration and return its heartbeat.

    The worker's status file goes to a tmp path. `status` (a dict) writes that
    file so the authoritative-forwarding branch runs. None leaves it absent, so
    the locally built fallback runs. `usb` writes the USB hint; None leaves it
    absent. `extra` is shell appended after the hardware stubs (overrides).
    Network commands are stubbed. `sleep` exits, ending the loop after its first
    iteration.
    """
    hint = tmp_path / "usb-phy-override.conf"
    if usb is not None:
        hint.write_text(f"sim_phy={usb}\n")
    status_file = tmp_path / "client-status.json"
    if status is not None:
        status_file.write_text(json.dumps(status))
    payload_out = tmp_path / "heartbeat.json"
    cache = tmp_path / "cache"
    source = _read("dashboard.sh")
    phy_fn = re.search(r"^detect_dashboard_phy\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    fn = re.search(r"^run_cache_worker\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    fn = fn.replace("/usr/local/scripts/client-status.json", str(status_file))
    body = f"""
CACHE_DIR="{cache}"; HOSTNAME=test-client; refresh_rate=60
web_server=on; server_url=https://example.invalid
refresh_config() {{
  kill_switch=off; sim_load=5; ssid=lab; wsite=MIA; simulation_id=s1
  dns_fail=on; auth_fail=on; sim_phy="{configured}"
  resolve_sim_phy || true
}}
detect_phy_type() {{ phy_type=wireless; }}
curl() {{
  local a prev=""
  for a in "$@"; do
    if [[ "$prev" == -d ]]; then printf '%s' "$a" > "{payload_out}"; fi
    prev="$a"
  done
  printf '{{}}'
}}
sleep() {{ exit 0; }}
""" + HW_STUBS + extra + phy_fn + "\n" + fn + "\nrun_cache_worker\n"
    result, _ = _run(tmp_path, body, _CS_PHY_OVERRIDE_FILE=str(hint))
    assert result.returncode == 0, result.stderr
    return json.loads(payload_out.read_text())


@pytest.mark.parametrize("usb,configured,sim,usb_expected,active", PHY_CASES)
def test_dashboard_fallback_reports_resolved_phy_and_gates_active(
        tmp_path, usb, configured, sim, usb_expected, active):
    """The dashboard's local fallback heartbeat carries the same PHY truth as the producer."""
    payload = _cache_worker_payload(tmp_path, usb=usb, configured=configured)
    cfg = payload["config"]
    assert cfg["sim_phy"] == sim
    assert cfg["usb_sim_phy"] == usb_expected
    assert payload["active_simulations"] == active
    assert cfg["dns_fail"] == "on" and cfg["auth_fail"] == "on"
    assert _media_ok_on(payload, "dns_fail") is (sim != "unknown")
    assert _media_ok_on(payload, "") is (sim != "unknown")


_ADAPTERS_STUB = ('[{"name":"eth0","media_type":"wired","is_management":false}]')


def test_dashboard_fallback_reports_fresh_inventory_and_readiness_true(tmp_path):
    """The fallback sends the real fresh inventory, a bool ready flag, and its active sims when ready."""
    payload = _cache_worker_payload(
        tmp_path, usb="wired", configured="wireless",
        extra=f"sim_transport_available() {{ return 0; }}\n")
    assert payload["config"]["sim_transport_ready"] is True
    assert payload["active_simulations"] == ["dns_fail", "auth_fail"]
    assert payload["adapters"] == json.loads(
        '[{"name":"eth0","media_type":"wired","is_management":false},'
        '{"name":"wlan0","media_type":"wireless","is_management":false}]')


def test_dashboard_fallback_suppresses_active_when_transport_not_ready(tmp_path):
    """Valid hint but no matching hardware: ready false, zero actives, config flags unchanged."""
    payload = _cache_worker_payload(
        tmp_path, usb="wired", configured="wireless",
        extra="sim_transport_available() { return 1; }\n"
              f"detect_adapter_inventory() {{ adapters_json='{_ADAPTERS_STUB}'; }}\n")
    assert payload["config"]["sim_transport_ready"] is False
    assert payload["active_simulations"] == []
    assert payload["config"]["dns_fail"] == "on" and payload["config"]["auth_fail"] == "on"
    assert payload["config"]["usb_sim_phy"] == "ethernet"
    assert payload["adapters"] == json.loads(_ADAPTERS_STUB)


def test_dashboard_fallback_keeps_valid_json_and_inventory_when_stop_fails(tmp_path):
    """A stop that leaves workers running is surfaced in errors; the payload stays valid JSON with adapters."""
    payload = _cache_worker_payload(
        tmp_path, usb="wired", configured="wireless",
        extra="sim_transport_available() { return 1; }\n"
              "stop_standard_sims() { return 1; }\n"
              f"detect_adapter_inventory() {{ adapters_json='{_ADAPTERS_STUB}'; }}\n")
    assert payload["errors"] == ["standard sims still running after stop"]
    assert payload["adapters"] == json.loads(_ADAPTERS_STUB)
    assert payload["config"]["sim_transport_ready"] is False and payload["active_simulations"] == []


def test_report_status_suppresses_active_and_reports_readiness_false(tmp_path):
    """report_status must not claim standard sims active when the transport is not ready."""
    status = tmp_path / "client-status.json"
    source = _read("simulation.sh")
    function = re.search(r"^report_status\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    function = function.replace("/usr/local/scripts/client-status.json", str(status))
    body = function + """
_dns_ceiling_saved() { printf 0; }
web_server=on; server_url=https://example.invalid; hostname=test-client; platform=linux
sim_transport_available() { return 1; }
detect_adapter_inventory() { adapters_json='[]'; }
sim_phy=wireless; wladapter=""; error_log=(); dns_fail=on; auth_fail=on
report_status 0
"""
    result, _ = _run(tmp_path, body)
    assert result.returncode == 0, result.stderr
    payload = json.loads(status.read_text())
    assert payload["config"]["sim_transport_ready"] is False
    assert payload["active_simulations"] == []
    assert payload["config"]["sim_phy"] == "wireless"
    assert payload["config"]["dns_fail"] == "on" and payload["config"]["auth_fail"] == "on"


def test_report_status_reports_readiness_true_and_actives(tmp_path):
    """A ready transport reports a strict JSON true and its configured-on sims."""
    status = tmp_path / "client-status.json"
    source = _read("simulation.sh")
    function = re.search(r"^report_status\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    function = function.replace("/usr/local/scripts/client-status.json", str(status))
    body = function + """
_dns_ceiling_saved() { printf 0; }
web_server=on; server_url=https://example.invalid; hostname=test-client; platform=linux
sim_transport_available() { return 0; }
detect_adapter_inventory() { adapters_json='[{"name":"eth0","media_type":"wired","is_management":false}]'; }
sim_phy=ethernet; wladapter=""; error_log=(); dns_fail=on; auth_fail=on
report_status 0
"""
    result, _ = _run(tmp_path, body)
    assert result.returncode == 0, result.stderr
    payload = json.loads(status.read_text())
    assert payload["config"]["sim_transport_ready"] is True
    assert payload["active_simulations"] == ["dns_fail", "auth_fail"]


# Synthetic hardware for the captured-payload matrix. The real selectors and
# inventory read it through _CS_SYS_CLASS_NET (wired: device + type 1, wireless:
# phy80211), and `ip` lists the links and APIPA addresses from env.
HW_CASES = {
    # case: (usb hint tag, [(iface, media)], management-APIPA ifaces)
    "matching": ("wired", [("eth0", "wired")], ()),
    "wireless_matching": ("wireless", [("wlan0", "wireless")], ()),
    "missing": ("wired", [], ()),
    "mismatched": ("wired", [("wlan0", "wireless")], ()),
    "management_only": ("wired", [("eth0", "wired")], ("eth0",)),
}


def _make_sysfs(net, links):
    """Create synthetic /sys/class/net entries: a wired NIC has device + type 1, a radio has phy80211."""
    for name, media in links:
        iface = net / name
        iface.mkdir(parents=True)
        if media == "wireless":
            (iface / "phy80211").mkdir()
        else:
            (iface / "device").mkdir()
            (iface / "type").write_text("1\n")


def _hw_payload(tmp_path, case):
    """Run real report_status over real selectors, inventory and hint; return its payload."""
    hint_tag, links, apipa = HW_CASES[case]
    status = tmp_path / "client-status.json"
    source = _read("simulation.sh")
    function = re.search(r"^report_status\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    function = function.replace("/usr/local/scripts/client-status.json", str(status))
    net = tmp_path / "sys"
    _make_sysfs(net, links)
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_text(f"sim_phy={hint_tag}\n")
    body = function + """
_dns_ceiling_saved() { printf 0; }
web_server=on; server_url=https://example.invalid; hostname=test-client; platform=linux
sim_phy=wireless; resolve_sim_phy
dns_fail=on; auth_fail=on
report_status 0
"""
    env = {
        "LINKS": "\n".join(f"{name} UP" for name, _ in links),
        "APIPA_IF": " ".join(apipa),
        "_CS_SYS_CLASS_NET": str(net),
        "_CS_PHY_OVERRIDE_FILE": str(hint),
    }
    result, _ = _run(tmp_path, body, **env)
    assert result.returncode == 0, result.stderr
    return json.loads(status.read_text())


@pytest.mark.parametrize("case", ["missing", "mismatched", "management_only"])
def test_captured_payload_fails_closed_without_matching_hardware(tmp_path, case):
    """Missing, mismatched or management-only hardware reports not ready, no actives, and the engine blocks."""
    payload = _hw_payload(tmp_path, case)
    assert payload["config"]["sim_phy"] == "ethernet"
    assert payload["config"]["usb_sim_phy"] == "ethernet"
    assert payload["config"]["sim_transport_ready"] is False
    assert payload["active_simulations"] == []
    assert payload["config"]["dns_fail"] == "on" and payload["config"]["auth_fail"] == "on"
    assert _media_ok_on(payload, "port_flap") is False
    assert _media_ok_on(payload, "dns_fail") is False


def test_captured_payload_matching_wired_hardware_is_ready_and_eligible(tmp_path):
    """Control: matching non-management wired hardware reports ready and qualifies the wired sim."""
    payload = _hw_payload(tmp_path, "matching")
    assert payload["config"]["sim_transport_ready"] is True
    assert payload["config"]["usb_sim_phy"] == "ethernet"
    assert payload["active_simulations"] == ["dns_fail", "auth_fail"]
    assert _media_ok_on(payload, "port_flap") is True


def test_captured_payload_matching_wireless_hardware_is_ready_and_eligible(tmp_path):
    """Control: a wireless hint with a matching radio is ready and qualifies the wireless sim."""
    payload = _hw_payload(tmp_path, "wireless_matching")
    assert payload["config"]["sim_phy"] == "wireless"
    assert payload["config"]["sim_transport_ready"] is True
    assert payload["active_simulations"] == ["dns_fail", "auth_fail"]
    assert _media_ok_on(payload, "assoc_fail") is True
    assert _media_ok_on(payload, "port_flap") is False


# ---------------------------------------------------------------------------
# Outer decision block: T3 runs independently; standard network work needs a
# matching transport. The block is extracted from the live simulation.sh (the
# T3 branch through the first standard Wi-Fi connect) and driven with stubs.
# ---------------------------------------------------------------------------

OUTER_HARNESS = """
_isleep() {{ echo "ISLEEP $1"; }}
report_status() {{ echo "REPORT $1"; }}
detect_t3_pci() {{ return {t3}; }}
run_iot_simulation() {{ echo "IOT $*"; }}
_ssid_auth() {{ echo psk; }}
_wifi_allowed() {{ return {wifi}; }}
connect_wifi() {{ echo "CONNECT wl=$wladapter el=$eadapter"; }}
ea_down() {{ echo EA_DOWN; }}
sudo() {{ echo "SUDO $*"; }}
stop_standard_sims() {{ echo STOP; }}
# No burst is running: the outer hold is not taken and the network block runs.
standard_sim_running() {{ return 1; }}
pause_for_rogue_dns_burst() {{ return 1; }}
# The block is one network section (common.sh); here it always begins.
_net_section_begin() {{ return 0; }}
_net_section_end() {{ :; }}
{helpers}
sim_phy="{phy}"; ssid=lab; ssidpw=pw; z=0; LOG_FILE=/dev/null
{presets}
for _once in 1; do
{prefix}{block}
echo "SEL wl=$wladapter el=$eadapter"
done
echo END
"""


def _outer_block(source=None):
    """Return the live outer block: from after _run_apt_once() through the first standard connect."""
    text = source if source is not None else _read("simulation.sh")
    m = re.search(r"^_run_apt_once\(\) \{\n.*?^\}\n(.*?^  if _wifi_allowed; then\n    connect_wifi 30\n  fi\n)",
                  text, re.M | re.S)
    assert m, "outer T3 + standard block not found in simulation.sh"
    # The first connect sits inside the pause gate, so close that gate here.
    return m.group(1) + "fi\n"


def _inner_recheck_block():
    """Return the live inner-loop transport recheck, including its reselection lines."""
    m = re.search(r"^  if ! sim_transport_available; then\n    echo \"standard transport lost.*?^  detect_eth_adapter\n",
                  _read("simulation.sh"), re.M | re.S)
    assert m, "inner transport recheck not found in simulation.sh"
    return m.group(0)


def _drive(tmp_path, *, phy, t3, wifi, helpers, presets="", env=None, prefix="", block=None):
    """Run the block once in a fresh directory; return (stdout, call log)."""
    body = OUTER_HARNESS.format(t3=t3, wifi=wifi, phy=phy, helpers=helpers, presets=presets,
                                prefix=prefix, block=block if block is not None else _outer_block())
    run_dir = pathlib.Path(tempfile.mkdtemp(dir=tmp_path))
    result, calls = _run(run_dir, body, **(env or {}))
    assert result.returncode == 0, result.stderr
    return result.stdout, calls


def _outer(tmp_path, phy, t3, wifi, transport, prefix=""):
    """Run one outer pass of the live T3 + standard block, with a stubbed transport helper."""
    out, _ = _drive(tmp_path, phy=phy, t3=t3, wifi=wifi,
                    helpers=f"sim_transport_available() {{ return {transport}; }}", prefix=prefix)
    return out


# The pre-fix early guard from HEAD clients/linux/simulation.sh, placed before the
# T3 branch. It is used only to show the harness catches that bug.
OLD_UNKNOWN_GUARD = """if [[ "$sim_phy" == unknown ]]; then
  report_status 0
  _isleep 10
  continue
fi
"""


def _live(tmp_path, phy, links, *, apipa=(), wl="", el="", wifi=0, block=None):
    """Run the block with the REAL transport helper and selectors over a synthetic sysfs tree.

    wl/el are the stale globals from an earlier cycle. Returns (stdout, call log).
    """
    net = tmp_path / "sys"
    _make_sysfs(net, links)
    env = {
        "LINKS": "\n".join(f"{name} UP" for name, _ in links),
        "APIPA_IF": " ".join(apipa),
        "_CS_SYS_CLASS_NET": str(net),
    }
    return _drive(tmp_path, phy=phy, t3=1, wifi=wifi, helpers="",
                  presets=f'wladapter="{wl}"; eadapter="{el}"', env=env, block=block)



def test_t3_runs_with_unknown_standard_phy(tmp_path):
    """Unknown standard PHY must not block the independent T3 branch."""
    out = _outer(tmp_path, "unknown", t3=0, wifi=1, transport=1)
    assert "IOT " in out
    assert "CONNECT" not in out


def test_t3_runs_with_invalid_standard_phy_and_ordinary_wireless_missing_hardware(tmp_path):
    """Invalid hint or unmatched wireless hardware: T3 runs, standard connect is unreachable."""
    out = _outer(tmp_path, "bogus", t3=0, wifi=1, transport=1)
    assert "IOT " in out and "CONNECT" not in out
    out = _outer(tmp_path, "wireless", t3=0, wifi=0, transport=1)
    assert "CONNECT" not in out


@pytest.mark.parametrize("phy", ["unknown", "ethernet", "wireless"])
def test_ordinary_client_without_matching_hardware_cannot_reach_standard_connect(tmp_path, phy):
    """No T3 hardware and no matching transport: pause 10s, no standard connect or dispatch."""
    out = _outer(tmp_path, phy, t3=1, wifi=0, transport=1)
    assert "CONNECT" not in out
    assert "SUDO" not in out
    assert "REPORT 0" in out and "ISLEEP 10" in out
    assert "END" in out


def test_ordinary_valid_wireless_with_matching_hardware_still_connects(tmp_path):
    """Control: a ready wireless transport with a Wi-Fi adapter still associates."""
    out = _outer(tmp_path, "wireless", t3=1, wifi=0, transport=0)
    assert "CONNECT" in out
    assert "REPORT 0" not in out


def test_pre_fix_unknown_guard_would_skip_t3_in_this_harness(tmp_path):
    """Sanity check: the pre-fix early guard (HEAD) placed before T3 stops T3. The unknown-PHY T3 test fails on that code."""
    out = _outer(tmp_path, "unknown", t3=0, wifi=1, transport=1, prefix=OLD_UNKNOWN_GUARD)
    assert "IOT " not in out
    assert "REPORT 0" in out


def test_outer_reselects_replugged_wired_adapter_before_standard_work(tmp_path):
    """Hotplug: a wired NIC renamed while the stale name was cached is reselected before any standard work."""
    out, _ = _live(tmp_path, "ethernet", [("eth1", "wired")], el="eth0", wifi=1)
    assert "SEL wl= el=eth1" in out
    assert "REPORT" not in out and "ISLEEP" not in out


def test_outer_reselects_replugged_radio_before_connect(tmp_path):
    """Hotplug: a Wi-Fi radio renamed while the stale name was cached is the one that associates."""
    out, _ = _live(tmp_path, "wireless", [("wlan1", "wireless")], wl="wlan0", wifi=0)
    assert "CONNECT wl=wlan1" in out
    assert "CONNECT wl=wlan0" not in out


def test_outer_unavailable_path_does_not_select_or_touch_network(tmp_path):
    """No matching hardware: report and pause only. No connect, no link or Wi-Fi command."""
    out, calls = _live(tmp_path, "ethernet", [("wlan0", "wireless")], el="eth0", wifi=1)
    assert "REPORT 0" in out and "ISLEEP 10" in out and "END" in out
    assert "CONNECT" not in out and "SUDO" not in out and "SEL" not in out
    assert not re.search(r"link set|device wifi|connection (up|down|modify)|rfkill", calls)


def test_inner_recheck_reselects_replugged_adapter_before_standard_work(tmp_path):
    """Inner loop: a replugged wired NIC is reselected by the recheck itself."""
    out, _ = _live(tmp_path, "ethernet", [("eth1", "wired")], el="eth0", wifi=1,
                   block=_inner_recheck_block())
    assert "SEL wl= el=eth1" in out


def test_inner_recheck_missing_transport_reports_pauses_and_breaks(tmp_path):
    """Inner loop: transport lost mid-cycle reports, pauses 10s and leaves the loop without selecting anything."""
    out, _ = _live(tmp_path, "ethernet", [], el="eth0", wifi=1, block=_inner_recheck_block())
    assert "REPORT 0" in out and "ISLEEP 10" in out
    assert "SEL" not in out


def test_outer_guard_is_after_t3_and_before_standard_connect():
    """Source wiring: the transport gate is after the T3 branch and before standard connect."""
    text = _read("simulation.sh")
    t3 = text.index("if type -t detect_t3_pci")
    gate = text.index("if ! sim_transport_available; then")
    attempt = re.search(r"if _wifi_allowed; then\s+connect_wifi 30", text).start()
    assert t3 < gate < attempt
    assert "if [[ \"$sim_phy\" == unknown ]]; then\n  report_status 0" not in text


def test_inner_loop_rechecks_transport_before_standard_work():
    """Inner loop: after the reload gate, a missing transport reports, pauses 10s and breaks to the outer retry."""
    text = _read("simulation.sh")
    reload = text.index('echo "Config changed — reloading simulation"')
    recheck = text.index("if ! sim_transport_available; then", reload)
    first_standard = text.index("connect_wifi", reload)
    assert reload < recheck < first_standard
    window = text[recheck:recheck + 400]
    assert "report_status" in window and "_isleep 10" in window and "break" in window


def test_no_ethernet_inequality_wifi_gates_remain():
    """Wi-Fi gates use == wireless, never != "ethernet"."""
    for name in ("simulation.sh",):
        assert '!= "ethernet"' not in _read(name), name


def test_resolver_runs_after_overrides_in_each_config_loop():
    """The resolver follows apply_overrides in simulation.sh and dashboard.sh,
    and follows the username sim_phy override in startup.sh."""
    sim = _read("simulation.sh")
    assert sim.index("\napply_overrides\n") < sim.index("resolve_sim_phy")
    dash = _read("dashboard.sh")
    refresh = dash[dash.index("refresh_config() {"):]
    assert refresh.index("apply_overrides") < refresh.index("resolve_sim_phy")
    start = _read("startup.sh")
    assert start.index("sim_phy=$tempvar; fi") < start.index("resolve_sim_phy")


def test_wifi_guards_cover_fail_sim_paths():
    """Each Wi-Fi fail sim (SSID password, auth, MAC auth) skips when Wi-Fi is
    not allowed, and the wired fail-sim paths are kept."""
    text = _read("simulation.sh")
    assert text.count("! _wifi_allowed") >= 3
    assert "wired_auth_fail_run" in text
    assert "wired_mac_auth_fail_run" in text


def test_recovery_guards_before_any_wifi_work():
    """manage_connection checks _wifi_allowed before reading the SSID."""
    text = _read("recovery.sh")
    body = text[text.index("manage_connection() {"):]
    assert body.index("_wifi_allowed") < body.index("_target_ssid")


@pytest.mark.parametrize(
    "name",
    ["simulation.sh", "dashboard.sh", "startup.sh", "network_common.sh", "recovery.sh"],
)
def test_touched_scripts_pass_bash_syntax(name):
    """Every touched script parses with bash -n."""
    result = subprocess.run(
        ["bash", "-n", str(LINUX / name)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# dhcp_fail: the child uses the PHY its parent resolved, fails closed on missing
# or invalid media, and keeps the standalone wifi-first pick only when no PHY or
# USB hint is supplied. The real script runs in a sandbox: its system paths and
# /sys/class/net are rewritten, and ip, nmcli, python3 and sleep are stubs, so
# no networking happens.
# ---------------------------------------------------------------------------

DHCP_FAIL = LINUX / "dhcp_fail.sh"
SIMULATION = LINUX / "simulation.sh"

# `ip -br link` lists $LINKS; `addr show dev X` reports a 169.254 address for
# each name in $APIPA_IF (a management NIC with no DHCP lease).
IP_LINK_STUB = """#!/bin/bash
echo "ip $*" >> "$CALLS"
case "$*" in
  *"-br link"*) printf '%s\\n' "$LINKS" ;;
  *"addr show"*)
    for n in $APIPA_IF; do
      [[ "$*" == *"dev $n"* ]] && echo "    inet 169.254.1.2/16 scope link"
    done ;;
esac
exit 0
"""

BOTH = [("wlan0", "wireless"), ("eth0", "wired")]


def _dhcp_fail(tmp_path, args=(), *, links, apipa=(), hint=None):
    """Run the real dhcp_fail.sh in a sandbox; return (result, call log, debug log).

    links are (name, "wired" | "wireless") pairs written as sysfs entries, so the
    real shared classifier decides the media. apipa names interfaces with a
    169.254 address. hint is the USB hint file text, or None for no hint.
    """
    scripts = tmp_path / "scripts"
    net = tmp_path / "net"
    bindir = tmp_path / "bin"
    for d in (scripts, net, bindir):
        d.mkdir()
    shutil.copy(LINUX / "common.sh", scripts / "common.sh")
    (scripts / "ini-parser.sh").write_text("process_ini_file() { :; }\nget_value() { :; }\n")
    for name, media in links:
        iface_dir = net / name
        iface_dir.mkdir()
        (iface_dir / "address").write_text("02:11:22:33:44:55\n")
        if media == "wireless":
            (iface_dir / "phy80211").mkdir()
        else:
            (iface_dir / "device").mkdir()
            (iface_dir / "type").write_text("1\n")
    stubs = {"ip": IP_LINK_STUB, "nmcli": LOG_ONLY_STUB, "python3": LOG_ONLY_STUB,
             "sleep": LOG_ONLY_STUB}
    for name, text in stubs.items():
        path = bindir / name
        path.write_text(text)
        path.chmod(0o755)
    text = (DHCP_FAIL.read_text()
            .replace("/usr/local/scripts/", f"{scripts}/")
            .replace("/sys/class/net/", f"{net}/"))
    script = tmp_path / "dhcp_fail.sh"
    script.write_text(text)
    hint_path = tmp_path / "usb-phy-override.conf"
    if hint is not None:
        hint_path.write_text(hint)
    calls = tmp_path / "calls.log"
    calls.write_text("")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "CALLS": str(calls),
        "LOG_FILE": str(scripts / "sim.log"),
        "LINKS": "\n".join(f"{name} UP" for name, _ in links),
        "APIPA_IF": " ".join(apipa),
        "_CS_SYS_CLASS_NET": str(net),
        "_CS_PHY_OVERRIDE_FILE": str(hint_path),
    }
    result = subprocess.run(["bash", str(script), *args], env=env,
                            capture_output=True, text=True, timeout=60)
    debug_log = scripts / "debug-dhcp-fail.log"
    debug = debug_log.read_text() if debug_log.exists() else ""
    return result, calls.read_text(), debug


def _iface(debug):
    """Return the interface the child chose, or None if it never started."""
    match = re.search(r"dhcp_fail start: iface=(\S+)", debug)
    return match.group(1) if match else None


@pytest.mark.parametrize("phy,iface", [("ethernet", "eth0"), ("wireless", "wlan0")])
def test_dhcp_fail_explicit_phy_picks_that_media_when_both_present(tmp_path, phy, iface):
    """Dual-adapter box: --phy picks the parent's media, not the radio by default."""
    result, calls, debug = _dhcp_fail(tmp_path, [f"--phy={phy}"], links=BOTH)
    assert result.returncode == 0, result.stderr + debug
    assert _iface(debug) == iface
    lines = [line for line in calls.splitlines() if "dhcp_fire.py" in line]
    assert lines and all(f"dhcp_fire.py --iface {iface} " in line for line in lines), calls


@pytest.mark.parametrize("phy,links,apipa", [
    ("ethernet", [("wlan0", "wireless")], ()),   # no wired NIC at all
    ("wireless", [("eth0", "wired")], ()),       # no radio at all
    ("ethernet", BOTH, ("eth0",)),               # the only wired NIC is management
], ids=["no-wire", "no-radio", "wire-is-management"])
def test_dhcp_fail_missing_requested_media_does_not_fall_back(tmp_path, phy, links, apipa):
    """A requested PHY with no matching adapter exits 1: no other media, no management NIC, no traffic."""
    result, calls, debug = _dhcp_fail(tmp_path, [f"--phy={phy}"], links=links, apipa=apipa)
    assert result.returncode == 1
    assert _iface(debug) is None
    assert "no usable iface" in debug
    assert "dhcp_fire.py" not in calls


@pytest.mark.parametrize("phy", ["bogus", "unknown"])
def test_dhcp_fail_unknown_requested_phy_fails_closed(tmp_path, phy):
    """An unknown PHY never reaches MAC lookup or discover traffic, even with both media present."""
    result, calls, debug = _dhcp_fail(tmp_path, [f"--phy={phy}"], links=BOTH)
    assert result.returncode == 1
    assert "unresolved PHY" in debug
    assert _iface(debug) is None
    assert "dhcp_fire.py" not in calls


def test_dhcp_fail_invalid_usb_hint_fails_closed(tmp_path):
    """A malformed USB hint with no supplied PHY exits 1 before any traffic."""
    result, calls, debug = _dhcp_fail(tmp_path, [], links=BOTH, hint="sim_phy=other\n")
    assert result.returncode == 1
    assert "unresolved PHY" in debug
    assert "dhcp_fire.py" not in calls


@pytest.mark.parametrize("phy,hint,iface", [
    ("wireless", "sim_phy=wired\n", "eth0"),
    ("ethernet", "sim_phy=wireless\n", "wlan0"),
], ids=["wired-hint-beats-wireless", "wireless-hint-beats-ethernet"])
def test_dhcp_fail_usb_hint_wins_over_contrary_supplied_phy(tmp_path, phy, hint, iface):
    """A valid USB hint is authoritative: the real resolver overrides a contrary --phy."""
    result, calls, debug = _dhcp_fail(tmp_path, [f"--phy={phy}"], links=BOTH, hint=hint)
    assert result.returncode == 0, result.stderr + debug
    assert _iface(debug) == iface


def test_dhcp_fail_standalone_without_phy_or_hint_is_wifi_first(tmp_path):
    """Legacy standalone run (no PHY, no hint) still prefers the radio when both exist."""
    result, calls, debug = _dhcp_fail(tmp_path, [], links=BOTH)
    assert result.returncode == 0, result.stderr + debug
    assert _iface(debug) == "wlan0"


def test_dhcp_fail_standalone_wired_only_uses_the_wired_nic(tmp_path):
    """Legacy standalone run on a wired-only box falls through to the wired NIC."""
    result, calls, debug = _dhcp_fail(tmp_path, [], links=[("eth0", "wired")])
    assert result.returncode == 0, result.stderr + debug
    assert _iface(debug) == "eth0"


# Parent wiring: run the real run_simulation() with nohup stubbed, so the test
# records the exact argv the child is launched with.
LOG_ONLY_NOHUP = """#!/bin/bash
for a in "$@"; do echo "arg:$a" >> "$CALLS"; done
exit 0
"""


def _run_simulation_source():
    """Return the text of the run_simulation() function in simulation.sh."""
    match = re.search(r"^run_simulation\(\) \{\n.*?^\}", SIMULATION.read_text(), re.S | re.M)
    assert match, "run_simulation() not found"
    return match.group(0)


@pytest.mark.parametrize("sim_phy_line,expected", [
    ('sim_phy="ethernet"\n', "arg:--phy=ethernet"),
    ("", "arg:--phy=unknown"),
], ids=["resolved-ethernet", "unresolved-defaults-unknown"])
def test_parent_launches_dhcp_fail_with_its_resolved_phy(tmp_path, sim_phy_line, expected):
    """simulation.sh starts dhcp_fail.sh with the parent's PHY as one quoted argument."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "dhcp_fail.sh").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, text in {"setsid": LOG_ONLY_NOHUP, "nohup": LOG_ONLY_NOHUP}.items():
        path = bindir / name
        path.write_text(text)
        path.chmod(0o755)
    calls = tmp_path / "calls.log"
    calls.write_text("")
    fn = _run_simulation_source()
    # run_simulation uses the shared launch helpers, so source common.sh and stub the gate.
    body = (f'source "{LINUX}/common.sh"\nsim_transport_available() {{ return 0; }}\n'
            '_proc_snapshot() { return 0; }\n'
            + sim_phy_line + fn + "\n_rsleep() { :; }\nrun_simulation dhcp_fail.sh 1\nwait\n")
    result = subprocess.run(
        ["bash", "-c", body],
        # Sims start under the launch supervisor (cs_supervise.py); off Linux it has no subreaper.
        env={"PATH": f"{bindir}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "CALLS": str(calls),
             "_CS_SCRIPTS_DIR": str(scripts), "_CS_SUPERVISOR": str(LINUX / "cs_supervise.py"),
             **({} if sys.platform.startswith("linux") else {"CS_SUPERVISE_TEST_SUBREAPER": "skip"})},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert expected in calls.read_text().splitlines(), calls.read_text()
