"""USB-table media survives payload delivery and wins on every client refresh."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from command_queue import CSSettings
from local_store import _hub_config_list_value

ROOT = Path(__file__).resolve().parents[2]
COMMON = ROOT / "clients/lib/common.sh"


@pytest.mark.parametrize("dtype,expected", [("wired", "ethernet"), ("wireless", "wireless")])
def test_usb_table_payload_and_client_refresh_keep_the_media(tmp_path, dtype, expected):
    """Re-saving a VID list and refreshing server config cannot lose its type."""
    row = {"vidpid": "abcd:0123", "type": dtype, "label": "test adapter"}
    rows = _hub_config_list_value("usb_vidpids", ["ABCD:0123"], [row])
    settings = CSSettings(tmp_path / "data", ROOT / "configs")
    settings.update({"usb_vidpids": json.dumps(rows)})
    reloaded = CSSettings(tmp_path / "data", ROOT / "configs")
    payload = reloaded.usb_config_payload()
    assert payload["vidpids"] == [row]

    # PXMX's producer contract maps the wire type to this canonical hint.
    # A legacy producer's literal `wired` hint is also supported below.
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_text(f"sim_phy={expected}\n")
    result = run_phy(tmp_path, hint, """
for fresh in wireless ethernet wireless; do
  sim_phy="$fresh"
  resolve_sim_phy || exit 1
  printf '%s\\n' "$sim_phy"
done
""")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [expected] * 3


def run_phy(tmp_path, hint, body):
    """Run the real resolver without touching the workstation's network/files."""
    env = dict(os.environ, COMMON=str(COMMON), _CS_PHY_OVERRIDE_FILE=str(hint),
               LOG_FILE=str(tmp_path / "sim.log"))
    return subprocess.run(["bash", "-c", 'source "$COMMON"; ' + body],
                          env=env, cwd=tmp_path, text=True, capture_output=True, timeout=10)


@pytest.mark.parametrize("content", [b"sim_phy=wired", b"sim_phy=wired\n", b"sim_phy=wired\r\n"])
def test_legacy_wired_hint_heals_without_recloning(tmp_path, content):
    """The already-deployed override format becomes an effective Ethernet intent."""
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_bytes(content)
    result = run_phy(tmp_path, hint, 'sim_phy=wireless; resolve_sim_phy; printf "%s" "$sim_phy"')
    assert result.returncode == 0
    assert result.stdout == "ethernet"


@pytest.mark.parametrize("configured,expected", [("wired", "ethernet"), ("ethernet", "ethernet"),
                                                ("wireless", "wireless")])
def test_no_usb_hint_preserves_configured_transport(tmp_path, configured, expected):
    """Adapter presence must not silently choose another configured transport."""
    result = run_phy(tmp_path, tmp_path / "absent", f'sim_phy={configured}; resolve_sim_phy; echo "$sim_phy"')
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("content", [
    b"", b"sim_phy=other\n", b"sim_phy=wireless\nsim_phy=wired\n",
    b"sim_phy=wired\0", b"sim_phy=wireless\n\n",
    b"sim_phy=$(touch injected)\n", b"sim_phy=wired; touch injected\n",
])
def test_invalid_or_executable_hint_fails_closed(tmp_path, content):
    """Never execute the override file or silently replace invalid data with Wi-Fi."""
    hint = tmp_path / "usb-phy-override.conf"
    hint.write_bytes(content)
    result = run_phy(tmp_path, hint, """
sim_phy=wireless
resolve_sim_phy
status=$?
printf '%s:%s' "$status" "$sim_phy"
""")
    assert result.stdout == "1:unknown"
    assert "network actions disabled" in result.stderr
    assert not (tmp_path / "injected").exists()


# ── Backend contract: reported USB media hint (sim_config / sim_quota_engine) ──
# The client reports config.usb_sim_phy from its certified USB type. That hint
# is validated once, wins over the bucket/global/profile sim_phy, and narrows
# the engine's media gate to the adapters the client actually has.

import asyncio  # noqa: E402
import configparser  # noqa: E402
import logging  # noqa: E402
import sys  # noqa: E402

SRC = ROOT / "lm-spoke" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from client_registry import ClientRegistry  # noqa: E402
from sim_config import (  # noqa: E402
    bucket_for, effective_client_fields, usb_phy_from_config, username_for)
