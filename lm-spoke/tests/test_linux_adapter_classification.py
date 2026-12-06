"""Linux adapter classification in clients/lib/common.sh.

The classifier must use sysfs and NetworkManager facts, not interface names,
so an enx* USB radio is wireless and a non-wl* NM wifi device is wireless. These
tests run the real bash helpers against stub ip/nmcli/iw binaries on PATH and a
synthetic sysfs tree (via _CS_SYS_CLASS_NET), so nothing touches the host network.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COMMON = REPO / "clients" / "lib" / "common.sh"

# Stub `ip`: serves the default route, the `-br link` list and per-device IPv4
# addresses from files in $FAKE. Missing files print nothing.
STUB_IP = r'''#!/bin/bash
case "$*" in
  "route show default") cat "$FAKE/default" 2>/dev/null ;;
  "-br link") cat "$FAKE/links" 2>/dev/null ;;
  "-4 -o addr show dev "*) cat "$FAKE/addr_${@: -1}" 2>/dev/null ;;
esac
exit 0
'''

# Stub `nmcli -g GENERAL.TYPE device show NAME`. A missing answer file means NM
# has no answer for that device, so the stub exits non-zero like a real nmcli.
STUB_NMCLI = r'''#!/bin/bash
name="${@: -1}"
f="$FAKE/nm_$name"
[[ -f "$f" ]] || exit 10
cat "$f"
exit 0
'''

# Stub `iw dev IFACE link`: prints the TX line from $FAKE/iw_IFACE.
STUB_IW = r'''#!/bin/bash
cat "$FAKE/iw_$2" 2>/dev/null
exit 0
'''


class Host:
    """A fake Linux host: stub binaries, a synthetic sysfs tree, and fixtures."""

    def __init__(self, tmp_path):
        self.fake = tmp_path / "fake"
        self.sys = tmp_path / "sys"
        self.bin = tmp_path / "bin"
        for d in (self.fake, self.sys, self.bin):
            d.mkdir()
        for name, body in (("ip", STUB_IP), ("nmcli", STUB_NMCLI), ("iw", STUB_IW)):
            p = self.bin / name
            p.write_text(body)
            p.chmod(0o755)
        self.links = []

    def link(self, name):
        """Add an interface to the `ip -br link` listing, in order."""
        self.links.append(f"{name:<16} UP 00:11:22:33:44:55 <BROADCAST,UP>")

    def nic(self, name, *, wireless=False, phy80211=False, device=True, type_="1"):
        """Create a sysfs entry for an interface (device link, type, radio dirs)."""
        d = self.sys / name
        d.mkdir()
        if wireless:
            (d / "wireless").mkdir()
        if phy80211:
            (d / "phy80211").mkdir()
        if device:
            (d / "device").mkdir()
        (d / "type").write_text(type_ + "\n")

    def nm(self, name, value):
        """NetworkManager GENERAL.TYPE answer for an interface."""
        (self.fake / f"nm_{name}").write_text(value + "\n")

    def addr(self, name, cidr):
        """IPv4 address line for an interface, as `ip -4 -o addr show` prints it."""
        (self.fake / f"addr_{name}").write_text(
            f"2: {name}    inet {cidr} brd 0.0.0.0 scope global {name}\n"
        )

    def default(self, dev, addr="10.0.0.5/24"):
        """Default route via `dev`, plus a real address so the APIPA guard passes."""
        (self.fake / "default").write_text(f"default via 10.0.0.1 dev {dev} proto dhcp\n")
        self.addr(dev, addr)

    def iw_tx(self, name, tx_line):
        """`iw dev NAME link` TX line, which decides the 802.11 standard."""
        (self.fake / f"iw_{name}").write_text(f"\tTX: {tx_line}\n")

    def run(self, body):
        """Source common.sh and run `body` in bash; return its stdout."""
        (self.fake / "links").write_text(
            "lo               UNKNOWN        00:00:00:00:00:00 <LOOPBACK,UP,LOWER_UP>\n"
            + "".join(line + "\n" for line in self.links)
        )
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}:{os.environ.get('PATH', '')}"
        env["FAKE"] = str(self.fake)
        env["_CS_SYS_CLASS_NET"] = str(self.sys)
        result = subprocess.run(
            ["bash", "-c", f'source "{COMMON}" >/dev/null 2>&1; {body}'],
            env=env, capture_output=True, text=True, timeout=30,
        )
        return result.stdout.strip()

    def media(self, name):
        return self.run(f"_adapter_media_type {name}")

    def wlan(self):
        return self.run("detect_wlan_adapter; printf %s \"$wladapter\"")

    def eth(self):
        return self.run("detect_eth_adapter; printf %s \"$eadapter\"")

    def inventory(self):
        return json.loads(self.run("detect_adapter_inventory; printf %s \"$adapters_json\""))

    def phy(self):
        return self.run("detect_phy_type; printf %s \"$phy_type\"")


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


# --- Per-interface classification ---------------------------------------------

def test_enx_usb_ethernet_is_wired_from_sysfs(host):
    host.nic("enx001122334455")
    host.link("enx001122334455")
    assert host.media("enx001122334455") == "wired"
    assert host.eth() == "enx001122334455"
    assert host.wlan() == ""


def test_enx_proven_radio_is_wireless_by_sysfs_not_name(host):
    # An enx* name would be "wired" under the old name-only rule. The phy80211 dir proves it is a radio.
    host.nic("enx0011223344ff", phy80211=True)
    host.link("enx0011223344ff")
    assert host.media("enx0011223344ff") == "wireless"
    assert host.wlan() == "enx0011223344ff"
    assert host.eth() == ""


def test_wlp_and_wlo_radios_fall_back_to_name_when_sysfs_absent(host):
    host.link("wlp3s0")
    host.link("wlo1")
    assert host.media("wlp3s0") == "wireless"
    assert host.media("wlo1") == "wireless"
    assert host.wlan() == "wlp3s0"


def test_wlo_radio_with_sysfs_wireless_dir(host):
    host.nic("wlo1", wireless=True)
    host.link("wlo1")
    assert host.media("wlo1") == "wireless"


def test_non_wl_name_nm_wifi_is_wireless(host):
    host.nic("ra0", device=True)
    host.nm("ra0", "wifi")
    host.link("ra0")
    assert host.media("ra0") == "wireless"
    assert host.wlan() == "ra0"


def test_non_wl_name_nm_802_11_alias_is_wireless_without_sysfs(host):
    host.nm("ath9", "802-11-wireless")
    host.link("ath9")
    assert host.media("ath9") == "wireless"


def test_wifi_p2p_device_is_not_a_wired_port(host):
    """Positive P2P metadata must beat a physical-looking sysfs interface."""
    host.nic("enp2s0"); host.nm("enp2s0", "wifi-p2p")
    assert host.media("enp2s0") == "other"


def test_virtual_and_cellular_are_other_not_wired_or_wireless(host):
    host.nic("br0", device=False, type_="1")
    host.nm("br0", "bridge")
    host.nic("wwan0", device=False, type_="65534")
    host.nm("wwan0", "gsm")
    host.nic("enx9", device=True, type_="1")
    host.nm("enx9", "gsm")  # a USB modem named enx*: NM says cellular, so it is other
    for name in ("br0", "wwan0", "enx9"):
        host.link(name)
    assert host.media("br0") == "other"
    assert host.media("wwan0") == "other"
    assert host.media("enx9") == "other"
    assert host.wlan() == "" and host.eth() == ""


def test_virtual_without_sysfs_is_other_even_with_eth_name(host):
    host.nm("eth7", "bridge")
    host.link("eth7")
    assert host.media("eth7") == "other"
    assert host.eth() == ""


def test_nm_ethernet_name_free_is_wired(host):
    host.nm("lan9", "ethernet")
    host.link("lan9")
    assert host.media("lan9") == "wired"
    assert host.eth() == "lan9"


def test_sysfs_without_nm_answer_uses_device_and_type(host):
    host.nic("enx3", device=True, type_="1")
    host.nic("usb9", device=True, type_="519")  # not ARPHRD_ETHER, so not wired
    host.link("enx3")
    host.link("usb9")
    assert host.media("enx3") == "wired"
    assert host.media("usb9") == "other"


def test_at_peer_suffix_is_stripped(host):
    host.nic("enx5", device=True, type_="1")
    host.link("enx5@if12")
    assert host.media("enx5@if12") == "wired"
    assert host.eth() == "enx5"


def test_loopback_is_never_a_candidate(host):
    host.nm("lo", "wifi")
    assert host.wlan() == ""


# --- Selectors: one deterministic target --------------------------------------

def test_multiple_wired_candidates_pick_the_first_listed(host):
    for name in ("enx1", "enx2"):
        host.nic(name)
        host.link(name)
    host.link("wlp3s0")
    host.link("wlo1")
    assert host.eth() == "enx1"


def test_multiple_radios_pick_the_first_listed(host):
    host.link("enx7")
    host.nic("enx7", phy80211=True)
    host.link("wlp2s0")
    host.link("wlo1")
    assert host.wlan() == "enx7"


# --- Management (APIPA) skip -----------------------------------------------------

@pytest.mark.parametrize("apipa", ["169.254.9.9/16", "169.253.1.1/16"])
def test_ethernet_selector_skips_apipa_management_nic(host, apipa):
    host.nic("enx1")
    host.nic("enx2")
    host.link("enx1")
    host.link("enx2")
    host.addr("enx1", apipa)
    assert host.eth() == "enx2"


def test_inventory_still_lists_apipa_management_nic(host):
    host.nic("enx1")
    host.nic("enx2")
    host.link("enx1")
    host.link("enx2")
    host.addr("enx1", "169.254.9.9/16")
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["enx1"]["media_type"] == "wired"
    assert by_name["enx2"]["media_type"] == "wired"
    assert host.eth() == "enx2"


# --- Inventory and active PHY agreement -------------------------------------------

def test_inventory_and_active_phy_agree_for_wired_default(host):
    host.nic("enx1")
    host.link("enx1")
    host.default("enx1")
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["enx1"]["media_type"] == "wired"
    assert by_name["enx1"]["is_default_route"] is True
    assert host.phy() == "ethernet"


def test_inventory_and_active_phy_agree_for_enx_radio_default(host):
    host.nic("enx4", phy80211=True)
    host.link("enx4")
    host.default("enx4")
    host.iw_tx("enx4", "200.0 MBit/s HT-MCS 7 short GI")
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["enx4"]["media_type"] == "wireless"
    assert host.phy() == "802.11n"


def test_active_phy_uses_802_11ac_for_wlp_radio(host):
    host.link("wlp3s0")
    host.default("wlp3s0")
    host.iw_tx("wlp3s0", "866.7 MBit/s VHT-MCS 9 80MHz short GI VHT-NSS 2")
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["wlp3s0"]["media_type"] == "wireless"
    assert host.phy() == "802.11ac"


def test_no_default_route_stays_unknown(host):
    host.nic("enx1")
    host.link("enx1")
    assert host.phy() == "unknown"


def test_apipa_only_default_iface_stays_unknown(host):
    host.nic("enx1")
    host.link("enx1")
    host.default("enx1", addr="169.254.4.4/16")
    assert host.phy() == "unknown"


# --- Transport readiness (sim_transport_available) and is_management ----------

def _transport(host, phy_assign, extra=""):
    """Run sim_transport_available for a given sim_phy; return (rc, stdout)."""
    out = host.run(f'sim_phy="{phy_assign}"; {extra} sim_transport_available; printf "rc=%s" "$?"')
    return int(out.split("rc=")[-1]), out


@pytest.mark.parametrize("apipa", ["169.253.10.4/16", "169.254.10.4/16"])
def test_ethernet_sim_with_only_management_wired_is_unavailable(host, apipa):
    """A wired management NIC (169.253/169.254) is not usable transport; inventory marks it management."""
    host.nic("eth0")
    host.link("eth0")
    host.addr("eth0", apipa)
    rc, _ = _transport(host, "ethernet")
    assert rc == 1
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["eth0"]["media_type"] == "wired"
    assert by_name["eth0"]["is_management"] is True


def test_wireless_sim_with_only_wired_hardware_is_unavailable(host):
    """A wireless sim with only wired hardware has no radio transport."""
    host.nic("eth0")
    host.link("eth0")
    host.addr("eth0", "10.0.0.5/24")
    rc, _ = _transport(host, "wireless")
    assert rc == 1


def test_ethernet_sim_with_only_wireless_hardware_is_unavailable(host):
    """An ethernet sim with only a radio has no wired transport."""
    host.nic("wlp2s0", wireless=True, phy80211=True)
    host.link("wlp2s0")
    host.addr("wlp2s0", "10.0.0.6/24")
    rc, _ = _transport(host, "ethernet")
    assert rc == 1


@pytest.mark.parametrize("phy_assign", ["unknown", "", "bogus"])
def test_unknown_or_invalid_sim_phy_is_unavailable_even_with_hardware(host, phy_assign):
    """Unknown, empty or invalid sim_phy is unavailable even when both radios are present."""
    host.nic("eth0")
    host.link("eth0")
    host.addr("eth0", "10.0.0.5/24")
    host.nic("wlp2s0", wireless=True, phy80211=True)
    host.link("wlp2s0")
    rc, _ = _transport(host, phy_assign)
    assert rc == 1


@pytest.mark.parametrize("phy_assign,name,nic_kwargs", [
    ("ethernet", "eth0", {}),
    ("wireless", "wlp2s0", {"wireless": True, "phy80211": True}),
])
def test_matching_physical_interface_without_address_is_available(host, phy_assign, name, nic_kwargs):
    """Presence only: a matching interface with no address or default route is available."""
    host.nic(name, **nic_kwargs)
    host.link(name)
    rc, _ = _transport(host, phy_assign)
    assert rc == 0


def test_wireless_with_link_local_address_stays_available_and_not_management(host):
    """Wireless 169.254 is recovery transport: available, and inventory is_management false."""
    host.nic("wlp2s0", wireless=True, phy80211=True)
    host.link("wlp2s0")
    host.addr("wlp2s0", "169.254.10.4/16")
    rc, _ = _transport(host, "wireless")
    assert rc == 0
    by_name = {a["name"]: a for a in host.inventory()}
    assert by_name["wlp2s0"]["media_type"] == "wireless"
    assert by_name["wlp2s0"]["is_management"] is False


def test_transport_check_keeps_caller_globals_unchanged(host):
    """The check uses local selector globals; a caller's wladapter/eadapter are left alone."""
    host.nic("wlp2s0", wireless=True, phy80211=True)
    host.link("wlp2s0")
    out = host.run('sim_phy=wireless; wladapter=keep-radio; eadapter=keep-wire; '
                   'sim_transport_available; printf "rc=%s w=%s e=%s" "$?" "$wladapter" "$eadapter"')
    assert out == "rc=0 w=keep-radio e=keep-wire"
