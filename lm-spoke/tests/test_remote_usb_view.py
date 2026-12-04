"""Source checks for Remote USB controls in the Client-Sim WebUI copy."""

import json
import subprocess
import textwrap
from pathlib import Path


_VIEW = (Path(__file__).resolve().parents[1] / "static" / "sim-views.js").read_text()


def test_remote_usb_form_stays_guarded_and_outside_telemetry_refresh():
    """Keep the pairing form safe from stale navigation and telemetry rerenders."""
    no_refresh = _VIEW.split("const CS_NO_REFRESH = new Set([", 1)[1].split("]);", 1)[0]
    assert "'VM Server::Remote USB'" in no_refresh
    assert "currentSubChild === 'Remote USB'" in _VIEW
    assert "data-remote-usb-action=\"pair\"" in _VIEW
    assert "data-remote-usb-action=\"unpair\"" in _VIEW


def test_remote_usb_rollback_errors_render_the_structured_status():
    """Show structured transaction outcomes as readable operator feedback."""
    assert "function csRemoteUsbErrorMessage(detail, fallback)" in _VIEW
    assert "detail.compensation || {}" in _VIEW
    assert "csRemoteUsbErrorMessage(data && data.detail, fallback)" in _VIEW


def test_remote_usb_missing_delivery_status_is_not_reported_as_success():
    """Require both known host outcomes before showing an acknowledged toast."""
    assert "delivery.length !== 2" in _VIEW
    assert "knownDeliveryStatuses.has(item.status)" in _VIEW
    assert "delivery status is incomplete; verify both hosts." in _VIEW
    delivery = _VIEW.split("const failed = delivery.some", 1)[1]
    assert delivery.index("if (failed)") < delivery.index("if (incomplete)")


def test_remote_usb_missing_runtime_status_is_not_reported_as_waiting():
    """Distinguish unavailable or unreported agents from a waiting state."""
    assert "remote.runtime_status || 'not reported'" in _VIEW
    assert ": 'unavailable'" in _VIEW


def test_remote_usb_runtime_messages_have_diagnostic_rows():
    """Source contains labeled diagnostic rows from runtime_message fields."""
    assert "runtime_message" in _VIEW
    assert "Exporter:" in _VIEW
    assert "Importer:" in _VIEW
    assert "mt-1 text-slate-600" in _VIEW
    assert "csEscape(exporterMsg)" in _VIEW
    assert "csEscape(importerMsg)" in _VIEW


# ── Behavioural tests: the real view functions, run under Node ──────────────

_JS_SRC = _VIEW
_INVENTORY_FNS = ["csRemoteUsbInventory", "csLastSeen"]
_DONGLE_FNS = ["csDongleCounts", "csDongleTitle", "csDongleTriplet", "csDongleStats"]
_JS_FIXTURE = textwrap.dedent("""\
    function csEscape(s) {
        if (s == null || s === false) return '';
        return String(s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }
    function csEmpty(msg, hint) {
        return '<div class="py-16 text-center">'
            + '<p class="text-slate-500 text-sm">' + csEscape(msg) + '</p>'
            + (hint ? '<p class="text-slate-500 text-xs mt-2">' + csEscape(hint) + '</p>' : '')
            + '</div>';
    }
    const _CS_CARD_MIN_PORTS = 2;
    // Tile and layout helpers stubbed to a readable form so tests read tile values.
    function csAgeShort(s) { return s + 's'; }
    function csDiagTile(label, val, hint, tone) { return '[' + label + '|' + val + '|' + hint + '|' + tone + ']'; }
    function csDiagTiles(tiles, cols) { return tiles.join(''); }
    function csDiagSub(text, right) { return text; }
    function csDiagNote(html) { return html; }
    function csTable(headers, rowsHtml) { return rowsHtml; }
    const _CS_CAUSE_STYLE = {};
""")


def _js_function(src, name):
    """Return one top-level JS function's source, found by matching its braces."""
    start = src.index(f"function {name}(")
    i = src.index("{", start)
    depth = 0
    while True:
        if src.startswith("//", i):
            i = src.index("\n", i)
        elif src.startswith("/*", i):
            i = src.index("*/", i) + 2
        elif src[i] in "'\"`":
            quote = src[i]
            i += 1
            while src[i] != quote:
                i += 2 if src[i] == "\\" else 1
            i += 1
        else:
            if src[i] == "{":
                depth += 1
            elif src[i] == "}":
                depth -= 1
                if depth == 0:
                    return src[start:i + 1]
            i += 1