from sim_quota_engine import SimQuotaEngine  # noqa: E402

HOST = "lab-client-01"
BOTH = [{"name": "eth0", "media_type": "wired"},
        {"name": "wlan0", "media_type": "wireless"}]
WIRED_ONLY = [{"name": "eth0", "media_type": "wired"}]
WIRELESS_ONLY = [{"name": "wlan0", "media_type": "wireless"}]


def _conf(**sections):
    """A ConfigParser built from {section: {key: value}} (no interpolation)."""
    parser = configparser.ConfigParser(interpolation=None)
    for name, kv in sections.items():
        parser[name] = kv
    return parser


def _engine():
    """A SimQuotaEngine without __init__: the media helpers need no spoke."""
    return SimQuotaEngine.__new__(SimQuotaEngine)


def _client(adapters, config=None):
    """A registry-shaped client with the given adapter inventory and config."""
    return {"adapters": adapters, "config": config or {}}


@pytest.mark.parametrize("config,expected", [
    (None, None),
    ({}, None),
    ({"usb_sim_phy": ""}, None),
    ({"usb_sim_phy": None}, "unknown"),
    ({"usb_sim_phy": "wired"}, "ethernet"),
    ({"usb_sim_phy": "ethernet"}, "ethernet"),
    ({"usb_sim_phy": "wireless"}, "wireless"),
    ({"usb_sim_phy": "unknown"}, "unknown"),
    ({"usb_sim_phy": "Wired"}, "unknown"),
    ({"usb_sim_phy": " wired"}, "unknown"),
    ({"usb_sim_phy": "wired "}, "unknown"),
    ({"usb_sim_phy": "WIRELESS"}, "unknown"),
    ({"usb_sim_phy": "other"}, "unknown"),
    ({"usb_sim_phy": "   "}, "unknown"),
    ({"usb_sim_phy": True}, "unknown"),
    ({"usb_sim_phy": 1}, "unknown"),
    ({"usb_sim_phy": ["wired"]}, "unknown"),
    ({"usb_sim_phy": {"a": 1}}, "unknown"),
    (["wired"], "unknown"),
    ("wired", "unknown"),
])
def test_usb_phy_from_config_validates_hint(config, expected):
    """Only exact spellings are accepted; everything else fails closed."""
    assert usb_phy_from_config(config) == expected


def test_usb_phy_diagnostic_never_echoes_raw_value(caplog):
    """Malformed hints are logged by type only, never as raw content."""
    secret = "wired; rm -rf /tmp/x $(id)"
    with caplog.at_level(logging.WARNING, logger="CSConfig"):
        assert usb_phy_from_config({"usb_sim_phy": secret}) == "unknown"
    assert secret not in caplog.text
    assert "string" in caplog.text


@pytest.mark.parametrize("layer", ["simulation", "bucket", "user"])
def test_usb_hint_beats_every_profile_layer(layer):
    """A reported wired USB type wins over a contrary global, bucket or user profile."""
    bucket = bucket_for(HOST)
    user = username_for(HOST)
    sim_conf = _conf(simulation={"sim_phy": "wireless"} if layer == "simulation" else {},
                     **({bucket: {"sim_phy": "wireless"}} if layer == "bucket" else {}))
    user_conf = _conf(**({user: {"sim_phy": "wireless"}} if layer == "user" else {}))
    # Control: with no hint, the profile's wireless value is what the client gets.
    _, control = effective_client_fields(HOST, sim_conf, user_conf, "", {})
    assert control["sim_phy"] == "wireless"
    _, cfg = effective_client_fields(HOST, sim_conf, user_conf, "", {"usb_sim_phy": "wired"})
    assert cfg["sim_phy"] == "ethernet"
    assert cfg["usb_sim_phy"] == "ethernet"


def test_hint_does_not_change_server_site_ssid_or_sim_id():
    """Only sim_phy changes; the server-derived Site, SSID and Sim-ID stay put."""
    bucket = bucket_for(HOST)
    sim_conf = _conf(simulation={"sim_phy": "ethernet", "wsite": "SiteA", "ssid": "LabNet"})
    sim_id, cfg = effective_client_fields(
        HOST, sim_conf, None, "stale-id", {"usb_sim_phy": "wireless", "wsite": "Reported"})
    assert sim_id == bucket
    assert cfg["wsite"] == "SiteA"
    assert cfg["ssid"] == "LabNet"
    assert cfg["sim_phy"] == "wireless"


