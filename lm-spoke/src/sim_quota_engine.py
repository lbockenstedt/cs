"""SimQuotaEngine — keeps each declared sim quota filled from the online pool.

The hub merges platform-wide defaults + a tenant's overrides into
``effective_sim_quotas`` (enabled-only) and pushes them to this cs spoke
(``CS_CONFIG_UPDATE`` → ``_apply_hub_config`` → ``local_store.set_effective_sim_quotas``).
This engine reconciles the spoke's client registry against that target list:

  For each quota (sim_id, count, site):
    * keep the ledger's assigned clients that are still online, in-site, and
      still running the sim;
    * drop assigned clients that went offline or lost the override (and pick a
      substitute from the pool so the count stays at N);
    * pick more from the pool when under N; release extras when over N.
  Quotas that left the effective set release all their ledger clients.

The pool = online clients running their bucket default (no manual sim override)
that aren't already ledger-assigned — "free runners". A client a human manually
pinned (a per-client override the engine didn't set) is NOT touched: the ledger
is the provenance, and the engine only ever toggles the specific ``sim_id`` flag
(+ ``wsite``) it owns on a ledger client, never another field.

Self-heal is driven by a periodic reconcile loop (``run``) PLUS an immediate
reconcile on every effective-quota push (``_trigger_sim_quota_reconcile``), so a
runner dying is picked up on the next sweep (default every 60s) — faster WS-
disconnect drop detection is a later chunk.

Re-home (Chunk 3 refines): assigning a client to a site-specific quota sets
``wsite``; releasing it reverts ``wsite`` to the bucket default site. The ledger
records the client's original site so a return-and-revert path can restore it.

multi_capable (Chunk 4): failure sims are exclusive (one failure sim per
client), traffic sims are multi-capable and may PACK onto a client already
running other sims. Pool eligibility is quota-aware: an exclusive quota only
takes a client not already running an exclusive sim; a multi-capable quota may
stack onto an engine-owned client (and onto a client running an exclusive sim).
A human manual pin on a sim flag the engine didn't set is never touched.
"""
# Allow modern type-hint syntax without evaluating annotations at import time.
from __future__ import annotations

# Async loop, JSON persistence, logging, random picks, timing and ids.
import asyncio
import json
import logging
import random
import time
import uuid
# Filesystem paths for the persisted state files.
from pathlib import Path
# Type hints only.
from typing import Any, Dict, List, Optional, Tuple

# Parses a quota's alert source.
from sim_quota import parse_alert_source

# Logger for this module.
logger = logging.getLogger("SimQuotaEngine")

HARVEST_WINDOW_S = 1800.0        # a client seen within the last 30 min is
                                 # harvestable. Real-ish clients flap (connect/
                                 # disconnect constantly), so a tight "online now"
                                 # window would shrink the pool to a handful; 30
                                 # min keeps a flapping client in the pool.
OFFLINE_TTL_S = 3600.0           # keep an offline runner this long before
                                 # treating it as dead (the sim keeps running on
                                 # the VM through a WS blip; release only a
                                 # truly-gone client so it can rejoin the pool).
GATEWAY_EXEMPT_SIMS = frozenset({
    "ssidpw_fail", "auth_fail", "mac_auth_fail", "assoc_fail", "port_flap",
})                                # connectivity-breaking sims — gateway_reachable
                                 # =False is the INTENDED effect while one of
                                 # these runs, not a sign of a broken client.
                                 # Mirrors lm/core/src/simulations/service.py::
                                 # _fleet_health's `exclusive` set and WebUI's
                                 # CS_FLEET_HEALTH_EXCLUSIVE_SIMS — keep all
                                 # three in sync.
RECONCILE_INTERVAL_S = 60.0      # periodic self-heal sweep
# Trailing-edge debounce for event-driven reconciles (trigger()). A burst of sim
# clients connecting/disconnecting used to fire a full O(quotas×clients) reconcile
# PER event — a reconcile storm (many sweeps/second) that pegged the loop and
# spammed assign/release churn. Coalesce a burst into ONE sweep this long after the
# LAST trigger. Env-overridable.
try:
    import os as _os
    RECONCILE_DEBOUNCE_S = max(0.2, float(_os.environ.get("LM_SIM_RECONCILE_DEBOUNCE_S", "1.5")))
except Exception:  # noqa: BLE001
    RECONCILE_DEBOUNCE_S = 1.5

# ── Dongle-quarantine (Chunk 3) ─────────────────────────────────────────────
# A T2 (USB-dongle) client that NEVER connected (no SSID / no IP) within the
# grace window, and isn't running an exclusion sim, is shed: its bus is
# quarantined (strike-aware) and the VM destroyed so the provision loop re-clones
# onto a free eligible non-permanent bus. Storm guard: >20% per host failed
# raises a bulk alarm (infrastructure, not dongles) and suppresses the shed.
QT_GRACE_S_DEFAULT = 3600.0          # 1h after first heartbeat before "never connected"
# The QT exclusion set is DERIVED from the "exclusive" list (SIM_META
# ``multi_capable=False`` — a failure sim that monopolizes its client) rather
# than maintained as a separate hand-curated tuple: an exclusive/failure sim is,
# by design, the reason a client can't connect, so no-IP/no-SSID is expected and
# must NOT trigger a shed. The one nuance is the DNS sims below.
QT_EXCLUDE_NONISOLATING_SIMS = frozenset({
    "dns_fail", "dns_latency", "rogue_dns", "rogue_dns_burst",
})                                   # exclusive/failure sims that STILL associate
                                     # and get an IP (they only break/slow DNS, or
                                     # swap DHCP for a static IP, *after* the
                                     # client is online) — a client
                                     # running one of these that never got an IP
                                     # is a genuine bad-dongle case we DO want to
                                     # shed, so they are NOT no-IP-by-design.
QT_EXCLUDE_SIMS_DEFAULT = ("dhcp_fail", "assoc_fail", "ssidpw_fail",
                           "auth_fail", "mac_auth_fail",
                           "port_flap")  # literal fallback == the derived set
                                         # today (used only if SIM_META can't be
                                         # imported); see _default_qt_exclude_sims
QT_BULK_THRESHOLD = 0.20             # >20% per host failed → bulk alarm, no mass shed
QT_BULK_MIN_HOST = 3                 # a host needs ≥3 T2 clients before the ratio
                                     # is meaningful — a 1-client host at "100%
                                     # failed" is a single bad dongle, not a bulk
                                     # event, and must still be shed.
QT_ONLINE_S = 300.0                  # client seen within 5min counts as online

# JIT 802.1X accounts (hub broker: lm core dot1x_jit.py). A client the engine
# places on a 1X cell whose ``dot1x_account`` names a backend gets an account
# there; the hub delivers the password back as CS_DOT1X_CREDENTIAL.
DOT1X_BACKENDS = ("entra", "ldap", "clearpass")
# SSID matrix cell auth types (the editor's CS_SSID_AUTH_TYPES). Delivered to
# clients as the ssid_auth override; they connect PSK, 802.1X or open by it.
SSID_AUTH_TYPES = ("psk", "mpsk", "1x", "open")
DOT1X_RESEND_S = 300.0     # re-request a provision the hub hasn't answered
DOT1X_SYNC_S = 900.0       # full keep-alive / reconciliation with the hub
DOT1X_STALE_S = 86400.0    # unseen this long = torn down → release the account


def _default_qt_exclude_sims() -> set:
    """The dongle-quarantine exclusion set when no operator override is set.

    Linked to the "exclusive" list rather than hand-maintained: an EXCLUSIVE sim
    (``SIM_META`` ``multi_capable=False`` — a failure sim that monopolizes its
    client) is by design the reason the client can't connect, so its no-IP /
    no-SSID outcome must never trigger a shed. The DNS sims
    (``QT_EXCLUDE_NONISOLATING_SIMS``) are the one exception — they still
    associate + get an IP, so a DNS-sim client that never got an IP is a genuine
    bad dongle we DO want to shed. Falls back to the literal
    ``QT_EXCLUDE_SIMS_DEFAULT`` if ``SIM_META`` can't be imported.
    """
    # Exclusive sims from SIM_META, minus the DNS sims.
    try:
        from sim_quota import SIM_META
        excl = {s for s, m in SIM_META.items()
                if not bool((m or {}).get("multi_capable"))}
        excl -= set(QT_EXCLUDE_NONISOLATING_SIMS)
        if excl:
            return excl
    # Fall back to the literal list.
    except Exception:  # noqa: BLE001
        pass
    return set(QT_EXCLUDE_SIMS_DEFAULT)



def _quota_key(q: Dict[str, Any]) -> str:
    """Return the ledger key for a quota (presence, untethered sim, or alert-driven)."""
    # Mirrors sim_quota.quota_dedup_key: a presence quota (sim_id empty —
    # "Clients Associated", N clients homed to a site, no sim) is keyed by site
    # alone, so it never collides with an alert-driven sim quota's ledger entry.
    if not (q.get("sim_id") or ""):
        return f"presence::{q.get('site', '')}"
    # An untethered sim quota (sim_id set, no alert_id) is keyed by sim+site so
    # two untethered quotas for different sims at a site don't collide.
    if not (q.get("alert_id") or ""):
        return f"sim:{q.get('sim_id', '')}:{q.get('site', '')}"
    return f"{q.get('alert_type', 'alert')}:{q.get('alert_id', '')}:{q.get('site', '')}"


# Tier UPGRADE swaps per quota per sweep. A swap tears down a running sim on the
# outgoing client and starts it on the incoming one, so the churn is paid a client
# at a time rather than re-shuffling a whole quota in one sweep. At the 60s
# reconcile interval a 10-client quota fully upgrades in ~5 min.
TIER_UPGRADE_PER_SWEEP = 2
PLACEMENT_PREFIX = "placement:"   # ledger key prefix for SSID placement quotas
# pxmx_site_map value marking a server whose clients are NOT physically site-bound
# (site-based SSID) — they join this tenant's assignable pool and placement gives
# them a site/SSID. A deployment can MIX: some servers → a real site (RF chamber),
# others → TENANT_POOL. An unmapped server is treated as tenant-pool too. Pools
# are always per-tenant (each tenant has its own spoke/registry) — never shared.
TENANT_POOL = "Tenant-Wide Pool"


