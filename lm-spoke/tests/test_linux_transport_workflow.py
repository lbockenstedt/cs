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


def _media_ok_on(config, sim_id):
    """Feed a captured producer config to the real engine media gate (no inventory)."""
    src = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from sim_quota_engine import SimQuotaEngine
    return SimQuotaEngine.__new__(SimQuotaEngine)._media_ok(
        {"config": config, "adapters": []}, sim_id)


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
""" + f'sim_phy={configured}; wladapter=""; error_log=()\n' + """dns_fail=on; auth_fail=on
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
    assert _media_ok_on(cfg, "dns_fail") is (sim != "unknown")
    assert _media_ok_on(cfg, "") is (sim != "unknown")


def _cache_worker_payload(tmp_path, *, usb=None, configured="wireless", status=None):
    """Run dashboard.sh run_cache_worker for ONE iteration and return its heartbeat.

    The worker's status file goes to a tmp path. `status` (a dict) writes that
    file so the authoritative-forwarding branch runs. None leaves it absent, so
    the locally built fallback runs. `usb` writes the USB hint; None leaves it
    absent. Network commands are stubbed. `sleep` exits, ending the loop after
    its first iteration.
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
""" + fn + "\nrun_cache_worker\n"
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
    assert _media_ok_on(cfg, "dns_fail") is (sim != "unknown")
    assert _media_ok_on(cfg, "") is (sim != "unknown")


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
    assert _media_ok_on(st["config"], "dns_fail") is False
    assert _media_ok_on(st["config"], "") is False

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

# Records every ip call. `addr show` prints $IP_ADDR as the interface address.
IP_STUB = """#!/bin/bash
echo "ip $*" >> "$CALLS"
case "$*" in
  *"addr show"*) [ -n "$IP_ADDR" ] && echo "    inet $IP_ADDR scope global" ;;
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
    assert "if _wifi_allowed; then\n  connect_wifi 30\nfi" in text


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
    for name, text in {"nohup": LOG_ONLY_NOHUP, "pgrep": "#!/bin/bash\nexit 1\n"}.items():
        path = bindir / name
        path.write_text(text)
        path.chmod(0o755)
    calls = tmp_path / "calls.log"
    calls.write_text("")
    fn = _run_simulation_source().replace("/usr/local/scripts/", f"{scripts}/")
    body = sim_phy_line + fn + "\n_rsleep() { :; }\nrun_simulation dhcp_fail.sh 1\nwait\n"
    result = subprocess.run(
        ["bash", "-c", body],
        env={"PATH": f"{bindir}:/usr/bin:/bin", "CALLS": str(calls)},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert expected in calls.read_text().splitlines(), calls.read_text()