def test_no_hint_reported_sim_phy_cannot_override_profile():
    """Without a USB hint, the client's self-reported sim_phy never wins."""
    sim_conf = _conf(simulation={"sim_phy": "ethernet"})
    _, cfg = effective_client_fields(HOST, sim_conf, None, "", {"sim_phy": "wireless"})
    assert cfg["sim_phy"] == "ethernet"
    assert "usb_sim_phy" not in cfg


def test_legacy_client_without_hint_or_sim_conf_is_unchanged():
    """A legacy client with no sim_conf keeps its reported values exactly."""
    _, cfg = effective_client_fields(HOST, None, None, "", {"sim_phy": "wireless"})
    assert cfg == {"sim_phy": "wireless"}


def test_hint_applies_without_sim_conf():
    """A reported USB type still becomes the effective sim_phy with no sim_conf."""
    _, cfg = effective_client_fields(HOST, None, None, "", {"usb_sim_phy": "wired", "sim_phy": "wireless"})
    assert cfg["sim_phy"] == "ethernet"
    assert cfg["usb_sim_phy"] == "ethernet"


@pytest.mark.parametrize("bad", [True, 1, ["wired"], {"x": 1}, "Wired"])
def test_malformed_hint_fails_closed_without_throwing(bad):
    """A malformed hint resolves to unknown and never raises."""
    sim_conf = _conf(simulation={"sim_phy": "ethernet"})
    _, with_conf = effective_client_fields(HOST, sim_conf, None, "", {"usb_sim_phy": bad})
    _, no_conf = effective_client_fields(HOST, None, None, "", {"usb_sim_phy": bad})
    assert with_conf["sim_phy"] == "unknown"
    assert no_conf["sim_phy"] == "unknown"


def test_non_mapping_config_fails_closed_without_throwing():
    """A reported config that is not a mapping fails closed instead of raising."""
    _, cfg = effective_client_fields(HOST, None, None, "", ["wired"])
    assert cfg["sim_phy"] == "unknown"


def test_hint_narrows_dual_adapter_to_the_usb_type():
    """A dual-adapter client follows its certified USB type for media sims."""
    eng = _engine()
    wired = _client(BOTH, {"usb_sim_phy": "wired"})
    wireless = _client(BOTH, {"usb_sim_phy": "wireless"})
    assert eng._client_media(wired) == {"wired"}
    assert eng._media_ok(wired, "port_flap") is True
    assert eng._media_ok(wired, "assoc_fail") is False
    assert eng._client_media(wireless) == {"wireless"}
    assert eng._media_ok(wireless, "assoc_fail") is True
    assert eng._media_ok(wireless, "port_flap") is False


def test_no_hint_dual_adapter_keeps_legacy_inventory():
    """Without a hint, a dual-adapter client keeps both media (legacy)."""
    eng = _engine()
    c = _client(BOTH, {})
    assert eng._client_media(c) == {"wired", "wireless"}
    assert eng._media_ok(c, "assoc_fail") is True
    assert eng._media_ok(c, "port_flap") is True


def test_no_hint_single_adapter_keeps_legacy_inventory():
    """Without a hint, a wired-only client still reports only wired."""
    eng = _engine()
    assert eng._client_media(_client(WIRED_ONLY, {})) == {"wired"}


@pytest.mark.parametrize("hint,adapters", [
    ("ethernet", WIRELESS_ONLY),
    ("wireless", WIRED_ONLY),
])
def test_hint_never_creates_media_the_adapters_lack(hint, adapters):
    """A hint can narrow the inventory but never adds a media type the client lacks."""
    eng = _engine()
    c = _client(adapters, {"usb_sim_phy": hint})
    assert eng._client_media(c) == set()
    assert eng._media_ok(c, "port_flap") is False
    assert eng._media_ok(c, "assoc_fail") is False


@pytest.mark.parametrize("config", [
    {"usb_sim_phy": "unknown"},
    {"usb_sim_phy": True},
    {"usb_sim_phy": "Wired"},
    ["wired"],
])
def test_unknown_or_malformed_hint_keeps_no_media(config):
    """Unknown or malformed hints fail closed: no media-tagged sim qualifies."""
    eng = _engine()
    c = _client(BOTH, config)
    assert eng._client_media(c) == set()
    assert eng._media_ok(c, "assoc_fail") is False
    assert eng._media_ok(c, "port_flap") is False