def _js_run(names, expr):
    """Run the named real view functions plus one expression in Node and return its JSON."""
    bundle = "\n".join(_js_function(_JS_SRC, name) for name in names)
    script = f"{_JS_FIXTURE}\n{bundle}\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run(["node", "-"], input=script, capture_output=True,
                         text=True, timeout=10, check=True).stdout
    return json.loads(out)


def _dev(role, bus, **fields):
    """Build one primitive remote_usb.devices record."""
    return {"role": role, "bus_path": bus, **fields}


def _host(agent_id, name, devices=None, status="current", checked=1764800000, error=None):
    """Build one agent; devices=None models a legacy host that reports no inventory list."""
    remote = {"inventory_status": status, "inventory_checked_at": checked, "inventory_error": error}
    if devices is not None:
        remote["devices"] = devices
    return {"agent_id": agent_id, "name": name, "offline": False, "remote_usb": remote}


def _inventory_rows(agents):
    """Render the inventory and return each data row's cell HTML (header excluded)."""
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps(agents)})")
    body = html.rsplit("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return [row.split("</tr>", 1)[0] for row in body.split("<tr>")[1:]]


def test_inventory_same_model_buses_join_only_on_exact_source():
    """Identical dongles on one exporter join to their own importer, never to each other."""
    exporter = _host("exp-agent-uuid-0001", "ExportA", [
        _dev("export", "1-1", vidpid="0bda:8153", product="Dongle", pci_address="0000:00:14.0", port=1),
        _dev("export", "1-2", vidpid="0bda:8153", product="Dongle", pci_address="0000:00:14.0", port=2),
    ])
    importer_one = _host("imp-agent-uuid-0001", "ImportOne", [
        _dev("import", "3-1", vidpid="0bda:8153", source_agent_id="exp-agent-uuid-0001",
             source_bus_path="1-2", vhci_port=3, vmid=101, vm_name="sim-alpha"),
    ])
    importer_two = _host("imp-agent-uuid-0002", "ImportTwo", [
        _dev("import", "3-1", vidpid="0bda:8153", source_agent_id="exp-agent-uuid-0001",
             source_bus_path="1-1", vhci_port=0, vmid=102),
    ])
    rows = _inventory_rows([exporter, importer_one, importer_two])
    assert len(rows) == 2
    bus_one = [r for r in rows if ">1-1</td>" in r]
    bus_two = [r for r in rows if ">1-2</td>" in r]
    assert len(bus_one) == 1 and len(bus_two) == 1
    assert "ImportTwo" in bus_one[0] and "VM 102" in bus_one[0]
    assert "ImportOne" not in bus_one[0] and "sim-alpha" not in bus_one[0]
    assert "ImportOne" in bus_two[0] and "sim-alpha" in bus_two[0] and "VHCI port 3" in bus_two[0]
    assert "ImportTwo" not in bus_two[0]


def test_inventory_missing_or_mismatched_source_is_unknown_origin():
    """No source key, or a key that matches no exact origin bus, stays explicitly unknown."""
    exporter = _host("exp-1", "ExportA", [_dev("export", "1-1", vidpid="0bda:8153")])
    no_source = _host("imp-1", "ImportNoSource", [_dev("import", "3-1", vidpid="0bda:8153", vmid=7)])
    wrong_bus = _host("imp-2", "ImportWrongBus", [
        _dev("import", "3-2", vidpid="0bda:8153", source_agent_id="exp-1", source_bus_path="9-9"),
    ])
    rows = _inventory_rows([exporter, no_source, wrong_bus])
    assert len(rows) == 3
    assert sum("Unknown origin" in r for r in rows) == 2
    export_row = [r for r in rows if ">1-1</td>" in r]
    assert len(export_row) == 1 and "Not imported" in export_row[0]
    assert "ImportNoSource" not in export_row[0] and "ImportWrongBus" not in export_row[0]


def test_inventory_unimported_exports_stay_visible():
    """Ten physical exports with eight imports show two explicit Not imported rows."""
    exports = [_dev("export", f"1-{n}", vidpid="0bda:8153") for n in range(1, 11)]
    imports = [_dev("import", f"3-{n}", vidpid="0bda:8153", source_agent_id="exp-1",
                    source_bus_path=f"1-{n}", vmid=100 + n) for n in range(1, 9)]
    rows = _inventory_rows([_host("exp-1", "ExportA", exports), _host("imp-1", "ImportOne", imports)])
    assert len(rows) == 10
    assert sum("Not imported" in r for r in rows) == 2
    assert sum("Unknown origin" in r for r in rows) == 0


def test_inventory_escapes_names_and_hides_raw_ids_and_keys():
    """Host and VM names are escaped; agent UUIDs and usbip_device_key never render."""
    uuid = "a1b2c3d4-e5f6-4a7b-8c9d-0123456789ab"
    exporter = _host(uuid, "<img src=x onerror=alert(1)>", [
        _dev("export", "1-1", vidpid="0bda:8153", usbip_device_key="KEY-SECRET-998877"),
    ])
    importer = _host("imp-uuid-42", "<b>Importer</b>", [
        _dev("import", "3-1", vidpid="0bda:8153", source_agent_id=uuid, source_bus_path="1-1",
             vmid=5, vm_name='"><script>alert(2)</script>', usbip_device_key="KEY-SECRET-998877"),
    ])
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([exporter, importer])})")
    for leaked in ["<img", "<script>", "<b>Importer", uuid, "imp-uuid-42", "KEY-SECRET"]:
        assert leaked not in html
    assert "&lt;img src=x" in html
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html
    assert "&lt;b&gt;Importer&lt;/b&gt;" in html


