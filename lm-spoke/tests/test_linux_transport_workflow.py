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
import subprocess

import pytest

LINUX = pathlib.Path(__file__).resolve().parents[2] / "clients" / "linux"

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


@pytest.mark.parametrize("tag,expected", [("wired", "ethernet"), ("wireless", "wireless"),
                                        ("other", "unknown")])
def test_real_status_payload_carries_the_resolved_usb_flag(tmp_path, tag, expected):
    """The producer sends the same validated USB flag used by connection dispatch."""
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_text(f"sim_phy={tag}\n")
    status = tmp_path / "client-status.json"
    source = _read("simulation.sh")
    function = re.search(r"^report_status\(\) \{\n.*?^\}", source, re.M | re.S).group(0)
    function = function.replace("/usr/local/scripts/client-status.json", str(status))
    body = function + """
_dns_ceiling_saved() { printf 0; }
web_server=on; server_url=https://example.invalid; hostname=test-client; platform=linux
sim_phy=wireless; wladapter=""; error_log=()
resolve_sim_phy || true
report_status 0
"""
    result, _ = _run(tmp_path, body, _CS_PHY_OVERRIDE_FILE=str(hint))
    assert result.returncode == 0, result.stderr
    assert json.loads(status.read_text())["config"]["usb_sim_phy"] == expected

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