@pytest.mark.parametrize("sim_id", ["dns_fail", "auth_fail", "assoc_fail", "port_flap", ""])
@pytest.mark.parametrize("config", [
    {"usb_sim_phy": "unknown"},
    {"usb_sim_phy": "Wired"},
    {"usb_sim_phy": True},
    ["wired"],
])
def test_unknown_or_malformed_hint_blocks_every_quota_type(sim_id, config):
    """An unknown transport runs no simulation, so it holds no quota of any type."""
    eng = _engine()
    assert eng._media_ok(_client(BOTH, config), sim_id) is False
    assert eng._media_ok(_client([], config), sim_id) is False


@pytest.mark.parametrize("sim_id", ["dns_fail", "auth_fail"])
@pytest.mark.parametrize("config", [{}, {"wsite": "MIA"}])
def test_absent_hint_keeps_media_agnostic_eligibility_with_no_inventory(sim_id, config):
    """Legacy clients (no hint, no inventory) keep qualifying for 'any' sims."""
    assert _engine()._media_ok(_client([], config), sim_id) is True


@pytest.mark.parametrize("hint,adapters", [
    ("wired", WIRED_ONLY), ("ethernet", WIRED_ONLY), ("wireless", WIRELESS_ONLY),
])
@pytest.mark.parametrize("sim_id", ["dns_fail", "auth_fail"])
def test_valid_hint_still_qualifies_media_agnostic_sims(hint, adapters, sim_id):
    """A valid certified hint keeps 'any' sims eligible on the matching media."""
    assert _engine()._media_ok(_client(adapters, {"usb_sim_phy": hint}), sim_id) is True


@pytest.mark.parametrize("sim_id", ["dns_fail", "assoc_fail", "port_flap", ""])
def test_config_sim_phy_unknown_without_hint_blocks_all_quotas(sim_id):
    """A stale config sim_phy 'unknown' with no USB hint blocks every quota type."""
    assert _engine()._media_ok(_client(BOTH, {"sim_phy": "unknown"}), sim_id) is False


def test_valid_usb_hint_overrides_stale_unknown_sim_phy():
    """A certified hint wins over a stale config sim_phy of 'unknown'."""
    eng = _engine()
    c = _client(BOTH, {"usb_sim_phy": "wired", "sim_phy": "unknown"})
    assert eng._media_ok(c, "dns_fail") is True
    assert eng._media_ok(c, "port_flap") is True
    assert eng._media_ok(c, "assoc_fail") is False


def test_registry_report_without_hint_clears_stale_hint(tmp_path):
    """Each report replaces the stored config, so an absent hint clears the old one."""
    reg = ClientRegistry(tmp_path)
    snapshots = []

    async def run():
        await reg.apply_status(HOST, {"config": {"usb_sim_phy": "wired"}, "adapters": BOTH})
        snapshots.append((dict(reg.clients[HOST]["config"]), _engine()._client_media(reg.clients[HOST])))
        await reg.apply_status(HOST, {"config": {"sim_phy": "wireless"}, "adapters": BOTH})
        snapshots.append((dict(reg.clients[HOST]["config"]), _engine()._client_media(reg.clients[HOST])))

    asyncio.run(run())
    (hinted_cfg, hinted_media), (cleared_cfg, cleared_media) = snapshots
    assert hinted_cfg["usb_sim_phy"] == "wired"
    assert hinted_media == {"wired"}
    assert "usb_sim_phy" not in cleared_cfg
    assert cleared_media == {"wired", "wireless"}


# ── Readiness and management-adapter gate (T3 / standard transport split) ──
# is_management marks a wired 169.253/169.254 APIPA management NIC. It is never
# sim media. sim_transport_ready is the client's own readiness verdict: only a
# strict JSON true lets it run standard sims; any other value fails closed.

WIRED_MGMT = [{"name": "eth0", "media_type": "wired", "is_management": True}]
BOTH_MGMT_WIRED = [{"name": "eth0", "media_type": "wired", "is_management": True},
                   {"name": "wlan0", "media_type": "wireless", "is_management": False}]