def test_inventory_legacy_and_error_hosts_are_not_reported_as_healthy():
    """Missing inventory reads as not reported; error and stale states keep their text."""
    legacy = _host("old-1", "OldHost")
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([legacy])})")
    assert "No physical USB devices verified." in html
    assert "Current" not in html
    errored = _host("err-1", "ErrHost", [_dev("export", "1-1", vidpid="0bda:8153")],
                    status="error", checked=None, error="probe timed out")
    stale = _host("stale-1", "StaleHost", [_dev("local", "2-1", vidpid="0bda:0001")], status="stale")
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([legacy, errored, stale])})")
    assert "Error" in html and "probe timed out" in html
    assert "Stale" in html
    assert "as of not reported" in html
    assert "OldHost" in html and "Not reported" in html


def test_inventory_native_device_and_multiple_importers_are_separate_rows():
    """A native device shows its own host; two importers of one source key get two rows."""
    host = _host("nat-1", "NativeHost", [
        _dev("local", "2-1", vidpid="0bda:8153", product="Native"),
        _dev("export", "1-1", vidpid="0bda:8153"),
    ])
    imp_one = _host("imp-1", "ImportOne", [_dev("import", "3-1", vidpid="0bda:8153",
        source_agent_id="nat-1", source_bus_path="1-1", vmid=1)])
    imp_two = _host("imp-2", "ImportTwo", [_dev("import", "3-2", vidpid="0bda:8153",
        source_agent_id="nat-1", source_bus_path="1-1", vmid=2)])
    rows = _inventory_rows([host, imp_one, imp_two])
    assert len(rows) == 3
    assert sum("ImportOne" in r for r in rows) == 1
    assert sum("ImportTwo" in r for r in rows) == 1
    native = [r for r in rows if ">2-1</td>" in r]
    assert len(native) == 1
    assert "NativeHost" in native[0] and "Native (not exported)" in native[0]


_STALE_EXPORT_HOST = {"proxmox": {
    "present_usb": [
        {"bus_path": "1-1", "usbip_role": "export"},
        {"bus_path": "1-2", "export_intended": True},
        {"bus_path": "1-3"}, {"bus_path": "1-5"}, {"bus_path": "1-6"},
        {"bus_path": "1-7"}, {"bus_path": "1-8"},
    ],
    "usb_state": [{"bus_path": "1-1", "vmid": 101}, {"bus_path": "1-2", "vmid": 102},
                  {"bus_path": "1-3", "vmid": 103}, {"bus_path": "1-8", "vmid": 104},
                  {"bus_path": "1-4", "vmid": 105}],
    "quarantine": [{"bus_path": "1-5"}],
    "excluded": [{"bus_path": "1-6"}],
}}