class SimQuotaEngine:
    """Owns the engine ledger + reconcile loop for one cs spoke."""

    def __init__(self, spoke) -> None:
        """Set up the ledger, per-sweep caches and persisted state, then load it from disk."""
        # The spoke this engine works for.
        self.spoke = spoke
        # Ledger: quota_key -> { "sim_id", "site", "clients": { hostname: from_site } }
        # from_site is the client's pre-assignment site (for Chunk 3 revert);
        # "" / None means the client was already in the target site.
        self._ledger: Dict[str, Dict[str, Any]] = {}
        self._placement_warnings: List[Dict[str, Any]] = []
        self._user_conf = None
        # Per-sweep sim_config parsers (both halves of load_configs), refreshed at
        # the top of each reconcile so _site_without_override reuses them instead
        # of re-reading config off disk for every client (O(quotas×clients) reads).
        self._sim_conf = None
        self._ledger_path: Optional[Path] = None
        # Drone-preemption bookkeeping: hostname -> set of sims the engine turned
        # OFF to free a drone for a harvested sim (its bucket-default exclusive).
        # Persisted next to the ledger so a restart can still revert them AND tell
        # them from a human "off" — both look identical in the registry
        # (engine_keys + value "off"), so only this record distinguishes them.
        self._displaced: Dict[str, set] = {}
        self._displaced_path: Optional[Path] = None
        # Sim stacking (weighted multi-sim): hostname -> set of stacked sim_ids
        # (shareable sims the ambient pool runs to fill a spare client up to
        # stack_cap). Deliberately OUTSIDE the ledger so a stacked client stays
        # fully harvestable — harvest (the controlled few, tied to alerts) preempts
        # stacked traffic (the ambient many), exactly like a drone bucket default.
        # Persisted so a restart keeps the shuffle stable + can revert cleanly;
        # re-shuffled every stack_rotation_s (rotation clock below).
        self._stacked: Dict[str, set] = {}
        self._stack_rotation_ts: float = 0.0
        self._stacked_path: Optional[Path] = None
        # Harvest cooldown: hostname -> epoch of last HARVEST (alert-sim assign). A
        # client that just finished a harvest rests `harvest_cooldown_s` (default
        # 4h) before it can be re-harvested — keeps Central data realistic (no
        # client flapping in/out of harvest). Persisted; a client CURRENTLY serving
        # is exempt (kept/packed, not a fresh pick).
        self._last_harvest: Dict[str, float] = {}
        self._harvest_path: Optional[Path] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._reconcile_lock = asyncio.Lock()
        # Per-sweep hosting-server index + pxmx_site_map, refreshed at the top
        # of each reconcile so _effective_site can resolve a client's site via
        # its hosting pxmx server without rebuilding the index per client.
        self._name_to_host: Dict[str, str] = {}
        self._pxmx_site_map: Dict[str, str] = {}
        # Dongle-quarantine: per-sweep per-host failed/total + per-bus failure
        # relayed to the hub for the bulk/single-bus alarm engine, and a recent-
        # shed map so a slow-destroy doesn't get re-dispatched each sweep.
        self._qt_telemetry: Dict[str, Any] = {}
        self._qt_shed_recent: Dict[str, Dict[str, float]] = {}
        # Grace anchors beyond first_seen: a client can only connect once it has
        # a target SSID, so the "never connected" clock restarts when its target
        # (wsite, ssid) changes, and on engine start (a restart can deliver a
        # new config fleet-wide). hostname -> ((wsite, ssid), since).
        self._qt_ssid_since: Dict[str, Tuple[Tuple[str, str], float]] = {}
        self._qt_started_at: float = time.time()
        # JIT 802.1X: hostname -> {username, backend, cell, requested_at,
        # delivered, version}. Persisted so a restart doesn't re-provision.
        self._dot1x: Dict[str, Dict[str, Any]] = {}
        self._dot1x_last_sync: float = 0.0
        self._dot1x_path: Optional[Path] = None
        # Work out where each persisted state file lives.
        try:
            data_dir = Path(getattr(spoke, "data_dir", None) or ".")
            data_dir.mkdir(parents=True, exist_ok=True)
            self._ledger_path = data_dir / "sim_quota_ledger.json"
            self._displaced_path = data_dir / "sim_quota_displaced.json"
            self._stacked_path = data_dir / "sim_quota_stacked.json"
            self._harvest_path = data_dir / "sim_quota_harvest.json"
            self._dot1x_path = data_dir / "sim_quota_dot1x.json"
        # No data folder: run without a persisted ledger.
        except Exception:  # noqa: BLE001
            self._ledger_path = None
        # Load the persisted state.
        self._load_ledger()
        self._load_displaced()
        self._load_stacked()
        self._load_harvest()
        self._load_dot1x()

    # ── ledger persistence ───────────────────────────────────────────────────
    def _load_ledger(self) -> None:
        """Load the ledger from disk, starting empty if it is missing or bad."""
        # Nothing to load.
        if not self._ledger_path or not self._ledger_path.exists():
            return
        # Read the file; a bad file means an empty ledger.
        try:
            self._ledger = json.loads(self._ledger_path.read_text(encoding="utf-8")) or {}
            if not isinstance(self._ledger, dict):
                self._ledger = {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: ledger load failed: %s", exc)
            self._ledger = {}

    def _save_ledger(self) -> None:
        """Save the ledger and the other persisted state to disk."""
        # Nothing to save to.
        if not self._ledger_path:
            return
        # Write the ledger; failures are logged.
        try:
            self._ledger_path.write_text(
                json.dumps(self._ledger, indent=2, default=str), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: ledger save failed: %s", exc)
        # Save the other state files too.
        self._save_displaced()
        self._save_stacked()
        self._save_harvest()

    def _load_stacked(self) -> None:
        """Load the stacked-sim state and rotation clock from disk."""
        # Nothing to load.
        if not self._stacked_path or not self._stacked_path.exists():
            return
        # Read the file; a bad file means no stacked sims.
        try:
            raw = json.loads(self._stacked_path.read_text(encoding="utf-8")) or {}
            self._stacked = {str(h): set(v or [])
                             for h, v in (raw.get("stacked") or {}).items() if v}
            self._stack_rotation_ts = float(raw.get("rotation_ts") or 0.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: stacked load failed: %s", exc)
            self._stacked = {}

    def _save_stacked(self) -> None:
        """Save the stacked-sim state and rotation clock to disk."""
        # Nothing to save to.
        if not self._stacked_path:
            return
        # Write the file; failures are logged.
        try:
            self._stacked_path.write_text(json.dumps(
                {"stacked": {h: sorted(v) for h, v in self._stacked.items() if v},
                 "rotation_ts": self._stack_rotation_ts}, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: stacked save failed: %s", exc)

    def _load_harvest(self) -> None:
        """Load the last-harvest times from disk."""
        # Nothing to load.
        if not self._harvest_path or not self._harvest_path.exists():
            return
        # Read the file; a bad file means no cooldowns.
        try:
            raw = json.loads(self._harvest_path.read_text(encoding="utf-8")) or {}
            self._last_harvest = {str(h): float(t) for h, t in raw.items()}
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: harvest-cooldown load failed: %s", exc)
            self._last_harvest = {}

    def _save_harvest(self) -> None:
        """Save the last-harvest times to disk."""
        # Nothing to save to.
        if not self._harvest_path:
            return
        # Write the file; failures are logged.
        try:
            self._harvest_path.write_text(
                json.dumps(self._last_harvest, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: harvest-cooldown save failed: %s", exc)

    def _load_dot1x(self) -> None:
        """Load the 802.1X account state from disk."""
        # Nothing to load.
        if not self._dot1x_path or not self._dot1x_path.exists():
            return
        # Read the file; a bad file means no accounts.
        try:
            raw = json.loads(self._dot1x_path.read_text(encoding="utf-8")) or {}
            self._dot1x = {str(h): dict(v) for h, v in raw.items() if isinstance(v, dict)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: dot1x state load failed: %s", exc)
            self._dot1x = {}

    def _save_dot1x(self) -> None:
        """Save the 802.1X account state to disk."""
        # Nothing to save to.
        if not self._dot1x_path:
            return
        # Write the file; failures are logged.
        try:
            self._dot1x_path.write_text(json.dumps(self._dot1x, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: dot1x state save failed: %s", exc)

    def _load_displaced(self) -> None:
        """Load the displaced (engine-turned-off) sims from disk."""
        # Nothing to load.
        if not self._displaced_path or not self._displaced_path.exists():
            return
        # Read the file; a bad file means nothing displaced.
        try:
            raw = json.loads(self._displaced_path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                self._displaced = {str(h): set(v or []) for h, v in raw.items() if v}
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: displaced load failed: %s", exc)
            self._displaced = {}

    def _save_displaced(self) -> None:
        """Save the displaced sims to disk."""
        # Nothing to save to.
        if not self._displaced_path:
            return
        # Write the file; failures are logged.
        try:
            self._displaced_path.write_text(
                json.dumps({h: sorted(v) for h, v in self._displaced.items() if v}, indent=2),
                encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("SimQuotaEngine: displaced save failed: %s", exc)

    # ── client state helpers ─────────────────────────────────────────────────
    def _registry(self):
        """Return the spoke's client registry, or None."""
        return getattr(self.spoke, "registry", None)

    def _ignored_hostnames(self) -> set:
        """Hostnames the operator flagged to ignore (hub_config.ignored_hostnames)
        — e.g. a client being spun up or decommissioned. Excluded from the pool,
        harvest, counts, and ledger so it's never assigned or shown."""
        # Combine the pushed list and the hub-config copy, lower-cased.
        out: set = set()
        try:
            ls = self.spoke.local_store
            names = list(ls.get_ignored_hostnames() or [])          # pushed via _pool_config
            names += list((ls.get_hub_config() or {}).get("ignored_hostnames") or [])  # hub-SoT copy
            out = {str(h).strip().lower() for h in names if str(h).strip()}
        # Errors mean nothing is ignored.
        except Exception:  # noqa: BLE001
            return set()
        return out

    def _all_clients(self) -> Dict[str, Dict[str, Any]]:
        """Return every registered client except ignored hostnames."""
        # Read all clients.
        reg = self._registry()
        allc = reg.get_all() if reg is not None else {}
        ignored = self._ignored_hostnames()
        # Drop ignored hostnames.
        if not ignored:
            return allc
        return {h: c for h, c in allc.items() if str(h).strip().lower() not in ignored}

    def _is_harvestable(self, c: Dict[str, Any], now: float) -> bool:
        """Eligible for the pool/ledger if seen within HARVEST_WINDOW_S AND not a
        confirmed gateway drop. Clients flap in and out constantly (like real
        ones), so "seen recently" — not "connected right now" — is what keeps
        the pool from collapsing to a handful; the same flicker-tolerance
        applies to gateway_reachable (see client_registry.apply_status's
        gateway_state latch) — only a drop confirmed continuously for a full
        OFFLINE_TTL_S (60 min) marks a client as genuinely not working, and it
        stays excluded until it proves an equally continuous 60 min back up."""
        # Must have been seen recently.
        ls = c.get("last_seen")
        if not (ls and (now - float(ls)) < HARVEST_WINDOW_S):
            return False
        # And not have a confirmed gateway drop.
        return not self._is_gateway_down_confirmed(c)

    def _gateway_exempt(self, c: Dict[str, Any]) -> bool:
        """True while the client runs a connectivity-breaking sim (see
        GATEWAY_EXEMPT_SIMS) — no gateway is that sim's intended effect, so a
        gateway drop while running one is never held against the client."""
        # Get the names of the running sims.
        sims = c.get("active_simulations")
        try:
            keys = set(sims.keys()) if isinstance(sims, dict) else set(sims or [])
        except (TypeError, ValueError):
            return False
        # Exempt if any is connectivity-breaking.
        return bool(keys & GATEWAY_EXEMPT_SIMS)

    def _is_gateway_down_confirmed(self, c: Dict[str, Any]) -> bool:
        """True once gateway_reachable has held False continuously for a full
        OFFLINE_TTL_S (60 min) — a genuine drop (e.g. a detached dongle), not
        the normal on/off flicker every sim-loop iteration can see. Reads the
        latch client_registry.apply_status maintains (gateway_confirmed_down),
        so this needs no ``now`` — the 60-min confirmation already happened
        (or hasn't) by the time it's set. Exempt while running a
        connectivity-breaking sim."""
        # No confirmed drop.
        if not c.get("gateway_confirmed_down"):
            return False
        # Ignore the drop while a connectivity-breaking sim runs.
        return not self._gateway_exempt(c)

    def _refresh_host_index(self) -> None:
        """Snapshot the client→host and host→site indices for this sweep. Both
        are guarded: a spoke with no deploy (tests / pre-agent mode) or no
        pxmx_site_map yields empty maps and _effective_site falls through to the
        bucket-default wsite path."""
        # Client-to-host index from the deploy module.
        deploy = getattr(self.spoke, "deploy", None)
        try:
            self._name_to_host = deploy.name_to_host() if deploy is not None else {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("SimQuotaEngine: name_to_host failed: %s", exc)
            self._name_to_host = {}
        # Server-to-site map.
        try:
            self._pxmx_site_map = self.spoke.local_store.get_pxmx_site_map() or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("SimQuotaEngine: pxmx_site_map load failed: %s", exc)
            self._pxmx_site_map = {}
        # Load user-overrides.conf so the engine can honor a HUMAN per-user sim
        # pin ([username] flag = on/off) — it must never harvest/count against a
        # flag a human explicitly set (serve-time already lets the human win; this
        # keeps the engine's ledger honest so it doesn't over-count a client whose
        # human 'off' will actually keep the sim off).
        self._user_conf = None
        self._sim_conf = None
        try:
            import sim_config
            cd = getattr(self.spoke.settings, "config_dir", None)
            if cd is not None:
                # Keep BOTH halves: user_conf for human-pin checks, sim_conf for
                # the bucket-default wsite fallback in _site_without_override.
                # One disk read per sweep replaces one-per-client-per-quota.
                self._sim_conf, self._user_conf = sim_config.load_configs(cd)
        except Exception as exc:  # noqa: BLE001
            logger.debug("SimQuotaEngine: user_conf load failed: %s", exc)
            self._user_conf = None
            self._sim_conf = None

    # ── dongle-quarantine detection ───────────────────────────────────────────
    def _host_vm_bus_index(self, deploy) -> Dict[str, Dict[str, str]]:
        """``{host: {vmid_str: bus_path}}`` from the deploy's per-host
        ``usb_state`` snapshot. The host key matches ``_name_to_host``'s value
        (= the agent_id for ``send_to_agent``)."""
        # Build the VMID-to-bus map for each host.
        out: Dict[str, Dict[str, str]] = {}
        for host, st in getattr(deploy, "proxmox_states", {}).items():
            m: Dict[str, str] = {}
            for u in (st.get("usb_state") or []):
                v = u.get("vmid")
                if v not in (None, ""):
                    m[str(v)] = u.get("bus_path")
            out[host] = m
        return out

    def _qt_exclude_sims(self) -> set:
        """Return the sims that exempt a dongle from quarantine (operator list or the default)."""
        # Read the operator's list.
        try:
            csc = self.spoke.local_store.get_central_sites_config() or {}
        except Exception:  # noqa: BLE001
            return _default_qt_exclude_sims()
        # Use the default when none is set.
        vals = csc.get("qt_exclude_sims")
        if not vals:
            return _default_qt_exclude_sims()
        return {str(s) for s in vals}

    def _quarantine_sweep(self, now: float) -> None:
        """Detect T2 clients that never connected (no SSID / no IP) past the
        grace window and shed them (QT bus + destroy VM), unless the per-host
        storm guard trips (>20% failed → bulk alarm, no mass shed). Two shed
        triggers: (1) a dongle running any non-exclusion sim (or none) that never
        got an IP; (2) a dongle whose radio sees NO SSIDs at all (agent health
        ``no_scan``/``radio_dead``) — a dead card — even if it's running only
        exclusion sims, since even a failure sim must first see + associate to an
        SSID. A dongle running ONLY exclusion sims that DOES see SSIDs is left
        alone (its no-IP is the point). Synchronous analysis; dispatches are
        fired as background tasks (``_qt_shed``) so a slow agent doesn't stall
        the sweep. Never raises — populates ``self._qt_telemetry`` for the hub
        alarm engine.
        """
        try:
            # Need the deploy module.
            deploy = getattr(self.spoke, "deploy", None)
            if deploy is None:
                self._qt_telemetry = {}
                return
            # Exclusion sims and grace period.
            exclude = self._qt_exclude_sims()
            try:
                grace = float((self.spoke.local_store.get_central_sites_config()
                               or {}).get("qt_grace_s") or QT_GRACE_S_DEFAULT)
            except Exception:  # noqa: BLE001
                grace = QT_GRACE_S_DEFAULT
            # VM indexes.
            _, name_to_vmid = deploy.usb_vmid_index()
            host_vm_bus = self._host_vm_bus_index(deploy)
            # Per-VM in-guest health from the pxmx agent's QGA probe (already
            # streak-debounced agent-side). ``no_scan``/``radio_dead`` mean the
            # netdev is up but the radio sees NO APs at all → a dead card, not a
            # sim's intended no-IP. We fetch it so a no-SSID dongle is shed even
            # when it's running only exclusion sims (see below). Defensive: an
            # older deploy without the index just yields no health signal.
            try:
                _hidx = getattr(deploy, "vm_health_index", None)
                health_by_vmid = _hidx() if callable(_hidx) else {}
            except Exception:  # noqa: BLE001
                health_by_vmid = {}
            # Per-host and per-bus counters, plus the shed candidates.
            per_host_total: Dict[str, int] = {}
            per_host_failed: Dict[str, int] = {}
            per_bus_fail: Dict[str, int] = {}
            candidates: List[Tuple[str, Any, str, Optional[str]]] = []
            seen_t2: set = set()
            # Check each T2 (USB dongle) client.
            for hostname, c in self._all_clients().items():
                if str(c.get("tier") or "").lower() != "t2":
                    continue
                # Restart the grace clock when the client's target SSID changes.
                hkey = str(hostname).strip().lower()
                seen_t2.add(hkey)
                target = self._qt_target(c)
                if target is None:
                    self._qt_ssid_since.pop(hkey, None)
                else:
                    prev = self._qt_ssid_since.get(hkey)
                    if prev is None or prev[0] != target:
                        self._qt_ssid_since[hkey] = (target, now)
                # Count the client against its host.
                host = self._name_to_host.get(hkey)
                if host:
                    per_host_total[host] = per_host_total.get(host, 0) + 1
                # Only a client that NEVER connected is a candidate (a mid-run
                # drop is out of scope): ever_connected latched False, and the
                # latest heartbeat still shows no IP + no SSID.
                if c.get("ever_connected"):
                    continue
                if c.get("ip") or c.get("connected_ssid"):
                    continue
                # Skip clients that are offline.
                ls = c.get("last_seen")
                if not ls or (now - float(ls)) > QT_ONLINE_S:
                    continue  # offline (no heartbeat over the backend net)
                # No target SSID = nothing to connect to (engine hasn't placed it,
                # or the config carries none) — a config gap, never a dongle fault.
                if target is None:
                    continue
                # Grace runs from the latest of first seen, engine start and target change.
                fs = c.get("first_seen") or ls
                anchor = max(float(fs), self._qt_started_at,
                             self._qt_ssid_since[hkey][1])
                if (now - anchor) < grace:
                    continue  # within the grace window — give it time to connect
                # Sims the client is running.
                active = set(c.get("active_simulations") or [])
                # A configured-on exclusion sim explains the no-IP even before
                # (or without) the client echoing it back in active_simulations —
                # that field can be empty on an early beacon or lag a config push,
                # and shedding a dongle whose no-IP is the POINT of a running
                # dhcp_fail/assoc_fail/… is the false positive we're closing.
                # ``config`` (per-sim on/off) is persisted on every heartbeat, so
                # fold its on-flags for exclusion sims into the "intended" set.
                cfg = c.get("config") or {}
                cfg_excl_on = {s for s in exclude
                               if str(cfg.get(s) or "").strip().lower() == "on"}
                intended = active | cfg_excl_on
                # Need the VM id.
                vmid = name_to_vmid.get(hkey)
                if not vmid:
                    continue
                # Dead-radio override: a dongle whose radio sees NO SSIDs at all
                # (agent health ``no_scan``/``radio_dead``) is a hardware fault,
                # not a sim doing its job — even a failure sim needs to SEE and
                # associate to an SSID (assoc/auth/ssidpw sims fail the handshake
                # AFTER the scan; dhcp_fail associates fine). So a no-SSID dongle
                # is shed even when running only exclusion sims.
                radio_dead = str(health_by_vmid.get(str(vmid)) or "").lower() \
                    in ("no_scan", "radio_dead")
                # Otherwise a client whose intended sims are ALL exclusion sims
                # (no-IP is the point) is NOT a candidate; one running any
                # non-exclusion sim (or none, with no no-IP sim configured)
                # should have connected → candidate. This only ever ADDS
                # protection over the old ``active``-only check — it can never
                # newly shed a client.
                if not radio_dead and intended and intended.issubset(exclude):
                    continue
                # Count the failure and add it as a candidate.
                bus = (host_vm_bus.get(host) or {}).get(str(vmid))
                if host:
                    per_host_failed[host] = per_host_failed.get(host, 0) + 1
                if bus:
                    per_bus_fail[bus] = per_bus_fail.get(bus, 0) + 1
                candidates.append((hostname, vmid, host, bus))
            # Forget SSID clocks for clients that are gone.
            for k in [k for k in self._qt_ssid_since if k not in seen_t2]:
                del self._qt_ssid_since[k]
            # Storm guard: >20% per host failed → bulk alarm; suppress shed there.
            bulk_hosts: List[str] = []
            for host, failed in per_host_failed.items():
                total = per_host_total.get(host, 0)
                if total >= QT_BULK_MIN_HOST and (failed / total) > QT_BULK_THRESHOLD:
                    bulk_hosts.append(host)
            bulk_set = set(bulk_hosts)
            # Telemetry for the hub's alarm engine.
            self._qt_telemetry = {
                "ts": now,
                "per_host": {h: {"failed": per_host_failed.get(h, 0),
                                 "total": per_host_total.get(h, 0)}
                             for h in per_host_total},
                "per_bus_fails": dict(per_bus_fail),
                "bulk_hosts": bulk_hosts,
            }
            # Shed each candidate unless its host has a bulk failure.
            for hostname, vmid, host, bus in candidates:
                if host in bulk_set:
                    logger.warning("dongle-quarantine: bulk failure on host %s "
                                    "(>20%% failed) — NOT shedding %s (infra, not "
                                    "dongles)", host, hostname)
                    continue
                if host and (now - self._qt_shed_recent.get(host, {})
                             .get(hostname, 0)) < grace:
                    continue  # already shed this client recently; don't re-dispatch
                # Mark BEFORE dispatching: the send awaits an agent ack, and
                # sweeps run every few seconds, so marking only after the ack
                # re-dispatched the same shed many times over.
                if host:
                    self._qt_shed_recent.setdefault(host, {})[hostname] = now
                asyncio.create_task(self._qt_shed(hostname, vmid, host, bus, now))
        # Log sweep errors without stopping the loop.
        except Exception as exc:  # noqa: BLE001 — a sweep must not kill the loop
            logger.warning("dongle-quarantine sweep failed: %s", exc)

    async def _qt_shed(self, hostname: str, vmid: Any, host: Optional[str],
                       bus: Optional[str], now: float) -> None:
        """Dispatch quarantine_dongle_and_destroy to the client's pxmx agent."""
        # Need a control plane and host.
        cp = getattr(self.spoke, "control_plane", None)
        if cp is None or not host:
            return
        # Ask the agent to quarantine the bus and destroy the VM.
        try:
            vid = int(vmid) if str(vmid).isdigit() else vmid
            await cp.send_to_agent(
                "CS_COMMAND",
                {"action": "quarantine_dongle_and_destroy",
                 "vmid": vid, "bus_path": bus,
                 "reason": "never connected (no IP / no SSID)",
                 "cs_cmd_id": uuid.uuid4().hex},
                agent_id=host,
                timeout=getattr(self.spoke, "_relay_timeout_long", 60.0))
            # Record the shed and log it.
            self._qt_shed_recent.setdefault(host, {})[hostname] = now
            logger.warning("dongle-quarantine: shed %s (vmid %s, bus %s, host %s)",
                           hostname, vmid, bus, host)
        except Exception as exc:  # noqa: BLE001
            # Un-mark so a later sweep can retry the failed dispatch.
            (self._qt_shed_recent.get(host) or {}).pop(hostname, None)
            logger.warning("dongle-quarantine: shed dispatch failed for %s: %s",
                           hostname, exc)

    @staticmethod
    def _qt_target(c: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """The (wsite, ssid) this client is supposed to join — override first,
        then its reported config — or None when it has no usable SSID (blank or
        the "-" a blank site+ssid renders to under site_based_ssid)."""
        # Override first, then reported config.
        ov = c.get("overrides") or {}
        cfg = c.get("config") or {}
        ssid = str(ov.get("ssid") or cfg.get("ssid") or "").strip()
        # No usable SSID.
        if not ssid or ssid == "-":
            return None
        wsite = str(ov.get("wsite") or cfg.get("wsite") or "").strip()
        return (wsite, ssid)

    def _human_pinned_sim(self, hostname: str, sim_id: str) -> bool:
        """True when a human explicitly set this sim flag in the client's
        user-overrides.conf ``[username]`` section (on OR off). The engine leaves
        those clients alone for that sim."""
        # Need user overrides and a sim id.
        uc = getattr(self, "_user_conf", None)
        if uc is None or not sim_id:
            return False
        # Look up the client's user section for this sim flag.
        try:
            from sim_config import username_for
            un = username_for(hostname)
            if uc.has_section(un):
                v = str(uc.get(un, sim_id, fallback="")).strip().lower()
                return v in ("on", "off")
        # Errors mean not pinned.
        except Exception:  # noqa: BLE001
            return False
        return False

    def _effective_site(self, hostname: str, c: Dict[str, Any]) -> str:
        """The client's effective site =
        override wsite → hosting pxmx server's assigned site (pxmx_site_map) →
        bucket-default wsite → sim_config fallback. An operator-assigned server
        site wins over the bucket default so a site-specific quota ("10 DNS-fail
        in MIA") is filled from clients whose hosting server is in MIA; an
        engine re-home override (wsite) still wins over both.

        WHY this is PXMX-server-based (not bucket-based): the sim systems live
        in RF chambers with dedicated Proxmox nodes per site — a "site" is a
        physical chamber and the pxmx server is its boundary. With site-based
        SSID enabled the SSID appends the site (MIA + PSK → ``MIA-PSK``); with
        it disabled every site uses the same SSID. Linking pxmx servers to a
        site (pxmx_site_map) makes each site its OWN runner pool (per-site
        scale + RF isolation); without it, clients fall back to bucket wsite
        and you get one entire-tenant pool. The pxmx-server step is what lets a
        quota's pool match the chamber boundary instead of the bucket hash."""
        # An override wsite wins.
        ov = c.get("overrides") or {}
        w = ov.get("wsite")
        if w:
            return str(w)
        return self._site_without_override(hostname, c)

    def _site_without_override(self, hostname: str, c: Dict[str, Any]) -> str:
        """Effective site ignoring any ``wsite`` override (engine OR manual):
        hosting pxmx server's assigned site → bucket-default wsite →
        sim_config fallback. Shared by ``_effective_site`` (after the override
        check) and ``_natural_site`` (always)."""
        # Hosting pxmx server's assigned site (operator-set pxmx_site_map). The
        # host index is refreshed once per reconcile sweep. A TENANT_POOL server
        # is NOT a physical site — its clients fall through to the wsite that
        # placement assigns (or the bucket default) so they can be placed anywhere.
        # The hosting server's real site, if mapped.
        host = self._name_to_host.get(str(hostname).strip().lower())
        if host:
            s = self._pxmx_site_map.get(host)
            if s and s != TENANT_POOL:
                return str(s)
        # Else the client's bucket wsite.
        cfg = c.get("config") or {}
        w = cfg.get("wsite")
        if w:
            return str(w)
        # Fall back to the bucket-resolved site via sim_config, reusing the
        # per-sweep parsers cached by _refresh_host_index (refreshed once per
        # reconcile, so a config change is still picked up within one sweep).
        sc = getattr(self, "_sim_conf", None)
        if sc is not None:
            try:
                import sim_config
                _, eff_cfg = sim_config.effective_client_fields(
                    hostname, sc, getattr(self, "_user_conf", None),
                    c.get("simulation_id") or "", c.get("config"))
                return str(eff_cfg.get("wsite") or "")
            except Exception:  # noqa: BLE001
                pass
        return ""

    def _physical_site_of(self, hostname: str) -> str:
        """The hosting pxmx server's REAL assigned site (RF chamber), or "" when
        the server is in the tenant pool or unmapped. Uses the per-sweep index."""
        # The hosting server's mapped site, unless it is the tenant pool.
        host = self._name_to_host.get(str(hostname).strip().lower())
        if host:
            s = self._pxmx_site_map.get(host)
            if s and s != TENANT_POOL:
                return str(s)
        return ""

    def _is_tenant_pool_client(self, hostname: str) -> bool:
        """True when the client's hosting server is in the tenant-wide pool (or
        unmapped) — i.e. it is assignable to any site/SSID by placement rather
        than physically pinned to one chamber."""
        # Unmapped or tenant-pool servers are assignable.
        host = self._name_to_host.get(str(hostname).strip().lower())
        if not host:
            return True  # unmapped server → assignable (tenant pool)
        s = self._pxmx_site_map.get(host)
        return (not s) or s == TENANT_POOL

    def _site_ok_for(self, hostname: str, site: str) -> bool:
        """A tenant-pool (assignable) client may go to ``site`` only if it hasn't
        already been claimed for a DIFFERENT site this sweep — so it can't end up
        in two sites at once."""
        return getattr(self, "_claimed_site", {}).get(hostname, site) == site

    def _cell_ok_for(self, hostname: str, claim: str) -> bool:
        """A client may be used by a quota keyed on ``claim`` (an SSID cell like
        "MIA-PSK", or a bare site for non-cell quotas) only if it isn't already
        claimed for a DIFFERENT cell this sweep — a client has ONE SSID, so
        MIA-PSK and MIA-ACD can't both hold it. Quotas on the SAME cell share
        (same claim → eligible), which is what lets dns_fail stack onto the cell's
        "Clients Associated" clients."""
        return getattr(self, "_claimed_cell", {}).get(hostname, claim) == claim

    def _natural_site(self, hostname: str, c: Dict[str, Any]) -> str:
        """The client's site with engine re-homes reverted — a MANUAL ``wsite``
        override is honored, but an ENGINE-set ``wsite`` (one that matches the
        site of a ledger entry owning this client) is skipped → pxmx_site_map →
        bucket wsite → sim_config.

        This is the site a release reverts ``wsite`` to, and the ``from_site``
        captured at assign. Recording the NATURAL site (not the already-re-homed
        effective site) is what makes the multi_capable packing × re-home
        reference count work: a second quota that PACKS onto an already-re-homed
        client records the client's natural site, so it's recognized as a fellow
        re-homer and releasing one quota won't revert ``wsite`` out from under
        the other. A manual operator ``wsite`` override is preserved on revert."""
        # Check any wsite override.
        ov = c.get("overrides") or {}
        ov_wsite = str(ov.get("wsite") or "")
        if ov_wsite:
            # Sites of ledger entries that own this client.
            owning_sites = {str(e.get("site") or "")
                            for e in self._ledger.values()
                            if hostname in (e.get("clients") or {})}
            if ov_wsite not in owning_sites:
                return ov_wsite  # manual wsite override — honor it
            # engine-set wsite → skip, fall through to pxmx/bucket
        return self._site_without_override(hostname, c)

    def _has_sim_on(self, c: Dict[str, Any], sim_id: str) -> bool:
        """True when ``sim_id`` is on for the client, by override or bucket default."""
        # An explicit override decides.
        ov = c.get("overrides") or {}
        v = str(ov.get(sim_id, "")).strip().lower()
        if v == "on":
            return True
        if v == "off":
            return False
        # No override → bucket default decides.
        prof = c.get("config") or {}
        return str(prof.get(sim_id, "")).strip().lower() == "on"

    def _engine_owned_clients(self) -> set:
        """Return every hostname held by any ledger entry."""
        # Collect clients from every ledger entry.
        out = set()
        for entry in self._ledger.values():
            for h in (entry.get("clients") or {}).keys():
                out.add(h)
        return out

    def _engine_sims_for(self, hostname: str) -> set:
        """The sim_ids the engine has set ON on this client (across every ledger
        entry it appears in — a multi-capable client can be packed under several
        quotas). Used to tell engine-set overrides from human manual pins."""
        # Collect the sim id of each ledger entry holding this client.
        out = set()
        for entry in self._ledger.values():
            if hostname in (entry.get("clients") or {}):
                s = entry.get("sim_id")
                if s:
                    out.add(s)
        return out

    def _sim_multi(self, sim_id: str) -> bool:
        """True when ``sim_id`` may share a client with other sims (stackable)."""
        # Authoritative per-sim shareable override (hub-pushed via sim_shareable)
        # WINS over the hardcoded SIM_META default — a sim set non-shareable can
        # never be stacked (Config → Sim Quotas → Simulation Sharing tile).
        # Uses the per-sweep caches set in reconcile; falls back to a live read
        # when called outside a sweep (behavior identical to the original).
        # Use the hub's shareable setting if there is one.
        sh = getattr(self, "_sim_shareable", None)
        if sh is None:
            try:
                sh = self.spoke.local_store.get_sim_shareable() or {}
            except Exception:  # noqa: BLE001
                sh = {}
        if sim_id in sh:
            return bool(sh[sim_id])
        # Else the SIM_META default.
        meta = getattr(self, "_sim_meta", "unset")
        if meta == "unset":
            try:
                from sim_quota import SIM_META
                meta = SIM_META
            except Exception:  # noqa: BLE001
                meta = None
        if meta is None:
            return False
        return bool(meta.get(sim_id, {}).get("multi_capable", False))

    def _client_active_sims(self, c: Dict[str, Any]) -> set:
        """Sims currently ON for this client — override wins, else bucket default.
        ``off`` overrides suppress a bucket-default-on sim."""
        # Known sim flags.
        flags = getattr(self, "_sim_meta_keys", None)
        if flags is None:
            try:
                from sim_quota import SIM_META
                flags = list(SIM_META.keys())
            except Exception:  # noqa: BLE001
                flags = []
        # A sim is on when its override, or else its bucket default, is "on".
        ov = c.get("overrides") or {}
        cfg = c.get("config") or {}
        active = set()
        for sim in flags:
            v = str(ov.get(sim, cfg.get(sim, ""))).strip().lower()
            if v == "on":
                active.add(sim)
        return active

    def _exclusive_running(self, hostname: str, c: Dict[str, Any]) -> set:
        """The exclusive (multi_capable=False) sims currently ON on this client.

        Combines the per-sweep snapshot (bucket defaults + manual pins + engine
        sims from PRIOR sweeps) with the in-memory ledger (engine sims assigned
        EARLIER in THIS sweep — the snapshot was taken before those overrides
        landed, so without the ledger union a second exclusive quota would
        re-pick a client the engine just assigned to the first one)."""
        active = self._client_active_sims(c) | self._engine_sims_for(hostname)
        return {s for s in active if not self._sim_multi(s)}

    def _engine_exclusive_running(self, hostname: str) -> set:
        """Exclusive (non-shareable) sims ANOTHER quota assigned to this client —
        the only exclusivity a harvest may NOT preempt. Unlike ``_exclusive_running``
        it ignores a drone's BUCKET-DEFAULT exclusive sim, which harvest IS allowed
        to displace (``_assign`` turns it off): harvest (the controlled few) wins
        over drones (the randomized many)."""
        return {s for s in self._engine_sims_for(hostname) if not self._sim_multi(s)}

    def _has_manual_sim_pin(self, hostname: str, c: Dict[str, Any]) -> bool:
        """A human pinned a sim flag the engine didn't set on this client. The
        engine owns the keys it wrote — tracked in the registry's ``engine_keys``
        PROVENANCE — and it only ever sets a sim flag ON. So a sim-flag override
        is a HUMAN pin only when the engine didn't set it: the key isn't
        engine-owned, OR it is but a human flipped it OFF (a value the engine
        never writes).

        Uses the provenance, NOT just the live ledger (``_engine_sims_for``): an
        engine ``on`` set last sweep whose ledger entry has since dropped is a
        transient orphan (the tail's ``_reconcile_engine_keys`` reverts it) — it
        must NOT be misread as a human pin, or the diagnostic reports phantom
        "human-pinned" clients and the engine needlessly skips harvesting them.

        An engine ``off`` recorded in ``_displaced`` is a drone default the engine
        turned off to preempt the client (harvest wins over drones) — also the
        engine's, NOT a human pin. Only an ``off`` that is engine-owned yet NOT in
        ``_displaced`` is a human who flipped an engine key off."""
        # Engine-set sims, engine-owned keys and displaced sims.
        eng = self._engine_sims_for(hostname)
        engine_keys = set(c.get("engine_keys") or ())
        displaced = self._displaced.get(hostname) or set()
        ov = c.get("overrides") or {}
        # Look for an on/off sim override the engine did not set.
        for k, v in ov.items():
            if k == "wsite" or k in eng:
                continue
            vl = str(v).strip().lower()
            if vl not in ("on", "off"):
                continue
            if k in engine_keys and (vl == "on" or k in displaced):
                continue        # engine-set on, OR an engine-displaced off — not a human pin
            return True          # human set it, or flipped a non-displaced engine key OFF
        return False

    # ── per-quota client-tier policy (t1 = dedicated PCI, t2 = USB dongle) ────
    @staticmethod
    def _tier_of(c: Dict[str, Any]) -> str:
        """Return the client's tier (t1, t2, t3 or empty)."""
        # Authoritative tier from the agent's passthrough classification, persisted
        # onto the registry client (record_tiers_batch) — t1/t2/t3 or "".
        return str((c or {}).get("tier") or "").lower()

    # Tenant-wide default applied when a quota does not pin its own tier
    # ("best"). The intended model is T1 = dedicated PCI radios reserved for
    # SPECIFIC simulations, T2 = USB dongles carrying background noise — but that
    # is a policy choice, so it is configurable rather than baked in.
    _TIER_PRIORITY_VALUES = ("t1_first", "t2_first", "t1_only", "t2_only")

    def _tier_priority(self) -> str:
        """Tenant tier priority for quotas that did not pin a tier. Default
        't1_first' — use every available T1, fall back to T2 — which is the
        historical 'best' behaviour, so an unconfigured tenant is unchanged."""
        # Read the tenant setting.
        try:
            csc = self.spoke.local_store.get_central_sites_config() or {}
        except Exception:  # noqa: BLE001
            return "t1_first"
        # Unknown values fall back to t1_first.
        v = str(csc.get("tier_priority") or "").strip().lower()
        return v if v in self._TIER_PRIORITY_VALUES else "t1_first"

    def _effective_tier(self, req_tier: str) -> str:
        """Resolve a quota's own tier against the tenant default.

        A quota that PINS t1/t2 always wins — the per-quota setting is an
        explicit operator decision and the tenant default must not override it.
        Only 'best' (unset) consults the default."""
        # A pinned quota tier wins.
        rt = (req_tier or "best").strip().lower()
        if rt in ("t1", "t2"):
            return rt
        # Otherwise apply the tenant default.
        pri = self._tier_priority()
        if pri == "t1_only":
            return "t1"
        if pri == "t2_only":
            return "t2"
        return "best_t2" if pri == "t2_first" else "best"

    def _tier_ok(self, c: Dict[str, Any], req_tier: str) -> bool:
        """Hard tier gate: a 't1'/'t2' quota admits ONLY that tier (underfill
        rather than degrade); 'best' admits all — ordering decides preference.
        t1_only/t2_only from the tenant default gate the same way."""
        # Pinned tiers admit only that tier.
        eff = self._effective_tier(req_tier)
        if eff in ("t1", "t2"):
            return self._tier_of(c) == eff
        return True

    def _tier_rank(self, c: Dict[str, Any], req_tier: str) -> int:
        """Ordering rank. 'best' → T1 first then T2; 'best_t2' (tenant
        t2_first) → T2 first then T1 — for a fleet that wants its T1 radios kept
        free for pinned quotas. Hard t1/t2 already filtered → uniform rank."""
        # Only the "best" modes rank tiers.
        eff = self._effective_tier(req_tier)
        if eff not in ("best", "best_t2"):
            return 0
        t = self._tier_of(c)
        if eff == "best_t2":
            return {"t2": 0, "t1": 1}.get(t, 2)
        return {"t1": 0, "t2": 1}.get(t, 2)

    def _client_media(self, c: Dict[str, Any]) -> set:
        """Media types ("wired"/"wireless") present in this client's self-
        reported adapter inventory (``c["adapters"]``, from the heartbeat —
        see client_registry.apply_status). Empty set = no inventory reported
        yet (fresh client, or a client-sim build that predates this field).

        A certified USB media hint in the client's reported config narrows the
        inventory: ``ethernet`` keeps only "wired", ``wireless`` only
        "wireless", and ``unknown`` or a malformed hint keeps nothing. The
        result is always a subset of the adapters actually reported, so a hint
        can never create media the client does not have. No hint keeps the full
        inventory, as before. A management NIC (is_management true: a wired
        169.253/169.254 address) is never counted as sim media."""
        # Collect wired/wireless from each adapter. A management NIC (wired
        # 169.253/169.254, reported as is_management) is never sim media, so a
        # management-only client has no media. Only an explicit False (or an
        # absent flag) counts as non-management; any other value fails closed.
        media = set()
        for a in (c.get("adapters") or []):
            a = a or {}
            m = a.get("media_type")
            if a.get("is_management") not in (None, False):
                continue
            if m in ("wired", "wireless"):
                media.add(m)
        import sim_config  # local import: sim_config imports sim_quota, not this module
        hint = sim_config.usb_phy_from_config(c.get("config"))
        if hint is None:
            return media
        if hint == "unknown":
            return set()
        return media & {"wired" if hint == "ethernet" else "wireless"}

    def _media_ok(self, c: Dict[str, Any], sim_id: str) -> bool:
        """Media gate: SIM_META tags assoc_fail/ssidpw_fail "wireless" (no
        wired equivalent — SSID association / a WPA passphrase are wireless-
        only concepts) and port_flap "wired" (needs a wired NIC to flap).
        auth_fail/mac_auth_fail are "any": both have a real wired path (wired
        802.1X bad-credential reject / wired MAC-Auth-Bypass deny — see
        clients/linux/connect_wired_1x.sh) as well as the wireless one, so
        either media qualifies. Everything else is "any" too, the default
        when unset. A client only qualifies for a media-tagged sim if its
        reported adapter inventory includes that media. FAIL-CLOSED on
        missing/empty adapter data — a client that hasn't reported yet is
        ineligible for wired/wireless sims (not "any" ones) until it does, so
        the reporting gap can't reproduce a wireless-only sim landing on a
        wired-only client.

        An UNKNOWN transport blocks every quota type, including "any" and
        presence quotas (empty sim_id). The client runs no simulation with an
        unknown phy, so it must not hold a quota. It is unknown when its
        certified USB hint is "unknown" or malformed, or when it reports no
        valid hint and its config sim_phy is "unknown". A valid certified hint
        wins over a stale config sim_phy. With no hint at all, the legacy
        behaviour below is kept.

        A client that reports sim_transport_ready must report a strict JSON true
        for any standard sim; false, null or any other value fails closed. A
        valid hint also needs matching non-management media, even for "any" and
        presence sims. Readiness never overrides a missing, mismatched or
        management-only inventory, and a true readiness never overrides an
        unknown hint."""
        # Unknown transport blocks all quota types, checked before the
        # presence shortcut below. The import is local: sim_config imports
        # sim_quota, not this module.
        import sim_config
        cfg = c.get("config")
        hint = sim_config.usb_phy_from_config(cfg)
        if hint == "unknown" or (hint is None and isinstance(cfg, dict)
                                 and cfg.get("sim_phy") == "unknown"):
            return False
        # Readiness: a client that reports sim_transport_ready must send a strict
        # JSON true to run any standard sim. Anything else (false, null, a string
        # or any other truthy value) fails closed, before the presence/any
        # shortcuts. A missing field is an old client and keeps the legacy path.
        if isinstance(cfg, dict) and "sim_transport_ready" in cfg \
                and cfg["sim_transport_ready"] is not True:
            return False
        # A valid certified hint must still have matching non-management media,
        # even for presence and "any" sims. A readiness true cannot override a
        # missing, mismatched or management-only inventory.
        if hint in ("ethernet", "wireless") and not self._client_media(c):
            return False
        # No sim means no media requirement.
        if not sim_id:
            return True
        # Look up the sim's required media.
        meta = getattr(self, "_sim_meta", None)
        if meta is None:
            try:
                from sim_quota import SIM_META as meta
            except Exception:  # noqa: BLE001
                return True
        # "any" always qualifies.
        required = (meta.get(sim_id) or {}).get("media", "any")
        if required not in ("wired", "wireless"):
            return True
        return required in self._client_media(c)

    def _client_supports_sim(self, c: Dict[str, Any], sim_id: str) -> bool:
        """Fail closed for platform/sim combinations clients explicitly report
        as unsupported."""
        # Only auth_fail has platform limits.
        if (sim_id or "") != "auth_fail":
            return True
        # Windows with EAP-TLS cannot run it.
        platform = str(c.get("platform") or "").lower()
        cfg = c.get("config") or {}
        dot1x_eap = str((cfg or {}).get("dot1x_eap") or "").lower()
        if platform == "windows" and dot1x_eap == "tls":
            return False
        return str(c.get("status") or "").lower() != "unsupported"

    def _in_harvest_cooldown(self, hostname: str, now: float,
                             c: Optional[Dict[str, Any]] = None) -> bool:
        """True while ``hostname`` is inside its post-harvest cooldown window
        (``harvest_cooldown_s``, default 4h; 0 disables). Caller must exempt a
        client currently serving a quota.

        T1 clients are EXEMPT. The cooldown is an anti-flap rule for the drone
        pool — rest a released client so Central data stays realistic — but T1s
        are the dedicated PCI radios the quota sims are supposed to run on. A T1
        released by a shrinking quota and needed again minutes later would
        otherwise rest for hours while a less-reliable T2 took the slot, which
        inverts the whole tier model. The stamp is still RECORDED for T1s (see
        _assign) so flipping this policy back needs no state migration.

        ``c`` is the client entry; omitted → no exemption (fail closed to the
        historical behaviour rather than silently exempting an unknown tier)."""
        # Zero disables the cooldown.
        cd = float(getattr(self, "_harvest_cooldown_s", 0) or 0)
        if cd <= 0:
            return False
        # T1 clients are exempt.
        if c is not None and self._tier_of(c) == "t1":
            return False
        return (now - float(self._last_harvest.get(hostname, 0.0))) < cd

    def _pool_eligible(self, hostname: str, c: Dict[str, Any], sim_id: str,
                       multi: bool, now: float, assigned: Dict[str, str]) -> bool:
        """Quota-aware pool eligibility for a top-up pick:

        * online, and not already assigned to THIS quota;
        * no human manual pin on a sim flag the engine didn't set (respect
          provenance — never fight a human);
        * a SHAREABLE quota (``multi`` True) may stack onto presence / traffic /
          other shareable sims, and may PREEMPT a drone whose only exclusivity is
          a bucket-default exclusive sim (``_assign`` turns that default off), but
          NEVER a client an EXCLUSIVE sim from ANOTHER quota monopolizes;
        * an EXCLUSIVE quota (``multi`` False) monopolizes its client. It may
          DISPLACE any bucket-default sim — ambient/multi traffic AND a drone's
          bucket-default exclusive sim (harvest, the controlled few, wins over
          drones, the randomized many) — but never steals a client the ENGINE
          already packed under another quota. A presence-homed client qualifies
          (presence runs no sim). Blocking on drone bucket defaults used to starve
          quotas in HUB mode — the whole pool looked "busy" and WPA/Max-Assoc/DNS
          quotas sat underfilled with no eligible client.
        """
        # Basic checks: not already assigned, harvestable and not human-pinned.
        if hostname in assigned:
            return False
        if not self._is_harvestable(c, now):
            return False
        if self._has_manual_sim_pin(hostname, c):
            return False
        # Never harvest a client whose HUMAN user-override pins THIS sim — the
        # served config would honor the human, so counting it here would lie.
        if self._human_pinned_sim(hostname, sim_id):
            return False
        # Media gate: a wireless-only sim (assoc_fail etc.) or wired-only sim
        # (port_flap) only admits a client whose reported adapter inventory
        # matches — see _media_ok.
        if not self._media_ok(c, sim_id):
            return False
        # Platform support.
        if not self._client_supports_sim(c, sim_id):
            return False
        # Harvest cooldown: a client that recently finished a harvest rests before
        # it can be re-harvested (anti-flap → realistic Central data). A client
        # CURRENTLY serving a quota is EXEMPT — it's being kept/packed, not freshly
        # picked — so only a released-and-resting free client is blocked.
        if (not self._engine_sims_for(hostname)
                and self._in_harvest_cooldown(hostname, now, c)):
            return False
        if multi:
            # Preempt a drone's bucket-default exclusive; only ANOTHER quota's
            # exclusive assignment blocks a shareable stack.
            return not self._engine_exclusive_running(hostname)
        # EXCLUSIVE: never steal a client the engine already packed under ANOTHER
        # quota (multi or exclusive) — that would break its contribution there.
        if self._engine_sims_for(hostname):
            return False
        # Otherwise it's a drone (bucket-default only) → preemptible. A conflicting
        # bucket-default EXCLUSIVE sim is turned off by _assign so this quota's sim
        # runs cleanly.
        return True

    def _diag_reason(self, hostname: str, c: Dict[str, Any], sim_id: str,
                     multi: bool, scope_site: str, claim_key: str,
                     assigned: Dict[str, str], req_tier: str = "best") -> Optional[str]:
        """WHY ``hostname`` is not a usable top-up candidate for this quota, or
        None if it IS usable (in-site or re-homable). Read-only mirror of
        _pool_eligible + the tier/in_site/cross tests, for the Engine State
        diagnostic. Caller pre-filters to harvestable + not already assigned."""
        # Human pins.
        if self._has_manual_sim_pin(hostname, c):
            return "human_pin"
        if sim_id and self._human_pinned_sim(hostname, sim_id):
            return "human_pin"
        # Media, platform, cooldown and tier checks.
        if not self._media_ok(c, sim_id):
            return "media_mismatch"           # sim needs wired/wireless this client lacks
        if not self._client_supports_sim(c, sim_id):
            return "unsupported_platform"
        if (not self._engine_sims_for(hostname)
                and self._in_harvest_cooldown(hostname, getattr(self, "_sweep_now", 0.0), c)):
            return "harvest_cooldown"
        if not self._tier_ok(c, req_tier):
            return "tier_mismatch"                # quota wants a tier this client isn't
        # Exclusivity rules.
        if multi:
            if self._engine_exclusive_running(hostname):
                return "exclusive_monopolized"   # ANOTHER quota's exclusive sim owns it
        else:
            if self._engine_sims_for(hostname):
                return "packed_other_quota"       # already serving another quota
            # a drone's bucket-default exclusive sim is now preemptible (harvest
            # wins over drones) → no longer a block here
        # eligible on the sim rules — now check site/SSID reachability.
        if not self._cell_ok_for(hostname, claim_key):
            return "ssid_claimed_other_cell"
        if (not scope_site or self._effective_site(hostname, c) == scope_site
                or (self._is_tenant_pool_client(hostname)
                    and self._site_ok_for(hostname, scope_site))):
            return None                            # usable in-site
        if not self._is_tenant_pool_client(hostname):
            return "off_site_pinned"               # wrong site, can't re-home
        if not self._site_ok_for(hostname, scope_site):
            return "site_claimed_this_sweep"
        return None                                # usable via re-home

    # ── assign / release ─────────────────────────────────────────────────────
    async def _assign(self, hostname: str, sim_id: str, site: str,
                      cell: Optional[Dict[str, Any]] = None) -> None:
        """Assign ``hostname`` to a quota by turning its sim on and re-homing it if needed.
        Also turns off conflicting bucket-default exclusive sims and stacked sims,
        and pins the cell's SSID when the quota targets a cell.
        """
        # Need a registry.
        reg = self._registry()
        if reg is None:
            return
        c = reg.get(hostname) or {}
        # Record the NATURAL site (engine re-homes reverted, manual wsite kept)
        # so a packed second quota is recognized as a fellow re-homer — see
        # _natural_site. The engine re-homes when the quota site differs from it.
        from_site = self._natural_site(hostname, c)
        overrides: Dict[str, Any] = {}
        # A sim quota turns its sim flag ON; a PRESENCE quota (sim_id empty —
        # "Clients Associated") sets NO sim flag — it only homes the client
        # (wsite) so other stackable sims may still pack onto it.
        if sim_id:
            overrides[sim_id] = "on"
            # Stamp the harvest time → this client now rests `harvest_cooldown_s`
            # before it can be re-harvested (see _in_harvest_cooldown). Only a real
            # SIM harvest counts; a PRESENCE quota (sim_id empty) homes but doesn't
            # harvest, so it doesn't consume the cooldown. T1s are stamped too even
            # though _in_harvest_cooldown exempts them — the stamp is the record,
            # the exemption is the policy, so the policy can flip without a
            # state migration.
            self._last_harvest[hostname] = float(getattr(self, "_sweep_now", 0.0)) or time.time()
            # Preempt a drone: turn OFF any EXCLUSIVE sim the client runs as a
            # BUCKET DEFAULT (not sim_id, not owned by another quota). Two
            # exclusive sims conflict, and an exclusive default (e.g. can't-
            # associate) would also block a shareable sim we're assigning. Record
            # each in _displaced so the tail can revert it to the bucket default
            # once the client is no longer harvested, and so _has_manual_sim_pin
            # tells it from a human "off". Human pins are excluded upstream
            # (_pool_eligible); engine-owned sims belong to other quotas (also
            # excluded), so this only suppresses a true bucket-default drone sim.
            # Bucket-default exclusive sims to turn off.
            engine_owned = self._engine_sims_for(hostname)
            disp = [s for s in self._client_active_sims(c)
                    if s != sim_id and s not in engine_owned and not self._sim_multi(s)]
            for s in disp:
                overrides[s] = "off"
            if disp:
                self._displaced.setdefault(hostname, set()).update(disp)
            # A client a quota harvests EXITS the ambient stacking layer: harvest
            # (the controlled few, tied to alerts) wins over stacked traffic (the
            # ambient many). Turn OFF its stacked sims (record in _displaced so
            # they revert to the bucket default on release, and so a human "off" is
            # still distinguishable) and drop it from _stacked so the next rotation
            # doesn't double-manage it. This is what keeps a stacked client fully
            # harvestable even while running multiple sims.
            for s in self._stacked.pop(hostname, set()):
                if s != sim_id and s not in engine_owned and s not in disp:
                    overrides[s] = "off"
                    self._displaced.setdefault(hostname, set()).add(s)
        if site and site != from_site:
            overrides["wsite"] = site
        # Cell quota: also pin the client's SSID (+ password + auth type) to the
        # cell, so a "MIA-PSK" quota lands the client on the PSK SSID — not just
        # the site. ssid_auth tells the client how to connect (psk/mpsk/1x/open).
        if cell:
            for src, key in (("ssid", "ssid"), ("ssidpw", "ssidpw")):
                val = str(cell.get(src) or "").strip()
                if val:
                    overrides[key] = val
            overrides["ssid_auth"] = self._cell_auth(cell)
        # Write the overrides and log.
        if overrides:
            await self._engine_set(hostname, overrides)
        logger.info("SimQuotaEngine: assigned %s → sim=%s site=%s (from %s)",
                    hostname, sim_id or "(presence)", site or "*", from_site or "*")

    async def _release(self, hostname: str, sim_id: str, from_site: str,
                       quota_key: Optional[str] = None) -> None:
        """Release ``hostname`` from a quota: remove its sim flag and restore its site."""
        # Need a registry.
        reg = self._registry()
        if reg is None:
            return
        # Revert the sim flag by DELETION so the client returns to its bucket
        # default (ON or OFF) — setting "off" would linger as a real override
        # when the bucket default is ON, keeping a released sim forced off
        # instead of reverting (the old "reverts to bucket default via registry
        # prune" only pruned when the bucket was off). _engine_remove is a no-op
        # when the engine doesn't own the key (e.g. a human reclaimed the sim
        # mid-assignment). A PRESENCE quota (sim_id empty) sets NO sim flag.
        if sim_id:
            await self._engine_remove(hostname, [sim_id])
        # Restore the pre-assignment site UNLESS another ledger entry still
        # re-homes this client (multi_capable packing can stack re-homing
        # quotas on one client), in which case keep wsite at that other quota's
        # target so releasing one doesn't undo the other's re-home. A manual
        # operator wsite pin is preserved (revert target == the from_site
        # _natural_site captured at assign, which honors a manual wsite).
        c = reg.get(hostname) or {}
        cur_site = self._effective_site(hostname, c)
        target = (self._remaining_rehome_target(hostname, quota_key)
                  if quota_key else None)
        # Keep another quota's re-home, else restore the original site.
        if target:
            if cur_site != target:
                await self._engine_set(hostname, {"wsite": target})
        elif from_site and cur_site != from_site:
            await self._engine_set(hostname, {"wsite": from_site})
        logger.info("SimQuotaEngine: released %s ← sim=%s (site %s)",
                    hostname, sim_id or "(presence)", target or from_site or "*")

    @staticmethod
    def _cell_auth(cd: Dict[str, Any]) -> str:
        """How an SSID cell authenticates: 'psk', 'mpsk', '1x' or 'open'.
        Same rule as the matrix editor's csCellAuth: the explicit auth when it is
        a known type, else '1x' for an SSID literally named 1X, else 'psk'."""
        auth = str(cd.get("auth") or "").strip().lower()
        if auth in SSID_AUTH_TYPES:
            return auth
        return "1x" if str(cd.get("ssid") or "").strip().upper() == "1X" else "psk"

    # ── JIT 802.1X accounts ─────────────────────────────────────────────────
    @staticmethod
    def _dot1x_cell_backend(cd: Dict[str, Any]) -> str:
        """The account location of a 1X cell ('' = manual / not a 1X cell).
        Uses _cell_auth (the matrix editor's csCellAuth rule)."""
        # A 1X cell with a known account backend.
        is_1x = SimQuotaEngine._cell_auth(cd) == "1x"
        backend = str(cd.get("dot1x_account") or "").strip().lower()
        return backend if is_1x and backend in DOT1X_BACKENDS else ""

    def _dot1x_wanted(self, now: float) -> Dict[str, Dict[str, str]]:
        """hostname -> {username, backend, cell} for every live client the
        engine currently has on a JIT 1X cell. Re-reads the registry: the
        reconcile snapshot predates this sweep's placement. A client unseen
        for DOT1X_STALE_S is treated as torn down."""
        # Username helper and the JIT 1X cells.
        from sim_config import username_for
        cells = getattr(self, "_cells_by_name", {}) or {}
        jit = {n: cd for n, cd in cells.items() if self._dot1x_cell_backend(cd)}
        out: Dict[str, Dict[str, str]] = {}
        if not jit:
            return out
        # Find live clients placed on a JIT cell.
        for h, c in self._all_clients().items():
            try:
                ls = float(c.get("last_seen") or 0)
            except (TypeError, ValueError):
                continue
            # Skip stale clients.
            if not ls or (now - ls) >= DOT1X_STALE_S:
                continue
            # Find the client's cell.
            cell = self._cell_of(h, c, self._effective_site(h, c), jit)
            if not cell:
                continue
            # Record the client's username, backend and cell.
            user = str(username_for(h) or "").strip().lower()
            if user:
                out[h] = {"username": user, "backend": self._dot1x_cell_backend(jit[cell]),
                          "cell": cell}
        return out

    async def _dot1x_send(self, msg_type: str, data: Dict[str, Any]) -> bool:
        """Send a JIT 802.1X message to the hub; return True on success."""
        # Need a control plane.
        cp = getattr(self.spoke, "control_plane", None)
        if cp is None:
            return False
        # Send it; failures are retried next sweep.
        try:
            return bool(await cp.send_to_hub(msg_type, data))
        except Exception as exc:  # noqa: BLE001 — retried next sweep
            logger.debug("dot1x: %s send failed: %s", msg_type, exc)
            return False

    async def _dot1x_notify(self, hostname: str) -> None:
        """Push the client's changed overrides to it, ignoring errors."""
        # Call the spoke's override-changed hook if it has one.
        cb = getattr(self.spoke, "_on_client_override_changed", None)
        if cb is not None:
            try:
                await cb(hostname)
            except Exception:  # noqa: BLE001
                pass

    async def _reconcile_dot1x(self, now: float) -> None:
        """Diff the wanted JIT accounts against what we've asked the hub for:
        PROVISION new/changed ones, RELEASE (and drop the delivered password)
        for clients the engine no longer has on a JIT cell, re-request any
        provision the hub hasn't answered, and SYNC the full set periodically
        so the hub can catch anything a lost frame missed."""
        # Work out which accounts are wanted.
        try:
            wanted = self._dot1x_wanted(now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("dot1x: wanted-set build failed: %s", exc)
            return
        # Release accounts that are no longer wanted.
        changed = False
        for h, st in list(self._dot1x.items()):
            w = wanted.get(h)
            # Same account: just update the cell if it moved.
            if w and w["username"] == st.get("username") and w["backend"] == st.get("backend"):
                if w["cell"] != st.get("cell"):
                    st["cell"] = w["cell"]
                    changed = True
                continue
            # Release it and remove the password.
            await self._dot1x_send("CS_DOT1X_RELEASE", {
                "hostname": h, "username": st.get("username"), "backend": st.get("backend")})
            self._dot1x.pop(h, None)
            await self._engine_remove(h, ["dot1x_password"])
            await self._dot1x_notify(h)
            changed = True
            logger.info("dot1x: released %s (%s/%s)", h, st.get("backend"), st.get("username"))
        # Provision new accounts, or re-request unanswered ones.
        for h, w in wanted.items():
            st = self._dot1x.get(h)
            if st and (st.get("delivered") or now - float(st.get("requested_at") or 0) < DOT1X_RESEND_S):
                continue
            # Record before sending: the hub's CS_DOT1X_CREDENTIAL reply can
            # race the send's return and is only accepted for known clients.
            self._dot1x[h] = {**w, "requested_at": now, "delivered": False,
                              "version": (st or {}).get("version", 0)}
            # Keep the record if sent; otherwise roll it back.
            if await self._dot1x_send("CS_DOT1X_PROVISION", {"hostname": h, **w}):
                changed = True
            elif st is None:
                self._dot1x.pop(h, None)
            else:
                self._dot1x[h] = st
        # Periodically sync the full set with the hub.
        if now - self._dot1x_last_sync >= DOT1X_SYNC_S and (self._dot1x or wanted):
            active = [{"hostname": h, "username": st.get("username"), "backend": st.get("backend"),
                       "cell": st.get("cell"), "version": st.get("version", 0)}
                      for h, st in self._dot1x.items()]
            if await self._dot1x_send("CS_DOT1X_SYNC", {"active": active}):
                self._dot1x_last_sync = now
        # Save the state if anything changed.
        if changed:
            await asyncio.to_thread(self._save_dot1x)

    async def dot1x_credential(self, d: Dict[str, Any]) -> Dict[str, Any]:
        """Hub → CS_DOT1X_CREDENTIAL: apply (or revoke) a JIT account password
        on the named clients as an engine-owned ``dot1x_password`` override.
        Never echoes the password."""
        # Read the request.
        username = str(d.get("username") or "").strip().lower()
        backend = str(d.get("backend") or "").strip().lower()
        revoke = bool(d.get("revoke"))
        password = d.get("password")
        # A password is required unless revoking.
        if not revoke and not (isinstance(password, str) and password):
            return {"status": "ERROR", "message": "missing password"}
        # Credential version.
        try:
            version = float(d.get("version") or 0)
        except (TypeError, ValueError):
            version = 0.0
        # Apply to each named client.
        applied, skipped = [], []
        for h in d.get("hostnames") or []:
            h = str(h or "").strip()
            st = self._dot1x.get(h)
            # Only clients we asked for under this exact account — a stale
            # credential for a client since moved elsewhere is ignored.
            if not h or not st or st.get("username") != username or st.get("backend") != backend:
                skipped.append(h)
                continue
            # Revoke or set the password.
            if revoke:
                await self._engine_remove(h, ["dot1x_password"])
                # Forget it so the next sweep re-provisions if the client is
                # still on a JIT cell (operator delete while assigned).
                self._dot1x.pop(h, None)
            else:
                await self._engine_set(h, {"dot1x_password": password})
                st.update({"delivered": True, "version": version})
            # Notify the client.
            await self._dot1x_notify(h)
            applied.append(h)
        # Save the state and reply.
        if applied:
            await asyncio.to_thread(self._save_dot1x)
        return {"status": "SUCCESS", "applied": applied, "skipped": skipped, "revoked": revoke}

    def dot1x_mark_undelivered(self, hostname: str) -> None:
        """The client's overrides were wiped (Control Panel Clear) — re-request
        on the next sweep so the hub re-delivers the (unchanged) password."""
        # Reset the record so it is requested again.
        st = self._dot1x.get(str(hostname or "").strip())
        if st:
            st.update({"version": 0, "delivered": False, "requested_at": 0})
            self._save_dot1x()

    def dot1x_managed(self, hostname: str) -> bool:
        """True when the engine manages a JIT 802.1X account for ``hostname``."""
        return str(hostname or "").strip() in self._dot1x

    async def _engine_set(self, hostname: str, overrides: Dict[str, Any]) -> None:
        """Set engine-owned overrides, recording provenance in ``engine_keys``
        so the reconcile tail can later remove ONLY keys the engine set (never
        a human manual pin). Falls back to plain ``set_overrides`` for
        fake/test registries that don't track provenance (behavior identical
        minus the engine_keys bookkeeping)."""
        # Need a registry.
        reg = self._registry()
        if reg is None:
            return
        # Use provenance tracking when the registry supports it.
        if hasattr(reg, "set_engine_overrides"):
            await reg.set_engine_overrides(hostname, overrides)
        else:
            await reg.set_overrides(hostname, overrides)

    async def _engine_remove(self, hostname: str, keys: List[str]) -> None:
        """Revert engine-owned keys by DELETION (return to bucket default).
        Falls back to setting each key ``"off"`` for fakes without
        ``remove_engine_keys`` — matches the pre-provenance release behavior
        (and the fake's set_overrides doesn't prune, so the "off" lingers in
        the fake exactly as it did before)."""
        # Need a registry.
        reg = self._registry()
        if reg is None:
            return
        # Remove keys when supported, else set them off.
        if hasattr(reg, "remove_engine_keys"):
            await reg.remove_engine_keys(hostname, keys)
        else:
            await reg.set_overrides(hostname, {k: "off" for k in keys})

    def _remaining_rehome_target(self, hostname: str,
                                 excluding_key: Optional[str]) -> Optional[str]:
        """Target site another ledger entry still re-homes ``hostname`` to.

        A ledger entry re-homed ``hostname`` when its ``site`` differs from the
        ``from_site`` it recorded for that client. While any other entry still
        re-homes the client, releasing this quota must keep ``wsite`` at that
        target instead of reverting to ``from_site`` (which would undo the other
        quota's re-home — the multi_capable packing × re-home edge case). Returns
        ``None`` when no other quota re-homes the client.
        """
        # Look for another entry whose site differs from the client's original site.
        for key, entry in self._ledger.items():
            if key == excluding_key:
                continue
            clients = entry.get("clients") or {}
            if hostname not in clients:
                continue
            esite = entry.get("site") or ""
            fsite = clients.get(hostname) or ""
            if esite and esite != fsite:
                return esite
        return None

    # ── SSID placement (design doc §5) ───────────────────────────────────────
    async def _place(self, hostname: str, cell: Dict[str, Any]) -> None:
        """Move a client onto an SSID cell by setting its connectivity overrides
        (wsite/ssid/ssidpw/ssid_auth). Delivered via the served [username] layer, so it
        wins over the client's bucket. Non-toggle overrides survive the registry
        prune (unlike on/off sim flags)."""
        # Need a registry.
        reg = self._registry()
        if reg is None:
            return
        # Build the connectivity overrides from the cell.
        overrides: Dict[str, Any] = {}
        for src, key in (("site", "wsite"), ("ssid", "ssid"), ("ssidpw", "ssidpw")):
            val = str(cell.get(src) or "").strip()
            if val:
                overrides[key] = val
        # Always send the auth type: an open cell has no ssidpw, so the client
        # must be told not to use any password left over from an earlier cell.
        overrides["ssid_auth"] = self._cell_auth(cell)
        # Apply them.
        if overrides:
            await reg.set_overrides(hostname, overrides)

    def _cell_of(self, hostname: str, c: Dict[str, Any], site: str,
                 cells: Dict[str, Dict[str, Any]]) -> str:
        """Which cell (by name) this client currently sits on at ``site`` — matched
        by its effective ssid (override → bucket default)."""
        # The client's effective SSID.
        ov = c.get("overrides") or {}
        ssid = str(ov.get("ssid") or (c.get("config") or {}).get("ssid") or "").strip()
        # Find the cell at this site with that SSID.
        for name, cd in cells.items():
            if str(cd.get("site") or "").strip() == site and str(cd.get("ssid") or "").strip() == ssid:
                return name
        return ""

    def _quota_cell(self, q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """If a quota's ``site`` names an SSID cell (Pool & SSID matrix), return
        that cell dict; else None. A cell quota scopes to the cell's physical
        site and pins the assigned client's ssid/ssidpw to the cell."""
        return getattr(self, "_cells_by_name", {}).get(str(q.get("site") or "").strip())

    async def _reconcile_weighted(self, clients: Dict[str, Any], now: float,
                                  actions: Dict[str, int]) -> None:
        """Spread the SPARE pool (clients no harvest quota claimed this sweep)
        across each site's weighted SSID cells — the ~99% random clients, with NO
        per-client accounting (no ledger). Each weighted rule is {site, ssid,
        weight, all}: clients split proportional to weight; weight 0 = that cell
        takes none; a cell flagged ``all`` soaks the balance after the split.
        Runs AFTER the harvest loop so it only touches clients not pinned to a
        quota. Stateless: it just sets each spare client's ssid/wsite each sweep."""
        # Reset warnings and read the weighted rules.
        self._placement_warnings = []
        try:
            rules = self.spoke.local_store.get_ssid_weights() or []
        except Exception:  # noqa: BLE001
            return
        # Known cells.
        cells = getattr(self, "_cells_by_name", {})
        if not rules:
            # No weighted rules configured → even spread across every enabled
            # cell. Without this an engine-driven client (whose bucket carries no
            # wsite/ssid) that no quota claims gets NO SSID and the client script
            # builds "<wsite>-<ssid>" = "-".
            rules = [{"ssid": name, "weight": 1} for name in cells]
        if not rules:
            return
        # Placement only needs "seen recently" — NOT the gateway-confirmed-down
        # exclusion harvest applies: a client with no SSID can never prove its
        # gateway, so excluding it here would strand it unplaced forever.
        online = {h for h, c in clients.items()
                  if c.get("last_seen") and (now - float(c["last_seen"])) < HARVEST_WINDOW_S}
        # NO tier filtering here, deliberately: EVERY spare client does background
        # work, T1 included. Reserving T1s out of the ambient spread would leave a
        # T1 no quota happens to need with no SSID/site placement — idle — and an
        # idle T1 is worse than a busy one, because nothing is lost by loading it:
        # harvest runs BEFORE this pass and preempts ambient (stacked/ambient sims
        # live outside the ledger, so _engine_sims_for is empty for a background
        # client and _pool_eligible admits it). A T1 doing background work is
        # therefore reclaimed into a quota the moment one needs it — see the tier
        # upgrade pass, which will displace a T2 to make room for it.
        # Group rules by the cell's physical site.
        by_site: Dict[str, List[Dict[str, Any]]] = {}
        # Skip rules for unknown cells or cells without a site.
        for r in rules:
            cname = str(r.get("ssid") or r.get("cell") or "").strip()
            cell = cells.get(cname)
            if not cell:
                continue
            site = str(cell.get("site") or r.get("site") or "").strip()
            if not site:
                continue
            # Record the rule under its site.
            by_site.setdefault(site, []).append({
                "cell": cell, "name": cname,
                "weight": max(0.0, float(r.get("weight") or 0)),
                "all": bool(r.get("all")),
            })

        # Cross-site spread for TENANT-POOL spare (assignable-anywhere clients):
        # an unclaimed tenant-pool client is eligible for EVERY site, so the old
        # per-site filter let whichever site sorted first swallow them all —
        # piling every drone onto one server/site. Instead distribute them across
        # the weighted sites (ambient_site_weights; default even) so drones spread
        # across servers/sites and a single server failure can't drop a whole
        # site's worth. Physically RF-bound clients still stay on their chamber.
        sites = list(by_site.keys())
        try:
            site_w = self.spoke.local_store.get_ambient_site_weights() or {}
        except Exception:  # noqa: BLE001
            site_w = {}
        # Cross-site weight per site = per-site load weight × the SUM of that
        # site's weighted cell rules. The cell-sum is what makes a site with more
        # (or higher-weighted) cells draw a proportionally larger share of the
        # tenant-pool — without it, every site got an EQUAL site share split
        # across however many cells it had, so a 2-cell site starved each cell
        # vs a 1-cell site (the "per-cell counts off vs weights" symptom: equal
        # cell weights produced unequal per-cell counts). The per-site weight
        # (Ambient distribution → Per-site, default 1) is a MULTIPLIER on top of
        # the cell pull, so an operator can bias a whole site 2× without
        # re-weighting every cell; 0 zeros a site out. A site whose cells are all
        # `all` / weight-0 (sum 0) floors its base at 1 so it still receives an
        # even share for its `all` cell to soak.
        weights: Dict[str, float] = {}
        # Weight each site by its cell weights times its site weight.
        for s in sites:
            cell_sum = float(sum(r["weight"] for r in by_site.get(s, [])))
            base = max(1.0, cell_sum)              # all/weight-0-only site → floor 1
            sw = float(site_w.get(s, 1) or 0) if s in site_w else 1.0
            weights[s] = max(0.0, sw * base)
        # All zero means an even split.
        if sum(weights.values()) <= 0:
            weights = {s: 1.0 for s in sites}          # unset / all-zero → even split
        # Assign tenant-pool clients to sites.
        spread_site: Dict[str, str] = {}
        _counts = {s: 0 for s in sites}
        for h in (h for h in online
                  if h not in self._claimed_site and self._is_tenant_pool_client(h)):
            # weighted round-robin: place on the site most UNDER its target share.
            s = min(sites, key=lambda s: (_counts[s] / weights[s]) if weights[s] > 0 else float("inf"))
            spread_site[h] = s
            _counts[s] += 1

        for site, srules in by_site.items():
            await asyncio.sleep(0)  # yield per site — the weighted spread scales to 1000s of clients
            # Spare = online clients physically here (RF chamber) OR a tenant-pool
            # client this sweep's cross-site spread assigned here, that no harvest
            # quota already claimed this sweep.
            spare = [h for h in online
                     if h not in self._claimed_site
                     and (self._physical_site_of(h) == site or spread_site.get(h) == site)]
            if not spare:
                continue
            # Split the spare clients across weighted cells.
            weighted = [r for r in srules if r["weight"] > 0]
            all_rule = next((r for r in srules if r["all"]), None)
            total_w = sum(r["weight"] for r in weighted)
            n = len(spare)
            alloc: Dict[str, int] = {r["name"]: 0 for r in srules}
            # Proportional split with whole numbers.
            if total_w > 0:
                raw = [(r, n * r["weight"] / total_w) for r in weighted]
                for r, x in raw:
                    alloc[r["name"]] = int(x)
                rem = n - sum(alloc.values())
                if all_rule is not None:            # balance → the `all` cell
                    alloc[all_rule["name"]] += rem
                else:                                # largest-remainder among weighted
                    for r, _x in sorted(raw, key=lambda t: t[1] - int(t[1]),
                                        reverse=True)[:max(0, rem)]:
                        alloc[r["name"]] += 1
            elif all_rule is not None:               # no weights set → everyone to `all`
                alloc[all_rule["name"]] = n
            # Hand out the spare clients per allocation (order is arbitrary — these
            # are random clients; no stickiness needed).
            i = 0
            placed = 0
            for r in srules:
                take = alloc.get(r["name"], 0)
                for h in spare[i:i + take]:
                    await self._place(h, r["cell"])
                    self._claimed_site[h] = site
                    actions["assigned"] += 1
                    placed += 1
                    if placed % 200 == 0:
                        await asyncio.sleep(0)  # keep the loop responsive at 1000s of clients
                i += take

    # ── weighted multi-sim stacking (design: fill spare clients up to cap) ────
    def _stackable_sims(self) -> List[str]:
        """Shareable sims the ambient pool may STACK: the operator's randomizable
        list (Config → the traffic sims the ambient pool runs — previously defined
        but unused by the engine; this pass finally consumes it) INTERSECT
        ``_sim_multi`` — never stack a sim the Sharing tile / SIM_META marks
        non-shareable, so flipping DNS/DHCP off drops them automatically. Empty
        randomizable → NO ambient stacking (opt-in; preserves prior behavior)."""
        return [s for s in (getattr(self, "_randomizable", []) or [])
                if self._sim_multi(s)]

    async def _clear_all_stacked(self, clients: Dict[str, Any]) -> None:
        """Revert every stacked sim (delete the override → bucket default) and
        empty the layer. Used on re-shuffle and when stacking is disabled."""
        for h, sims in list(self._stacked.items()):
            if sims:
                await self._engine_remove(h, list(sims))
        self._stacked = {}

    async def _reconcile_stacked(self, clients: Dict[str, Any], now: float,
                                 actions: Dict[str, int]) -> None:
        """Weighted multi-sim stacking over the SPARE pool. Fills each eligible
        client up to ``stack_cap`` shareable sims; a sim's breadth (how many
        clients run it) is proportional to its weight (weight 3 → ~3× the clients
        of weight 1). Re-shuffled every ``stack_rotation_s`` so no client holds
        the same set forever, and the per-client count VARIES (0..cap) — a client
        may end a rotation with just one heavy sim. Stacked sims live outside the
        ledger, so a stacked client stays fully harvestable; ``_assign`` clears a
        client's stack when a quota harvests it (harvest wins over the ambient
        many)."""
        # Read the cap and the stackable sims.
        cap = int(getattr(self, "_stack_cap", 3) or 0)
        candidates = self._stackable_sims()
        # Disabled: clear any stacking and stop.
        if cap <= 0 or not candidates:
            if self._stacked:                          # disabled → tear the layer down
                await self._clear_all_stacked(clients)
            return
        # Rotation gate: only re-shuffle every stack_rotation_s. Between rotations
        # the stacked overrides persist (registry + the tail's claimed union), and
        # _assign already drops a client from the layer the sweep harvest takes it,
        # so there is nothing to do until the next rotation.
        rotation_s = float(getattr(self, "_stack_rotation_s", 600.0) or 600.0)
        if self._stack_rotation_ts and (now - self._stack_rotation_ts) < rotation_s:
            return
        # Start a new rotation.
        self._stack_rotation_ts = now
        await self._clear_all_stacked(clients)         # release the old shuffle first
        # Eligible spare pool: harvestable, NOT harvested this sweep (no ledger
        # sim), NOT running any exclusive sim (off-network / monopolized), and no
        # human pin — the ambient "random many" the layer fills.
        pool = [h for h, c in clients.items()
                if self._is_harvestable(c, now)
                and not self._engine_sims_for(h)
                and not self._exclusive_running(h, c)
                and not self._has_manual_sim_pin(h, c)]
        # Nothing to stack.
        if not pool:
            return
        # Per-sim weights.
        weights = getattr(self, "_sim_weights", {}) or {}

        def _w(s: str) -> float:
            """Return the weight for sim ``s`` (default 1, never negative)."""
            # Bad values count as 1.
            try:
                return max(0.0, float(weights.get(s, 1.0)))
            except (TypeError, ValueError):
                return 1.0

        # Shuffle the pool and start empty sets.
        total_w = sum(_w(s) for s in candidates) or 1.0
        N = len(pool)
        random.shuffle(pool)
        assign: Dict[str, set] = {h: set() for h in pool}
        # Slot apportionment: total slots = N*cap, split ∝ weight → each sim
        # targets (weight-share × N × cap) random clients (clamped ≤ N). Only
        # clients still UNDER cap are eligible, so no client exceeds stack_cap;
        # heavier sims reach more clients (breadth ∝ weight), lighter sims may
        # leave a client with a single sim.
        # Give each sim its share of random clients under the cap.
        for s in candidates:
            target = min(N, int(round(_w(s) / total_w * N * cap)))
            if target <= 0:
                continue
            under = [h for h in pool if len(assign[h]) < cap]
            random.shuffle(under)
            for h in under[:target]:
                assign[h].add(s)
            await asyncio.sleep(0)                      # yield per sim (scales to 1000s)
        # Apply the stacked sims.
        placed = 0
        for h, sims in assign.items():
            if not sims:
                continue
            await self._engine_set(h, {s: "on" for s in sims})
            self._stacked[h] = set(sims)
            actions["assigned"] += 1
            placed += 1
            if placed % 200 == 0:
                await asyncio.sleep(0)

    # ── reconcile ────────────────────────────────────────────────────────────
    async def reconcile(self) -> Dict[str, Any]:
        """One sweep: align the ledger + overrides with effective_sim_quotas."""
        async with self._reconcile_lock:
            # Hold the lock so only one sweep runs at a time; read the target quotas.
            quotas = self.spoke.local_store.get_effective_sim_quotas() or []
            # Device-kind quotas (T3 IoT fleet) are realized by a SEPARATE pass —
            # they target T3 hosts with a device composition, not harvested
            # clients — so split them off before the sim/presence loop below.
            device_quotas = [q for q in quotas if q.get("kind") == "device"]
            quotas = [q for q in quotas if q.get("kind") != "device"]
            # Sweep time, client snapshot, quota keys and per-sweep host indexes.
            now = time.time()
            self._sweep_now = now          # for _assign / _diag_reason (no `now` arg)
            clients = self._all_clients()
            eff_keys = {_quota_key(q) for q in quotas}
            self._refresh_host_index()
            # Per-sweep caches for sim shareability + SIM_META. Both are stable
            # within a sweep (a config push serializes on the reconcile lock and
            # re-runs the sweep), so caching them once avoids a local_store read
            # (get_sim_shareable) and a SIM_META import per client per quota —
            # O(quotas×clients). A change is still picked up on the next sweep.
            try:
                self._sim_shareable = dict(
                    self.spoke.local_store.get_sim_shareable() or {})
            except Exception:  # noqa: BLE001
                self._sim_shareable = {}
            try:
                from sim_quota import SIM_META as _SIM_META
                self._sim_meta = _SIM_META
                self._sim_meta_keys = list(_SIM_META.keys())
            except Exception:  # noqa: BLE001
                self._sim_meta = None
                self._sim_meta_keys = []
            # Sim-stacking config (weighted multi-sim fill of the spare pool) —
            # cached once per sweep like the shareability/meta above.
            try:
                self._stack_cap = int(self.spoke.local_store.get_stack_cap())
                self._stack_rotation_s = float(self.spoke.local_store.get_stack_rotation_s())
                self._sim_weights = dict(self.spoke.local_store.get_sim_weights() or {})
                self._randomizable = list(self.spoke.local_store.get_randomizable_sims() or [])
                self._harvest_cooldown_s = float(self.spoke.local_store.get_harvest_cooldown_s())
            except Exception:  # noqa: BLE001
                self._stack_cap, self._stack_rotation_s = 3, 600.0
                self._sim_weights, self._randomizable = {}, []
                self._harvest_cooldown_s = 14400.0
            # Prune harvest-cooldown stamps that have fully expired (no longer
            # block anything) so the map stays bounded to currently-cooling clients.
            if self._harvest_cooldown_s > 0 and self._last_harvest:
                _cut = now - self._harvest_cooldown_s
                _stale = [h for h, t in self._last_harvest.items() if t < _cut]
                for h in _stale:
                    self._last_harvest.pop(h, None)
            # SSID-cell index for this sweep. A quota whose `site` names a cell
            # (e.g. "MIA-PSK") scopes to the cell's physical SITE and pins each
            # assigned client's ssid/ssidpw to the cell — a self-contained cell
            # quota. The weighted spread (_reconcile_weighted) reuses this index.
            self._cells_by_name = {}
            try:
                for cd in (self.spoke.local_store.get_ssid_matrix() or []):
                    nm = str(cd.get("name") or cd.get("ssid_name") or "").strip()
                    if nm and cd.get("enabled", True):
                        self._cells_by_name[nm] = cd
            except Exception:  # noqa: BLE001
                self._cells_by_name = {}

            # Action counters.
            actions = {"assigned": 0, "released": 0, "kept": 0}
            # Exclusivity: a tenant-pool client belongs to exactly ONE physical
            # SITE per sweep (no MIA+DFW), and to exactly ONE SSID CELL (no
            # MIA-PSK+MIA-ACD). Seed both from the current ledger (first entry
            # wins) so an already-homed client stays put; the sim quotas below
            # claim into these maps. _claimed_cell keys sharing too: quotas on the
            # SAME cell reuse each other's clients (dns_fail stacks onto the cell's
            # Clients Associated), different cells don't.
            self._claimed_site: Dict[str, str] = {}
            self._claimed_cell: Dict[str, str] = {}
            # Seed the claims from the current ledger.
            for _e in self._ledger.values():
                _s = str(_e.get("site") or "")
                _ck = str(_e.get("claim") or _s)
                for _h in (_e.get("clients") or {}):
                    if _s:
                        self._claimed_site.setdefault(_h, _s)
                    if _ck:
                        self._claimed_cell.setdefault(_h, _ck)
            # Harvest quotas run FIRST and claim their exact (accounted) clients;
            # the weighted random spread (below, after the loop) then places every
            # remaining spare client — so only the ~1% harvested is accounted for.
            # Process PRESENCE quotas (sim_id empty — "Clients Associated") first
            # so clients are homed to their site before the sim quotas that stack
            # onto them run. get_all() is a per-sweep SNAPSHOT COPY, so a same-
            # sweep re-home isn't visible to a later sim quota via _effective_site
            # — the sim quotas instead consult the ledger (homed_here) below.
            # Order: PRESENCE first (home clients), then EXCLUSIVE (non-shareable,
            # e.g. dns_fail / ssidpw_fail) sims so they claim bare clients before
            # shareable sims stack onto the rest, then the shareable sims.
            # Exclusivity is GLOBAL (_sim_multi — SIM_META / Sharing tile), the
            # SAME authority the reconcile loop below uses (line ~1108). The sort
            # previously keyed off the abandoned per-quota ``multi_capable`` flag
            # (removed as an input by the "sharing is GLOBAL only" change, which
            # fixed the loop but left this sort), so a stored row carrying a stale
            # ``multi_capable=True`` sorted an EXCLUSIVE sim (e.g. dns_fail) into
            # the shareable group — processed LAST, after other exclusives had
            # claimed every bare client, leaving it 0 assigned (its Central alert
            # then never fires). Keying off _sim_multi keeps sort + loop in sync.
            quotas = sorted(quotas, key=lambda q: 0 if not (q.get("sim_id") or "")
                            else (1 if not self._sim_multi(q.get("sim_id") or "") else 2))
            # Per-quota candidate diagnostics for the Config → Engine State view —
            # rebuilt every sweep so an operator can see WHY a quota is underfilled
            # (how many clients are eligible vs blocked, and by what). See
            # _diag_reason + quota_diagnostics().
            self._quota_diag: Dict[str, Any] = {}
            for q in quotas:
                # Yield each quota so a large sweep can't monopolize the event loop
                # and starve the WS keepalive (a >5s block drops the hub link with
                # 1011 keepalive ping timeout → flap).
                await asyncio.sleep(0)
                # Ledger key and sim for this quota.
                key = _quota_key(q)
                sim_id = q.get("sim_id") or ""
                # Sharing is GLOBAL, not per-quota: a quota stacks only if the SIM
                # itself is shareable (Simulation-Sharing tile / SIM_META via
                # _sim_multi), never a stale per-quota flag. That divergence made
                # the keep-loop see a client's OWN harvested sim as an exclusive
                # sim monopolizing it → release-and-re-pick every sweep (churn). A
                # presence quota (no sim) always stacks.
                multi = True if not sim_id else self._sim_multi(sim_id)
                site = q.get("site") or ""
                # If `site` names an SSID cell (e.g. "MIA-PSK"), scope to the
                # cell's PHYSICAL site for all in-site/pool/claim tests, and pin
                # that cell's SSID on the clients we assign. The ledger KEY still
                # carries the cell name (via _quota_key), so MIA-PSK and MIA-ACD
                # are distinct quotas that can coexist at the same site.
                cell = self._quota_cell(q)
                scope_site = str(cell.get("site") or "") if cell else site
                # claim = the SHARING + EXCLUSIVITY identity: the SSID cell name
                # for a cell quota, else the (physical) site. Quotas with the same
                # claim share clients; different claims can't hold the same client.
                # SOURCE-SCOPED (Phase 4): the row's source (Central/Mist, parsed
                # from its prefixed alert_id) prefixes the claim so a Central row
                # and a Mist row on the SAME cell/site keep SEPARATE clients — each
                # runs its own, counts/learning independent per row. Same-source
                # rows still share/stack as before. The prefix is the only seam.
                _src, _ = parse_alert_source(str(q.get("alert_id") or ""))
                _base_claim = str(cell.get("name") or scope_site) if cell else scope_site
                claim_key = f"{_src}:{_base_claim}"
                # How many clients this quota wants.
                target = int(q.get("count") or 1)
                # A PRESENCE quota (sim_id empty — "Clients Associated") homes N
                # clients to the site and runs no sim; it's still a real ledger
                # entry the engine keeps filled (substitute on offline/dead).
                entry = self._ledger.setdefault(
                    key, {"sim_id": sim_id, "site": scope_site, "clients": {}})
                # Keep the entry's details current.
                entry["sim_id"] = sim_id
                entry["site"] = scope_site
                entry["claim"] = claim_key
                # Alias the stored dict (NOT `or {}` — an empty dict is falsy,
                # so `or {}` would rebind to a fresh dict and mutations wouldn't
                # land in the ledger).
                assigned = entry.setdefault("clients", {})
                # STICKINESS: the clients this quota held entering the sweep. The
                # top-up prefers these so, when the eligible pool > target, the SAME
                # clients stay assigned instead of the set reshuffling every sweep
                # (the observed assign/release thrash — amplified by sim clients
                # flapping their WS and by shareable⇄exclusive contention).
                _prev_holders = set(assigned)

                # Walk the ledger: keep eligible clients, drop ineligible ones.
                # An offline client is NOT released outright — the sim keeps
                # running on the VM through a WS blip, so we keep it in the
                # ledger and let a substitute fill the online gap; when it
                # returns (online-assigned > N) the over-N trim releases one.
                # Only a client offline past OFFLINE_TTL_S is treated as dead
                # and released so it can rejoin the pool. ``producing`` is the
                # online+in-site+sim-on subset that counts toward N.
                producing: List[str] = []
                # Check each client this quota holds.
                for h, from_site in list(assigned.items()):
                    c = clients.get(h)
                    if c is None:
                        # Vanished from the registry — drop the dead entry.
                        assigned.pop(h, None)
                        continue
                    # Media/transport gate for RETAINED holders, before the flag and
                    # offline checks: a holder whose transport is now unknown, or
                    # whose media no longer matches, is released even while its
                    # heartbeat is live. Otherwise an offline stale holder is kept
                    # as "producing" and counted fulfilled.
                    if not self._media_ok(c, sim_id):
                        await self._release(h, sim_id, from_site, key)
                        assigned.pop(h, None)
                        actions["released"] += 1
                        continue
                    if sim_id and not self._has_sim_on(c, sim_id):
                        # Lost the sim override (human cleared it) — drop from
                        # ledger, don't fight the human. A PRESENCE quota has no
                        # sim flag to lose; it stays until it drifts off-site or
                        # goes dead (handled below).
                        assigned.pop(h, None)
                        continue
                    if scope_site and self._effective_site(h, c) != scope_site:
                        # Drifted off-site — release, let a substitute pick up.
                        await self._release(h, sim_id, from_site, key)
                        assigned.pop(h, None)
                        actions["released"] += 1
                        continue
                    # Not currently harvestable: dead clients are released.
                    if not self._is_harvestable(c, now):
                        last_seen = float(c.get("last_seen") or 0)
                        gw_down = self._is_gateway_down_confirmed(c)
                        if gw_down or (now - last_seen) > OFFLINE_TTL_S:
                            # Gone past OFFLINE_TTL_S (unseen) → DEAD, OR a
                            # confirmed gateway drop (no gateway for a full
                            # OFFLINE_TTL_S — see _is_gateway_down_confirmed,
                            # which already applied that same 60-min grace) →
                            # release so a substitute replaces it. A gateway-
                            # confirmed-down client is heartbeating fine but
                            # isn't actually producing (e.g. a detached
                            # dongle), so it gets NO further last_seen grace on
                            # top of the 60 min it already had.
                            await self._release(h, sim_id, from_site, key)
                            assigned.pop(h, None)
                            actions["released"] += 1
                            continue
                        # Offline but NOT dead: the sim still runs on its VM, so
                        # it's still PRODUCING — keep it COUNTED (no substitute; the
                        # fleet's ~20% availability buffer covers the gap). Without
                        # this the runner dropped out of `producing` the moment it
                        # passed HARVEST_WINDOW_S (30 min) → a substitute was picked
                        # and the over-N trim evicted it, i.e. it churned at 30 min
                        # instead of the intended 60 min OFFLINE_TTL.
                        producing.append(h)
                        actions["kept"] += 1
                        continue
                    if multi and sim_id and self._exclusive_running(h, c):
                        # This is a SHAREABLE sim but an EXCLUSIVE sim now
                        # monopolizes the client (exclusive quotas run first) —
                        # yield it so a client never runs a shareable + exclusive.
                        await self._release(h, sim_id, from_site, key)
                        assigned.pop(h, None)
                        actions["released"] += 1
                        continue
                    # Still good: keep it.
                    producing.append(h)
                    actions["kept"] += 1

                # Top up producing to N from the free-runner pool. First try
                # in-site free runners (clients whose hosting server / wsite is
                # already the quota site — respects physical placement). If the
                # quota opts into re-home (``rehome``) and the in-site pool is
                # exhausted, borrow free runners from OTHER sites and set
                # ``wsite`` to re-home them; the ledger records their NATURAL
                # site (engine re-homes reverted, manual wsite kept) as
                # ``from_site`` so a later release reverts it AND a packed fellow
                # quota is recognized as a re-homer (no cross-quota wsite
                # stomp).
                # Clients the engine has ALREADY homed to this site under any
                # other quota (typically a presence quota — "Clients Associated")
                # count as in-site here, so a sim quota's tests stack onto
                # presence-homed clients immediately instead of waiting for the
                # next sweep's snapshot to reflect the wsite re-home (get_all() is
                # a stale per-sweep copy).
                # Share by CELL, not site: only clients already homed to THIS cell
                # (same claim) count as homed_here — so dns_fail on MIA-PSK stacks
                # onto MIA-PSK's Clients Associated, but NOT onto MIA-ACD.
                # Computed OUTSIDE the top-up branch: the tier-upgrade pass below
                # runs when the quota is FULL (top-up skipped) and needs the same
                # in-site test.
                homed_here = set()
                if claim_key:
                    for e in self._ledger.values():
                        if (e.get("claim") or e.get("site") or "") == claim_key:
                            homed_here.update((e.get("clients") or {}).keys())
                # Per-quota tier policy: t1/t2 admit ONLY that tier; "best"
                # (unset) admits all and defers to the tenant tier_priority — the
                # sort below then prefers that tier. Hoisted with homed_here: the
                # tier-upgrade pass runs on a FULL quota, where the top-up that
                # used to define this is skipped.
                req_tier = str(q.get("tier") or "best").strip().lower()
                # Under target: top up.
                if len(producing) < target:
                    need = target - len(producing)
                    # A tenant-pool client (server not site-pinned) is assignable
                    # to any site, so it counts as in-site for a site-scoped
                    # harvest (assign sets its wsite=site). Physically-bound
                    # clients at OTHER sites are still excluded (RF isolation).
                    # _cell_ok_for excludes a client already claimed for a DIFFERENT
                    # cell this sweep (one SSID per client).
                    in_site = [h for h, c in clients.items()
                               if self._pool_eligible(h, c, sim_id, multi, now, assigned)
                               and self._tier_ok(c, req_tier)
                               and self._cell_ok_for(h, claim_key)
                               and (not scope_site or self._effective_site(h, c) == scope_site
                                    or h in homed_here
                                    or (self._is_tenant_pool_client(h) and self._site_ok_for(h, scope_site)))]
                    # Order: TIER preference first (best → T1 then T2), then sticky
                    # (clients this quota already held) so a sweep with spare
                    # eligibles keeps the current set instead of swapping (anti-osc).
                    in_site.sort(key=lambda h: (self._tier_rank(clients[h], req_tier),
                                                h not in _prev_holders))
                    # Take what is needed.
                    picks = in_site[:need]
                    if q.get("rehome") and len(picks) < need:
                        # Cross-site fallback: any other-site eligible runner.
                        # _assign sets wsite=site when the client's natural
                        # site differs, re-homing it; assigned[h] captures the
                        # NATURAL site (the snapshot ``c`` predates the override
                        # and _natural_site skips any engine-set wsite).
                        # Only TENANT-POOL clients can be re-homed across sites (a
                        # physically-bound client can't leave its chamber), and only
                        # if not already claimed for another site this sweep.
                        cross = [h for h, c in clients.items()
                                 if self._pool_eligible(h, c, sim_id, multi, now, assigned)
                                 and self._tier_ok(c, req_tier)
                                 and self._is_tenant_pool_client(h)
                                 and self._cell_ok_for(h, claim_key)
                                 and self._site_ok_for(h, scope_site)
                                 and (not scope_site or self._effective_site(h, c) != scope_site)]
                        cross.sort(key=lambda h: (self._tier_rank(clients[h], req_tier),
                                                  h not in _prev_holders))  # tier + sticky
                        picks += cross[:need - len(picks)]
                    # Assign each pick and record its natural site and claims.
                    for h in picks:
                        await self._assign(h, sim_id, scope_site, cell=cell)
                        c = clients.get(h) or {}
                        # Record the natural site (pre-rehome, manual wsite kept)
                        # so a packed fellow quota is recognized as a re-homer.
                        assigned[h] = self._natural_site(h, c)
                        if scope_site:
                            self._claimed_site[h] = scope_site   # one site per client per sweep
                        if claim_key:
                            self._claimed_cell[h] = claim_key    # one SSID cell per client per sweep
                        producing.append(h)
                        actions["assigned"] += 1

                # Cap the TOTAL ledger at N — "max means max." When a client flaps
                # offline we keep it AND add an online substitute, which can push
                # the ledger over N; trim the excess so ASSIGNED never exceeds the
                # target. Release OFFLINE-kept extras first (they're not producing
                # anyway), then the most-recently-added producing (the substitute,
                # not a returning original earlier in the ledger).
                over = len(assigned) - target
                if over > 0:
                    # Release offline extras first, then the newest producers.
                    offline_extras = [h for h in assigned if h not in producing]
                    to_release = offline_extras[:over]
                    if len(to_release) < over:
                        to_release += producing[target:][:over - len(to_release)]
                    for h in to_release:
                        from_site = assigned.pop(h, "")
                        await self._release(h, sim_id, from_site, key)
                        actions["released"] += 1

                # TIER UPGRADE. A quota at full strength never re-picks (the
                # top-up above is gated on len(producing) < target), so a quota
                # that filled with T2 dongles while every T1 radio was busy would
                # hold those T2s forever — even after a T1 freed up. Walk the
                # ledger and swap the worst-ranked holder for a better-ranked free
                # candidate, so a specific simulation moves onto a T1 as soon as
                # one is available and the displaced T2 falls back to the ambient
                # pool (background noise) on the next weighted pass.
                #
                # Only for rank-PREFERENCE modes (best / best_t2): a hard t1/t2
                # quota already admits one tier, so every holder ranks the same and
                # there is nothing to upgrade. In-site candidates only — an upgrade
                # is an optimization, and re-homing a client across sites to gain a
                # tier is not worth the disruption.
                if (self._effective_tier(req_tier) in ("best", "best_t2")
                        and target > 0 and len(assigned) >= target):
                    # Swap up to a few holders per sweep.
                    for _ in range(TIER_UPGRADE_PER_SWEEP):
                        # Find the worst-ranked holder.
                        held = [h for h in producing if h in assigned]
                        if not held:
                            break
                        worst = max(held, key=lambda h: self._tier_rank(
                            clients.get(h) or {}, req_tier))
                        worst_rank = self._tier_rank(clients.get(worst) or {}, req_tier)
                        if worst_rank <= 0:
                            break   # already on the preferred tier — nothing to gain
                        # Same eligibility filter as the in-site top-up pick, plus a
                        # STRICTLY better tier rank (no lateral swaps → no churn for
                        # churn's sake, and the loop always terminates).
                        cands = [h for h, c in clients.items()
                                 if h not in assigned
                                 and self._tier_rank(c, req_tier) < worst_rank
                                 and self._pool_eligible(h, c, sim_id, multi, now, assigned)
                                 and self._tier_ok(c, req_tier)
                                 and self._cell_ok_for(h, claim_key)
                                 and (not scope_site or self._effective_site(h, c) == scope_site
                                      or h in homed_here
                                      or (self._is_tenant_pool_client(h)
                                          and self._site_ok_for(h, scope_site)))]
                        # No better candidate.
                        if not cands:
                            break
                        best_h = min(cands, key=lambda h: self._tier_rank(
                            clients.get(h) or {}, req_tier))
                        # Release the outgoing holder FIRST so the swap can never
                        # push the ledger over N (the trim above already ran).
                        from_site = assigned.pop(worst, "")
                        await self._release(worst, sim_id, from_site, key)
                        producing.remove(worst)
                        self._claimed_site.pop(worst, None)
                        self._claimed_cell.pop(worst, None)
                        await self._assign(best_h, sim_id, scope_site, cell=cell)
                        c_new = clients.get(best_h) or {}
                        assigned[best_h] = self._natural_site(best_h, c_new)
                        if scope_site:
                            self._claimed_site[best_h] = scope_site
                        if claim_key:
                            self._claimed_cell[best_h] = claim_key
                        producing.append(best_h)
                        actions["upgraded"] = actions.get("upgraded", 0) + 1
                        logger.info(
                            "SimQuotaEngine: tier upgrade %s -> %s for quota %s (%s -> %s)",
                            worst, best_h, key,
                            (self._tier_of(clients.get(worst) or {}) or "?"),
                            (self._tier_of(c_new) or "?"))

                # Capture WHY this quota is (or isn't) filled — a read-only pass
                # over the harvestable pool attributing each not-assigned client's
                # blocking reason (see _diag_reason). Surfaced on Config → Engine
                # State so "underfilled 0/N" is self-explaining instead of opaque.
                # Count free-eligible, not-harvestable and blocked clients.
                blocked: Dict[str, int] = {}
                eligible_free = not_harvestable = 0
                _seen = 0
                for h, c in clients.items():
                    _seen += 1
                    if _seen % 250 == 0:
                        await asyncio.sleep(0)  # this pass is O(clients) PER quota — yield at 1000s scale
                    # Skip clients already assigned.
                    if h in assigned:
                        continue
                    if not self._is_harvestable(c, now):
                        not_harvestable += 1
                        continue
                    # Record why the client is blocked, if it is.
                    r = self._diag_reason(h, c, sim_id, multi, scope_site,
                                          claim_key, assigned,
                                          str(q.get("tier") or "best").strip().lower())
                    if r is None:
                        eligible_free += 1
                    else:
                        blocked[r] = blocked.get(r, 0) + 1
                # Save the diagnostics for this quota.
                self._quota_diag[key] = {
                    "sim_id": sim_id, "site": scope_site, "claim": claim_key,
                    "multi": multi, "target": target, "producing": len(producing),
                    "assigned": len(assigned), "eligible_free": eligible_free,
                    "not_harvestable": not_harvestable, "blocked": blocked,
                }

            # Release clients whose quota left the effective set. Legacy
            # placement:* ledger entries are DEPRECATED (placement is now the
            # stateless weighted spread) — drop them without a release; the
            # weighted pass re-sets each spare client's ssid this same sweep.
            for key in list(self._ledger.keys()):
                if key.startswith(PLACEMENT_PREFIX):
                    self._ledger.pop(key, None)
                    continue
                if key not in eff_keys:
                    entry = self._ledger.pop(key)
                    sim_id = entry.get("sim_id") or ""
                    for h, from_site in (entry.get("clients") or {}).items():
                        await self._release(h, sim_id, from_site, key)
                        actions["released"] += 1

            # Weighted random spread: place every spare (un-harvested) client
            # across the site's weighted SSID cells. Stateless, no accounting.
            await self._reconcile_weighted(clients, now, actions)

            # Weighted multi-sim STACKING: fill each spare (non-exclusive) client
            # up to stack_cap shareable sims, breadth ∝ per-sim weight, re-shuffled
            # every stack_rotation_s. Runs on the SAME spare pool the weighted
            # placement just homed; stacked clients stay fully harvestable.
            await self._reconcile_stacked(clients, now, actions)

            # Device-kind quotas (T3 IoT fleet): deliver each site's device
            # composition to its T3 host(s). Self-contained — only touches
            # iot_capable hosts via the iot_devices override (never the sim ledger).
            await self._reconcile_device_quotas(device_quotas, clients)

            # Reconcile engine-owned override keys against the ledger: drop
            # orphaned engine-set sim flags (a transient _release failure left
            # sim_id=on after the ledger entry was dropped) and re-prune every
            # client's on/off overrides against the CURRENT bucket default
            # (set_overrides prunes at write time; this catches flags that
            # became no-ops when the bucket config changed). Both are pure
            # hygiene — the engine removes only keys it set (provenance via
            # engine_keys) and only on/off flags matching the bucket, so a
            # human manual pin is never touched and served config is unchanged.
            await self._reconcile_engine_keys(clients)
            await self._reconcile_prune_defaults(clients)
            await self._reconcile_displaced(clients)
            # JIT 802.1X accounts for clients now on a 1X cell with an
            # account location (after every placement pass above settled).
            await self._reconcile_dot1x(now)

            # Save the ledger and log any actions.
            await asyncio.to_thread(self._save_ledger)
            if any(actions.values()):
                logger.info("SimQuotaEngine reconcile: %s", actions)
            # Dongle-quarantine detection runs at the tail of each sweep (after
            # the ledger/overrides are settled). Synchronous analysis; sheds are
            # fired as background tasks. Populates _qt_telemetry for the relay.
            self._quarantine_sweep(now)
            # Publish an immutable end-of-sweep snapshot so the Engine-State view
            # (snapshot / quota_diagnostics / pool_counts / placement_warnings)
            # always reads mutually-consistent numbers from ONE completed sweep.
            # Reading the live self._ledger / _quota_diag mid-sweep — via an
            # unlocked endpoint call landing on a cooperative yield (and, worse,
            # pool_counts() re-loading the host-index caches the running sweep
            # depends on) — produced internally-impossible pairs like "4/7 with
            # 14 free-eligible" and "7/5 over max". Built here under the reconcile
            # lock in one synchronous (yield-free) block, so a reader sees only
            # the previous complete snapshot or this one — never a half-built one.
            self._published = {
                "ledger": {k: {"sim_id": e.get("sim_id"), "site": e.get("site"),
                               "clients": list((e.get("clients") or {}).keys())}
                           for k, e in self._ledger.items()},
                "diagnostics": [{"key": k, **v} for k, v in self._quota_diag.items()],
                "pool": self._compute_pool_counts(now),
                "placement_warnings": list(getattr(self, "_placement_warnings", []) or []),
            }
            # Diagnostic: with the cooperative yields above a large sweep no longer
            # BLOCKS the loop, but wall-clock can still grow with fleet size — log
            # it so an operator can correlate sweep cost with scale (and confirm the
            # sweep is no longer the source of a >5s keepalive stall).
            _swept = time.time() - now
            if _swept > 3.0:
                logger.info("SimQuotaEngine reconcile: swept %d quota(s) / %d client(s) "
                            "in %.1fs (cooperatively yielded — non-blocking)",
                            len(quotas), len(clients), _swept)
            return actions

    async def reset(self) -> Dict[str, Any]:
        """Full re-shuffle: clear the ledger and strip EVERY engine-set sim/site
        override, then reconcile from scratch. Human user-override pins survive
        (the engine only removes keys it recorded in engine_keys). Use to clear
        stale assignments after a config/model change — e.g. a client stuck in
        two quotas from an older engine build."""
        async with self._reconcile_lock:
            # Clear the ledger.
            clients = self._all_clients()
            self._ledger = {}
            # Also drop the stacking layer + rotation clock so the tail reverts
            # stacked sims too (they're in `claimed` only while _stacked holds
            # them) and the next reconcile re-shuffles from scratch.
            self._stacked = {}
            self._stack_rotation_ts = 0.0
            self._last_harvest = {}        # full re-shuffle → clear harvest cooldowns
            # Ledger now empty → _engine_sims_for() is empty for everyone, so
            # _reconcile_engine_keys treats every engine-set sim as an orphan and
            # removes it (reverting clients to their bucket defaults).
            await self._reconcile_engine_keys(clients)
            await self._reconcile_prune_defaults(clients)
            await self._reconcile_displaced(clients)
            await asyncio.to_thread(self._save_ledger)
            logger.info("SimQuotaEngine: ledger reset — re-shuffling from scratch")
        return await self.reconcile()

    # ── override hygiene (provenance + bucket re-prune) ──────────────────────
    @staticmethod
    def _apportion_by_capacity(total: int, hosts: List[str],
                               caps: Dict[str, int]) -> Dict[str, int]:
        """Largest-remainder split of ``total`` across ``hosts`` proportional to
        each host's capacity (even split when total capacity is 0). {host: share}."""
        # Nothing to split.
        total = max(0, int(total))
        if not hosts or total == 0:
            return {h: 0 for h in hosts}
        # Zero capacity: split evenly.
        cap_sum = sum(max(0, caps.get(h, 0)) for h in hosts)
        if cap_sum <= 0:
            base, rem = divmod(total, len(hosts))
            return {h: base + (1 if i < rem else 0) for i, h in enumerate(hosts)}
        # Proportional split, then hand out the remainder.
        raw = {h: total * max(0, caps.get(h, 0)) / cap_sum for h in hosts}
        floor = {h: int(raw[h]) for h in hosts}
        leftover = total - sum(floor.values())
        order = sorted(hosts, key=lambda h: raw[h] - floor[h], reverse=True)
        for i in range(max(0, leftover)):
            floor[order[i % len(order)]] += 1
        return floor

    async def _reconcile_device_quotas(self, device_quotas: List[Dict[str, Any]],
                                       clients: Dict[str, Any]) -> None:
        """Realize device-kind quotas (T3 IoT fleet).

        Groups enabled device quotas by site into a ``{device_id: count}`` target,
        finds the T3 hosts (``iot_capable``) serving each site, apportions each
        device's count across them proportional to capacity, and delivers the
        per-host composition as an ``iot_devices`` override (``id:count,id:count``)
        — consumed by the client's iot_sim.sh. A T3 host previously targeted but
        no longer is has its override cleared. Device quotas do NOT harvest normal
        clients (the T3 host generates the whole fleet itself). Best-effort.

        NOTE the ``iot_devices`` value is a CSV, not ``"on"``, so the engine-keys
        hygiene pass (which only reverts orphaned ``"on"`` flags) never strips it."""
        # site → {device_id: total count}
        by_site: Dict[str, Dict[str, int]] = {}
        for q in device_quotas:
            # Skip disabled or incomplete quotas.
            if not q.get("enabled"):
                continue
            site = str(q.get("site") or "").strip()
            did = str(q.get("device_id") or "").strip()
            cnt = int(q.get("count") or 0)
            if not site or not did or cnt <= 0:
                continue
            by_site.setdefault(site, {})[did] = by_site[site].get(did, 0) + cnt
        # T3 hosts grouped by effective site.
        t3_by_site: Dict[str, List[str]] = {}
        # Only IoT-capable hosts.
        for h, c in clients.items():
            if not c.get("iot_capable"):
                continue
            t3_by_site.setdefault(self._effective_site(h, c), []).append(h)
        # Compute the composition each targeted host should run.
        desired: Dict[str, str] = {}
        for site, comp in by_site.items():
            hosts = sorted(t3_by_site.get(site, []))
            if not hosts:
                logger.info("SimQuotaEngine: device quota for site %s has no T3 host "
                            "serving it — %d device profile(s) unplaced", site, len(comp))
                continue
            # Split each device count across the site's hosts by capacity.
            caps = {h: int((clients.get(h) or {}).get("iot_capacity") or 25) for h in hosts}
            per_host: Dict[str, Dict[str, int]] = {h: {} for h in hosts}
            for did, cnt in comp.items():
                for h, share in self._apportion_by_capacity(cnt, hosts, caps).items():
                    if share > 0:
                        per_host[h][did] = share
            # Build each host's "id:count" list.
            for h in hosts:
                if per_host[h]:
                    desired[h] = ",".join(f"{d}:{n}" for d, n in sorted(per_host[h].items()))
        # Deliver to targeted hosts; clear on hosts no longer targeted.
        prev = set(getattr(self, "_iot_hosts", set()))
        for h, comp_str in desired.items():
            await self._engine_set(h, {"iot_devices": comp_str})
        # Clear hosts no longer targeted.
        for h in prev - set(desired):
            await self._engine_remove(h, ["iot_devices"])
        # Remember the targeted hosts and log.
        self._iot_hosts = set(desired)
        if desired or prev:
            logger.info("SimQuotaEngine: device quotas → %d T3 host(s) staged (%s)",
                        len(desired), ", ".join(f"{h}=[{c}]" for h, c in sorted(desired.items())) or "none")

    async def _reconcile_engine_keys(self, clients: Dict[str, Any]) -> None:
        """Remove engine-set sim_id overrides the ledger no longer claims.

        Closes the missed-_release leak: if ``_release`` silently failed (a
        transient registry error) the ledger entry was dropped but the
        ``sim_id=on`` override it set lingered, so the client kept running a
        sim no quota was paying for. The engine removes ONLY sim_id keys it
        recorded in ``engine_keys`` that are STILL "on" AND no longer claimed
        by any ledger entry: a human manual pin is never in ``engine_keys``,
        and a human "off" (which made the quota loop drop the ledger entry at
        ``not _has_sim_on``) is left untouched — reverting it is the re-prune
        pass's job, and only when it matches the bucket. ``wsite`` is
        reconciled by ``_release``'s from_site revert, not here (a stale
        ``engine_keys`` wsite entry with no override is a no-op)."""
        # Need a registry that tracks provenance.
        reg = self._registry()
        if reg is None or not hasattr(reg, "remove_engine_keys"):
            return
        # Check each client's engine-set keys.
        for hostname, c in clients.items():
            eng = list((c.get("engine_keys") or []))
            if not eng:
                continue
            # Stacked sims are engine-set but live OUTSIDE the ledger, so union
            # them into `claimed` — else the tail would revert them as orphans
            # every sweep and stacking could never persist between rotations.
            claimed = self._engine_sims_for(hostname) | self._stacked.get(hostname, set())
            ov = c.get("overrides") or {}
            # Engine keys still "on" that nothing claims.
            orphans = [k for k in eng
                       if k != "wsite" and k not in claimed
                       and str(ov.get(k, "")).strip().lower() == "on"]
            # Remove them.
            if orphans:
                await reg.remove_engine_keys(hostname, orphans)
                logger.debug("SimQuotaEngine: removed orphan engine keys %s for %s",
                             orphans, hostname)

    async def _reconcile_displaced(self, clients: Dict[str, Any]) -> None:
        """Revert drone-displaced defaults once a client no longer runs any
        harvested sim. When harvest preempts a drone, ``_assign`` turned an
        exclusive bucket-default OFF (engine-owned "off") and recorded it in
        ``_displaced``; that suppression is only needed while the client is
        harvested. With no engine sim claim left, restore each displaced sim by
        DELETION (back to its bucket default) — done HERE, not by the re-prune
        pass (which only drops overrides that MATCH the bucket, whereas an
        off-over-a-bucket-on never matches) — and forget the record. A record for
        a client no longer in the registry is dropped without a revert."""
        # Nothing displaced.
        if not self._displaced:
            return
        # Check each displaced client.
        reg = self._registry()
        for hostname in list(self._displaced.keys()):
            sims = self._displaced.get(hostname) or set()
            # Drop records with no sims or a gone client.
            if not sims or hostname not in clients:
                self._displaced.pop(hostname, None)
                continue
            if self._engine_sims_for(hostname):
                continue                      # still harvested → keep the suppression
            # Restore the bucket defaults and forget the record.
            if reg is not None and hasattr(reg, "remove_engine_keys"):
                await self._engine_remove(hostname, sorted(sims))
            self._displaced.pop(hostname, None)

    async def _reconcile_prune_defaults(self, clients: Dict[str, Any]) -> None:
        """Re-prune every client's on/off overrides against the CURRENT bucket
        default. ``set_overrides`` prunes at write time; this catches flags
        that became no-ops because the bucket default changed LATER (a flag
        pinned "off" when the bucket was on is redundant once the bucket
        flips off, so the prune drops it and the override object stays a true
        diff over the bucket). Only removes overrides matching the bucket —
        served config is unchanged. Skips clients with no on/off flags."""
        # Need a registry that can prune.
        reg = self._registry()
        if reg is None or not hasattr(reg, "prune_against_bucket"):
            return
        # Re-prune clients that have on/off overrides.
        for hostname, c in clients.items():
            ov = c.get("overrides") or {}
            if not ov:
                continue
            if not any(str(v).strip().lower() in ("on", "off") for v in ov.values()):
                continue
            # Errors are logged and skipped.
            try:
                await reg.prune_against_bucket(hostname)
            except Exception as exc:  # noqa: BLE001 — hygiene pass must not kill the sweep
                logger.debug("SimQuotaEngine: re-prune failed for %s: %s",
                             hostname, exc)

    # ── loop ─────────────────────────────────────────────────────────────────
    def start(self) -> None:
        """Start the periodic reconcile loop if it is not already running."""
        # Already running.
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._loop_task = asyncio.create_task(self._loop(), name="sim-quota-engine")

    def stop(self) -> None:
        """Stop the periodic reconcile loop."""
        # Cancel the task if there is one.
        if self._loop_task is not None:
            self._loop_task.cancel()
            self._loop_task = None

    async def _loop(self) -> None:
        """Reconcile forever, every RECONCILE_INTERVAL_S seconds."""
        # Run a sweep; cancellation stops the loop, other errors are logged.
        while True:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a sweep must not kill the loop
                logger.warning("SimQuotaEngine sweep failed: %s", exc)
            # Wait for the next sweep.
            await asyncio.sleep(RECONCILE_INTERVAL_S)

    def trigger(self) -> None:
        """Debounced best-effort reconcile (effective-quota push, sim-config change,
        or a sim client connecting/disconnecting). Trailing-edge: each call resets a
        short timer and the sweep runs once RECONCILE_DEBOUNCE_S after the LAST
        trigger — so a burst of client WS churn coalesces into ONE reconcile instead
        of a storm of full sweeps (which pegged the loop + thrashed assign/release).
        The 60s periodic loop is the backstop if a burst never quiets."""
        # Need a running event loop.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop yet — the periodic loop will catch it
        # Cancel any pending sweep and schedule a new one.
        t = getattr(self, "_debounce_task", None)
        if t is not None and not t.done():
            t.cancel()   # reset the timer — coalesce this burst into the pending sweep
        self._debounce_task = loop.create_task(
            self._debounced_reconcile(), name="sim-quota-reconcile-debounced")

    async def _debounced_reconcile(self) -> None:
        """Wait out the debounce window, then reconcile once."""
        # A newer trigger cancels this one.
        try:
            await asyncio.sleep(RECONCILE_DEBOUNCE_S)
        except asyncio.CancelledError:
            return  # superseded by a newer trigger within the debounce window
        # Run the sweep; errors are logged.
        try:
            await self.reconcile()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a sweep must not kill the trigger path
            logger.warning("SimQuotaEngine debounced reconcile failed: %s", e)

    # ── introspection (for the Chunk 4 quota-state view) ─────────────────────
    def snapshot(self) -> Dict[str, Any]:
        """Return the ledger view (quota key to sim, site and clients), hiding ignored hosts."""
        # Serve the immutable end-of-sweep snapshot (see reconcile's publish
        # block) so the ledger view is always consistent with the diagnostics /
        # pool the same call returns. Pre-first-sweep, fall back to the live
        # persisted ledger. Hide ignored hostnames at read time (the next
        # reconcile also drops them from the ledger proper).
        ignored = self._ignored_hostnames()
        # Use the published ledger if there is one.
        pub = getattr(self, "_published", None)
        led = pub.get("ledger") if pub else None
        if led is None:
            led = {k: {"sim_id": e.get("sim_id"), "site": e.get("site"),
                       "clients": list((e.get("clients") or {}).keys())}
                   for k, e in self._ledger.items()}
        # Hide ignored hostnames.
        return {
            key: {"sim_id": e.get("sim_id"), "site": e.get("site"),
                  "clients": [h for h in (e.get("clients") or [])
                              if str(h).strip().lower() not in ignored]}
            for key, e in led.items()
        }

    def quota_diagnostics(self) -> List[Dict[str, Any]]:
        """Per-quota candidate breakdown from the last sweep (see _quota_diag):
        target/producing + eligible-free + not-harvestable + blocked-reason
        counts. Powers the Config → Engine State 'why underfilled' view so an
        opaque '0/N underfilled' names WHICH clients are blocked and by what.
        Served from the published end-of-sweep snapshot so it stays consistent
        with snapshot()/pool_counts(). Empty until the first sweep runs."""
        # Use the published snapshot if there is one.
        pub = getattr(self, "_published", None)
        if pub is not None:
            return list(pub.get("diagnostics") or [])
        # Else the live diagnostics.
        diag = getattr(self, "_quota_diag", None) or {}
        return [{"key": k, **v} for k, v in diag.items()]

    def placement_warnings(self) -> List[Dict[str, Any]]:
        """SSID cells that couldn't reach their hold-N floor last sweep (pool too
        small). Consumed by the Quota State view (published snapshot)."""
        # Use the published snapshot if there is one.
        pub = getattr(self, "_published", None)
        if pub is not None:
            return list(pub.get("placement_warnings") or [])
        return list(getattr(self, "_placement_warnings", []) or [])

    def _compute_pool_counts(self, now: float) -> Dict[str, Any]:
        """One O(n) pass over the registry using the CURRENT host-index caches
        (no refresh — the caller owns cache vintage). Total online, per-physical-
        site counts, and the tenant-pool (assignable-anywhere) count."""
        # Count each harvestable client.
        out = {"online": 0, "by_site": {}, "tenant_pool": 0}
        for h, c in self._all_clients().items():
            if not self._is_harvestable(c, now):
                continue
            out["online"] += 1
            # Tenant-pool clients, else by physical site.
            if self._is_tenant_pool_client(h):
                out["tenant_pool"] += 1
            else:
                s = self._physical_site_of(h)
                if s:
                    out["by_site"][s] = out["by_site"].get(s, 0) + 1
        return out

    def pool_counts(self) -> Dict[str, Any]:
        """The harvestable-pool count from the published end-of-sweep snapshot so
        it's consistent with snapshot()/quota_diagnostics(). Pre-first-sweep,
        compute live — but NEVER refresh the shared host index while a sweep holds
        the reconcile lock, since that would clobber the caches the running sweep
        depends on and desync its fill vs diagnostic passes (the root cause of the
        impossible '4/7 with 14 free' pairs)."""
        # Use the published snapshot if there is one.
        pub = getattr(self, "_published", None)
        if pub and pub.get("pool") is not None:
            return dict(pub["pool"])
        # Else compute live, refreshing the index only when no sweep is running.
        if not self._reconcile_lock.locked():
            self._refresh_host_index()
        return self._compute_pool_counts(time.time())