def test_management_only_wired_inventory_is_not_media():
    """A wired management NIC never counts as wired sim media, even with a wired hint."""
    eng = _engine()
    c = _client(WIRED_MGMT, {"usb_sim_phy": "wired"})
    assert eng._client_media(c) == set()
    assert eng._media_ok(c, "port_flap") is False
    assert eng._media_ok(c, "dns_fail") is False


def test_dual_adapter_management_wired_keeps_wireless_hint_working():
    """Dual adapters: the management wired NIC is excluded; the wireless hint still runs."""
    eng = _engine()
    c = _client(BOTH_MGMT_WIRED, {"usb_sim_phy": "wireless"})
    assert eng._client_media(c) == {"wireless"}
    assert eng._media_ok(c, "assoc_fail") is True
    assert eng._media_ok(c, "port_flap") is False


def test_no_hint_management_wired_is_not_media_for_tagged_sims():
    """Without a hint, a management-only wired NIC still cannot qualify a wired sim."""
    eng = _engine()
    c = _client(WIRED_MGMT, {})
    assert eng._client_media(c) == set()
    assert eng._media_ok(c, "port_flap") is False
    assert eng._media_ok(c, "dns_fail") is True


@pytest.mark.parametrize("ready", [False, None, "true", 1, "yes", [True], {"ok": True}, 0])
@pytest.mark.parametrize("sim_id", ["dns_fail", "port_flap", ""])
def test_readiness_not_strict_true_blocks_every_quota(ready, sim_id):
    """Anything but JSON true fails closed for every quota, even with good inventory."""
    eng = _engine()
    c = _client(BOTH, {"usb_sim_phy": "wired", "sim_transport_ready": ready})
    assert eng._media_ok(c, sim_id) is False


@pytest.mark.parametrize("sim_id", ["dns_fail", "port_flap", ""])
def test_readiness_false_is_not_overridden_by_good_inventory(sim_id):
    """Readiness false wins over a valid hint with matching adapters."""
    eng = _engine()
    c = _client(BOTH, {"usb_sim_phy": "wired", "sim_transport_ready": False})
    assert eng._media_ok(c, sim_id) is False


@pytest.mark.parametrize("sim_id", ["dns_fail", "port_flap", "assoc_fail", ""])
@pytest.mark.parametrize("adapters", [WIRELESS_ONLY, WIRED_MGMT])
def test_readiness_true_never_overrides_missing_or_management_inventory(sim_id, adapters):
    """Readiness true cannot override a valid hint whose matching media is missing or management-only."""
    eng = _engine()
    c = _client(adapters, {"usb_sim_phy": "wired", "sim_transport_ready": True})
    assert eng._media_ok(c, sim_id) is False


def test_readiness_true_with_matching_hint_qualifies():
    """A strict true readiness with a matching non-management adapter keeps the old result."""
    eng = _engine()
    c = _client(BOTH, {"usb_sim_phy": "wired", "sim_transport_ready": True})
    assert eng._media_ok(c, "dns_fail") is True
    assert eng._media_ok(c, "port_flap") is True
    assert eng._media_ok(c, "assoc_fail") is False


def test_missing_readiness_field_keeps_legacy_behaviour():
    """An old payload with no readiness field keeps the legacy hint/inventory behaviour."""
    eng = _engine()
    c = _client(BOTH, {"usb_sim_phy": "wired"})
    assert "sim_transport_ready" not in c["config"]
    assert eng._media_ok(c, "port_flap") is True
    assert eng._media_ok(c, "assoc_fail") is False


def test_old_payload_with_valid_hint_still_requires_matching_inventory():
    """A pre-readiness payload with a valid hint and no matching media still fails closed."""
    eng = _engine()
    assert eng._media_ok(_client(WIRELESS_ONLY, {"usb_sim_phy": "wired"}), "dns_fail") is False
    assert eng._media_ok(_client(WIRED_MGMT, {"usb_sim_phy": "wired"}), "dns_fail") is False


def test_readiness_without_hint_is_strict_but_does_not_need_inventory():
    """Readiness true with no hint keeps the media-agnostic presence/any path."""
    eng = _engine()
    assert eng._media_ok(_client([], {"sim_transport_ready": True}), "dns_fail") is True
    assert eng._media_ok(_client([], {"sim_transport_ready": "true"}), "dns_fail") is False