def test_dongle_exports_are_exclusive_despite_stale_assignment():
    """Exports count only as exported; the buckets sum to present and absent totals hold."""
    h = _STALE_EXPORT_HOST
    d = _js_run(_DONGLE_FNS, f"csDongleCounts({json.dumps(h)})")
    assert d["exported"] == 2
    assert d["inUse"] == 2 and d["avail"] == 1 and d["qt"] == 1 and d["excluded"] == 1
    assert d["present"] == 7
    assert d["inUse"] + d["avail"] + d["qt"] + d["excluded"] + d["exported"] == d["present"]
    assert d["absentAssigned"] == 1
    title = _js_run(_DONGLE_FNS, f"csDongleTitle(csDongleCounts({json.dumps(h)}))")
    assert ("7 certified dongle(s) present = 2 in use + 1 available + 1 quarantined "
            "+ 1 excluded + 2 exported.") in title
    only_export = {"proxmox": {"present_usb": [{"bus_path": "1-1", "usbip_role": "export"}],
                               "usb_state": [], "quarantine": [], "excluded": []}}
    e = _js_run(_DONGLE_FNS, f"csDongleCounts({json.dumps(only_export)})")
    assert e["avail"] == 0 and e["inUse"] == 0 and e["exported"] == 1


def test_dongle_triplet_and_stats_show_the_exported_segment():
    """The triplet always has five segments; the Exported tile appears only when nonzero."""
    triplet = _js_run(_DONGLE_FNS, f"csDongleTriplet(csDongleCounts({json.dumps(_STALE_EXPORT_HOST)}))")
    assert triplet.count('>/</span>') == 4
    assert "Exported" in _js_run(_DONGLE_FNS, f"csDongleStats({json.dumps(_STALE_EXPORT_HOST)})")
    no_export = {"proxmox": {"present_usb": [{"bus_path": "1-3"}],
                             "usb_state": [], "quarantine": [], "excluded": []}}
    assert "Exported" not in _js_run(_DONGLE_FNS, f"csDongleStats({json.dumps(no_export)})")


def test_usb_role_counts_mark_missing_origin_as_unreported_not_native():
    """local, export and import count by usbip_role; no usable role is origin unreported."""
    rows = [{"usbip_role": "local"}, {"usbip_role": "export"}, {"usbip_role": "export"},
            {"usbip_role": "import"}, {"bus_path": "1-9"}, {"usbip_role": "weird"}]
    counts = _js_run(["csUsbRoleCounts"], f"csUsbRoleCounts({json.dumps(rows)})")
    assert counts == {"local": 1, "exported": 2, "imported": 1, "unreported": 2}


def test_card_suspicion_ignores_imported_and_unknown_rows():
    """Virtual ports from imports or unknown roles never group into a physical card."""
    card = "0000:00:14.0"
    local_one = {"bus_path": "1-1", "port": 1, "pci_address": card, "reason": "reset", "usbip_role": "local"}
    local_two = {"bus_path": "1-2", "port": 2, "pci_address": card, "reason": "reset", "usbip_role": "local"}
    virtual = [
        {"bus_path": "2-1", "port": 2, "pci_address": card, "reason": "reset", "usbip_role": "import"},
        {"bus_path": "3-1", "port": 3, "pci_address": card, "reason": "reset", "usbip_role": "unknown"},
        {"bus_path": "2-2", "port": 4, "pci_address": card, "reason": "reset", "usbip_role": "import"},
        {"bus_path": "5-1", "port": 5, "pci_address": card, "reason": "reset"},
        {"bus_path": "5-2", "port": 6, "pci_address": card, "reason": "reset", "usbip_role": "unexpected"},
    ]
    assert _js_run(["csCardSuspicion"], f"csCardSuspicion({json.dumps([local_one] + virtual)}, [])") == []
    groups = _js_run(["csCardSuspicion"], f"csCardSuspicion({json.dumps([local_one, local_two] + virtual)}, [])")
    assert len(groups) == 1 and groups[0]["nPorts"] == 2
    # Export role: local_two as export should still group with local_one.
    local_two_exp = dict(local_two, usbip_role='export')
    groups_exp = _js_run(["csCardSuspicion"], f"csCardSuspicion({json.dumps([local_one, local_two_exp] + virtual)}, [])")
    assert len(groups_exp) == 1 and groups_exp[0]["nPorts"] == 2


def test_inventory_hint_points_card_faults_at_the_exporter():
    """The read-only hint says card faults belong to the exporter, not to a missing import."""
    host = _host("exp-1", "ExportA", [_dev("export", "1-1", vidpid="0bda:8153")])
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([host])})")
    assert "diagnosed on the exporter" in html
    assert "not proof of failed hardware" in html


def test_usb_fleet_totals_are_labelled_as_observations_not_physical_totals():
    """Fleet sums say they are host observations that include imports."""
    assert "${usbs}</b> USB observations" in _JS_SRC
    assert "host observations (includes imports) on cs server" in _JS_SRC
    assert "total on cs server" not in _JS_SRC
    assert "origin unreported" in _JS_SRC


def test_usb_model_state_uses_exact_bus_path_only():
    """A VID:PID match never attributes another dongle's VM or missing state."""
    assert "stateByVp" not in _JS_SRC
    assert _JS_SRC.count("const e = (u.bus_path && stateByBus[u.bus_path]) || {};") == 2


def test_inventory_all_legacy_unknown_empty_is_not_a_verified_zero():
    """Backend legacy shape (devices [], unknown, null checked) is not a proven empty host."""
    legacy = {"agent_id": "old-1", "name": "OldHost", "offline": False, "remote_usb": {
        "devices": [], "inventory_status": "unknown", "inventory_checked_at": None, "inventory_error": None}}
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([legacy])})")
    assert "No physical USB devices reported." not in html
    assert "No physical USB devices verified." in html
    assert "Unknown" in html and "as of not reported" in html and "Not verified" in html


def test_inventory_empty_error_snapshot_keeps_its_error():
    """An error with no devices still shows the error and is never a healthy zero."""
    host = {"agent_id": "err-1", "name": "ErrHost", "offline": False, "remote_usb": {
        "devices": [], "inventory_status": "error", "inventory_checked_at": 1764800000,
        "inventory_error": "probe timed out"}}
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([host])})")
    assert "probe timed out" in html and "Error" in html
    assert "No physical USB devices reported." not in html
    assert "No physical USB devices verified." in html


def test_inventory_current_empty_is_the_only_proven_zero():
    """Only a current host with an empty list reads as a proven zero."""
    host = {"agent_id": "ok-1", "name": "OkHost", "offline": False, "remote_usb": {
        "devices": [], "inventory_status": "current", "inventory_checked_at": 1764800000, "inventory_error": None}}
    html = _js_run(_INVENTORY_FNS, f"csRemoteUsbInventory({json.dumps([host])})")
    assert "No physical USB devices reported." in html


def test_inventory_duplicate_source_key_attributes_no_import():
    """Two origin records share one bus key with differing cards: neither gets the VM."""
    exporter = _host("exp-1", "ExportA", [
        _dev("export", "1-1", vidpid="0bda:8153", pci_address="0000:00:14.0"),
        _dev("export", "1-1", vidpid="0bda:8153", pci_address="0000:00:15.0"),
    ])
    importer = _host("imp-1", "ImportOne", [
        _dev("import", "3-1", vidpid="0bda:8153", source_agent_id="exp-1", source_bus_path="1-1",
             vmid=7, vm_name="sim-alpha"),
    ])
    rows = _inventory_rows([exporter, importer])
    assert len(rows) == 3
    origin_rows = [r for r in rows if ">1-1</td>" in r and "Unknown origin" not in r]
    assert len(origin_rows) == 2
    for r in origin_rows:
        assert "Ambiguous source" in r and "sim-alpha" not in r and "VM 7" not in r
    assert "0000:00:14.0" in origin_rows[0] and "0000:00:15.0" in origin_rows[1]
    unknown = [r for r in rows if "Unknown origin" in r]
    assert len(unknown) == 1 and "source ambiguous" in unknown[0] and "ImportOne" in unknown[0]


def test_inventory_missing_vm_fields_on_native_are_not_reported_not_unassigned():
    """A native device without VM fields may back a local VM, so it is not Unassigned."""
    rows = _inventory_rows([_host("nat-1", "NativeHost", [_dev("local", "2-1", vidpid="0bda:8153")])])
    assert len(rows) == 1
    assert "Not reported" in rows[0] and "Unassigned" not in rows[0]


def test_inventory_unassigned_needs_a_known_origin_and_explicit_null():
    """Unassigned only for an explicit vmid:null on a known-origin import."""
    exporter = _host("exp-1", "ExportA", [
        _dev("export", "1-1", vidpid="0bda:8153"),
        _dev("export", "1-2", vidpid="0bda:8153"),
    ])
    known = _host("imp-1", "ImportKnown", [_dev("import", "3-1", vidpid="0bda:8153",
        source_agent_id="exp-1", source_bus_path="1-1", vmid=None)])
    unproven = _host("imp-2", "ImportUnproven", [_dev("import", "3-2", vidpid="0bda:8153",
        source_agent_id="exp-1", source_bus_path="1-2", origin_known=False)])
    rows = _inventory_rows([exporter, known, unproven])
    known_row = [r for r in rows if ">1-1</td>" in r]
    unproven_row = [r for r in rows if "ImportUnproven" in r]
    assert len(known_row) == 1 and "Unassigned" in known_row[0]
    assert len(unproven_row) == 1 and "Unknown origin" in unproven_row[0]
    assert "Unassigned" not in unproven_row[0] and "Not reported" in unproven_row[0]
    export_only = [r for r in rows if ">1-2</td>" in r and "ImportUnproven" not in r]
    assert len(export_only) == 1 and "Not imported" in export_only[0]


_DIAG_FNS = ["_csDongleDiagHost", "csRemoteDiagInfo"]
_DIAG_DUMP_FNS = ["_csDiagDongleText", "csRemoteDiagInfo"]


def _diag_host(diag):
    """Wrap one usb_diagnostics snapshot the way the hub exposes it per host."""
    return {"spoke_name": "pve-1", "proxmox": {"usb_diagnostics": diag}}


def _diag_render(diag):
    """Render one host's dongle diagnostic card with the real view function."""
    return _js_run(_DIAG_FNS, "_csDongleDiagHost(" + json.dumps(_diag_host(diag)) + ")")


def test_diag_physical_counts_use_new_fields_with_old_fallback():
    """Present and Ever seen read the physical fields, falling back to the old ones."""
    new = _diag_render({"generated_at": 1764800000, "physical_present_count": 5, "present_count": 9,
                        "physical_known_count": 12, "known_count": 3, "missing": [],
                        "remote_history_status": "current", "remote_present_count": 1,
                        "remote_missing": []})
    assert "[Present|5|" in new and "[Ever seen|12|" in new
    old = _diag_render({"generated_at": 1764800000, "present_count": 9, "known_count": 3, "missing": []})
    assert "[Present|9|" in old and "[Ever seen|3|" in old


def test_diag_remote_unverified_is_explicit_not_a_healthy_zero():
    """Unverified remote history says so rather than showing zero remote missing."""
    html = _diag_render({"generated_at": 1764800000, "missing": [], "remote_history_status": "unverified"})
    assert "[Imported present|Unverified|" in html and "[Remote missing|Unverified|" in html
    assert "historical remote detail unverified (not a healthy zero)" in html
    assert "[Remote missing|0|" not in html


def test_diag_remote_missing_is_informational_not_a_physical_failure():
    """Remote missing is shown as informational; physical Missing and Lost stay as they were."""
    html = _diag_render({"generated_at": 1764800000, "missing": [], "lost_since_boot": [],
                         "remote_history_status": "current", "remote_present_count": 3,
                         "remote_missing": [{"bus_path": "3-1"}, {"bus_path": "3-2"}]})
    assert "[Imported present|3|" in html
    assert "[Remote missing|2|informational: not a card or hardware failure|null]" in html
    assert "[Missing|0|was seen, now gone|good]" in html
    assert "[Lost since boot|0|present at boot, gone now|good]" in html


def test_diag_dump_states_physical_counts_and_unverified_remote_history():
    """The text dump uses physical counts and says when remote history is unverified."""
    hosts = [
        {"spoke_name": "pve-1", "proxmox": {"usb_diagnostics": {
            "generated_at": 1764800000, "physical_present_count": 5, "present_count": 9,
            "missing": [], "remote_history_status": "unverified"}}},
        {"spoke_name": "pve-2", "proxmox": {"usb_diagnostics": {
            "generated_at": 1764800000, "present_count": 4, "missing": [],
            "remote_history_status": "current", "remote_present_count": 3,
            "remote_missing": [{"bus_path": "3-1"}, {"bus_path": "3-2"}]}}},
    ]
    text = _js_run(_DIAG_DUMP_FNS, "_csDiagDongleText(" + json.dumps(hosts) + ")")
    assert "/ 5 present" in text and "/ 9 present" not in text
    assert ("remote (informational, not physical failures): historical remote detail "
            "unverified (not a healthy zero)") in text
    assert "imported-present=3 remote-missing=2" in text
    assert "/ 4 present" in text
