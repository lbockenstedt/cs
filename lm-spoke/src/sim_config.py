"""Simulation configuration model — the single resolver authority.

The cs spoke resolves a client's effective simulation profile the same way
regardless of who asks: the local ``SimulationEngine``, the ``/api/config``
mgmt route, and the ``CS_GET_SIMULATION_STATE`` LM-spoke command all call
:func:`resolve_profile`. One resolver, three callers.

Resolution order (last wins), mirroring ``configs/README.md``::

    [simulation] globals      (simulation.conf)
          ↓
    [address] / [server]      (simulation.conf — network targets + server URL)
          ↓
    [sX] bucket profile       (s0–s9, chosen by ``zlib.crc32(hostname) % 10``)
          ↓
    [username] override       (user-overrides.conf — may also pin ``simulation_id``)

The shipped ``clients/linux/simulation.sh`` only reads ``simulation.conf`` (it cannot
load a second INI without resetting section state), so the server bakes
per-username overrides into the file it serves via ``/api/config``. This Python
resolver loads both files directly — the canonical behaviour the webui-local hub used.
"""

# Allow modern type-hint syntax without evaluating annotations at import time.
from __future__ import annotations

# Parses the INI-style simulation.conf files.
import configparser
# Deep copies protect the cached parsers from callers that change them.
import copy
# In-memory text buffer for rendering INI text.
import io
# Standard-library logging.
import logging
# Path-like type for file arguments.
import os
# Regular expression for bucket names (s0-s9).
import re
# crc32 picks a hostname's bucket.
import zlib
# Filesystem path handling.
from pathlib import Path
# Type hints only.
from typing import Any, Dict, Optional, Tuple

from sim_quota import SIM_META

# Logger for config-loading messages.
logger = logging.getLogger("CSConfig")

# Keys that may appear in [simulation]/[sX]/[username]. Used only to validate
# ``simulation_id`` pin values and to keep the override surface explicit.
# The per-client sim ON/OFF toggles (the flags the ambient random pool rotates).
# Used by effective_client_fields to let a rotating client's REPORTED flags win
# over its home-bucket profile for the Clients view.
_SIM_TOGGLE_KEYS = tuple(SIM_META) + ("kill_switch",)

# Every setting name a simulation profile may contain.
SIM_FLAG_KEYS = tuple(SIM_META) + (
    "kill_switch", "rapid_update", "sim_load", "github_repo", "repo_location",
    "site_based_ssid", "iperf_bw", "allow_offline",
    "web_server", "server_url",
    "wsite", "ssid", "ssidpw", "ssid_auth", "sim_phy",
    "l1", "smb_address", "ping_address", "iperf_server", "mac_auth_fail_mac",
    "dns_bad_ip_1", "dns_bad_ip_2", "dns_bad_ip_3",
    "dns_bad_record_1", "dns_bad_record_2", "dns_bad_record_3",
    "central_check", "mutter_cpu_limit",
)

# Matches a bucket section name such as "s3".
_SLOT_RE = re.compile(r"^s[0-9]$")


def _new_parser() -> configparser.ConfigParser:
    """A case-preserving ConfigParser (keys stay as-written)."""
    # Standard parser, but keep key names exactly as written.
    p = configparser.ConfigParser()
    p.optionxform = str  # preserve key case (sections are already case-sensitive)
    return p


def load_ini(path: os.PathLike | str) -> configparser.ConfigParser:
    """Parse an INI file, preserving key case. Missing file → empty parser."""
    # Read the file (a missing file simply yields an empty parser).
    p = _new_parser()
    p.read(str(path), encoding="utf-8")
    return p


def merge_override(parser: configparser.ConfigParser, path: os.PathLike | str) -> None:
    """Merge a hub-managed override ``.conf`` on top of an already-parsed parser.

    Ports the legacy webui-spoke ``_merge_ini_override`` (server.py:675).
    Every key/section in the override file wins over the base file. Missing
    file → no-op. Parse failures log a warning and skip (never raise) so a
    malformed hub override can't take down the engine's per-iteration reload.

    The override files (``hub-sim-overrides.conf`` / ``hub-user-overrides.conf``)
    are written by the spoke's ``CS_CONFIG_UPDATE`` handler from the
    ``sim_conf_override`` / ``user_conf_override`` INI text the LM hub pushes.
    Without this merge they were dead files — only ``[simulation] sim_phy``
    was ever read (command_queue.usb_config_payload). Merging here makes the
    hub-managed override path effective in the engine resolver, the
    ``/api/config`` client route, and ``CS_GET_CONFIG`` readback.
    """
    # Missing override file: nothing to merge.
    p = Path(path)
    if not p.exists():
        return
    # Parse the override file and copy every section and key into the base parser.
    try:
        ov = _new_parser()
        ov.read_string(p.read_text(encoding="utf-8"))
        for section in ov.sections():
            if not parser.has_section(section):
                parser.add_section(section)
            for key, value in ov.items(section):
                parser.set(section, key, value)
    # A broken override file is logged and skipped.
    except Exception as exc:  # noqa: BLE001 — best-effort; never break reload
        logger.warning("Could not apply hub override %s: %s", p, exc)


def serialize_ini(parser: configparser.ConfigParser) -> str:
    """Render a parser back to INI text (round-trips ``load_ini`` output)."""
    # Write the parser into a string buffer and return its text.
    buf = io.StringIO()
    parser.write(buf)
    return buf.getvalue()


def sections_dict(parser: configparser.ConfigParser) -> Dict[str, Dict[str, str]]:
    """``{section: {key: value}}`` view of a parser. Shared by every consumer
    that needs simulation.conf as nested JSON rather than a ConfigParser
    object — client_api.py's ``/api/config/parsed`` and local_ui_routes.py's
    ``/config/simulation-conf-parsed`` both call this instead of each
    re-implementing the same three-line conversion."""
    return {s: dict(parser.items(s)) for s in parser.sections()}


# mtime-keyed cache for load_configs. Keyed by (str(config_dir), mtime-tuple of
# the 4 input files). The cached pair holds the CANONICAL merged parsers; callers
# that mutate the returned object (/api/config merges user_conf into sim_conf
# then render_ini_for_client bakes per-client [sX] overrides) get a deepcopy so
# the cache can't be corrupted across requests. Bounded: only the latest mtime
# tuple per config_dir is retained.
_LOAD_CACHE: Dict[Tuple[str, Tuple[Tuple[int, int, int], ...]],
                  Tuple[configparser.ConfigParser, configparser.ConfigParser]] = {}


def _mtime_ns(path: Path) -> Tuple[int, int, int]:
    """Best-effort change signature ``(mtime_ns, size, inode)``; zeros if the
    path is absent/unreadable. mtime alone is not enough: Linux stamps it from
    a coarse clock, so two writes inside one tick share an mtime and the cache
    would keep serving the first file's contents."""
    # Read the file's change signature.
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    # Missing or unreadable file.
    except OSError:
        return (0, 0, 0)


def configs_cache_key(config_dir: os.PathLike | str
                      ) -> Tuple[str, Tuple[Tuple[int, int, int], ...]]:
    """The mtime-tuple cache key for *config_dir* — the same key
    :func:`load_configs` uses internally. Exposed so callers layering their own
    derived caches on top (client_api's /api/config render cache) can key them
    to the exact generation of the underlying config files. Cheap: one ``stat``
    per file."""
    # One signature per input file, plus the directory path.
    d = Path(config_dir)
    return (str(d), (_mtime_ns(d / "simulation.conf"),
                     _mtime_ns(d / "user-overrides.conf"),
                     _mtime_ns(d / "hub-sim-overrides.conf"),
                     _mtime_ns(d / "hub-user-overrides.conf"),
                     _mtime_ns(d / "hub-config-source")))


def load_configs(config_dir: os.PathLike | str) -> Tuple[configparser.ConfigParser, configparser.ConfigParser]:
    """Load ``(simulation.conf, user-overrides.conf)`` from *config_dir*.

    ``user-overrides.conf`` is optional — an empty parser is returned if absent.

    Hub-managed overrides (``hub-sim-overrides.conf`` / ``hub-user-overrides.conf``,
    written by ``CS_CONFIG_UPDATE``) are merged on top so the hub-pushed config
    takes effect everywhere this loader is used: the engine's per-iteration
    ``resolve_profile``, the ``/api/config`` client route, and ``CS_GET_CONFIG``.
    Mirrors the legacy webui-spoke, which merged the override before serving.

    The 4-file read+parse is mtime-cached. ``load_configs`` runs on the cs spoke's
    SINGLE shared event loop (the engine calls it every iteration ~5 s, and
    ``/api/config`` calls it per client fetch); under disk contention the 6+
    synchronous ``stat``/``open``/``read``/``close`` syscalls per call stalled
    the loop long enough to trip the hub's "Request Timeout after 5.0 s". The
    cache collapses a repeated load to one ``stat`` per file (inode-cached) and a
    deepcopy (pure CPU, no I/O). Callers mutate the returned parsers, so hits
    return deep copies of the canonical merged pair; a miss returns the fresh
    objects and caches independent copies.
    """
    # Paths of all input files, then the cache key built from their signatures.
    d = Path(config_dir)
    sim_path = d / "simulation.conf"
    user_path = d / "user-overrides.conf"
    hsim_path = d / "hub-sim-overrides.conf"
    huser_path = d / "hub-user-overrides.conf"
    src_path = d / "hub-config-source"
    key = configs_cache_key(d)
    # Cache hit: return deep copies so the cached pair stays untouched.
    cached = _LOAD_CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached[0]), copy.deepcopy(cached[1])

    # Source of Truth: 'hub' = the hub override files ARE the whole config (the
    # repo base is ignored, so a repo pull can never revert hub edits); 'github'
    # (default) = repo base with the hub override merged on top. In hub mode we
    # fall back to the repo base only until the hub file is first written (the
    # seed gap), so the config is never empty.
    # Read the configured source of truth (github if unset).
    try:
        source = src_path.read_text(encoding="utf-8").strip().lower()
    except Exception:  # noqa: BLE001
        source = "github"
    # Hub mode: use the hub files, falling back to the repo files until they exist.
    if source == "hub":
        sim_conf = load_ini(hsim_path) if hsim_path.exists() else load_ini(sim_path)
        user_conf = (load_ini(huser_path) if huser_path.exists()
                     else (load_ini(user_path) if user_path.exists() else _new_parser()))
    # GitHub mode: repo files with the hub overrides merged on top.
    else:
        sim_conf = load_ini(sim_path)
        user_conf = load_ini(user_path) if user_path.exists() else _new_parser()
        merge_override(sim_conf, hsim_path)
        merge_override(user_conf, huser_path)
    # Cache independent copies so a caller mutating the returned objects can't
    # corrupt the canonical pair held here.
    _LOAD_CACHE[key] = (copy.deepcopy(sim_conf), copy.deepcopy(user_conf))
    # Bounded: drop stale keys for this dir (old mtime tuple after a write).
    for k in list(_LOAD_CACHE):
        if k[0] == key[0] and k != key:
            _LOAD_CACHE.pop(k, None)
    # Return the freshly loaded pair.
    return sim_conf, user_conf


def bucket_for(hostname: str) -> str:
    """Deterministic bucket ``s0``–``s9`` via ``zlib.crc32(hostname) % 10``."""
    # Hash the hostname and keep the last digit.
    return f"s{zlib.crc32(hostname.encode()) % 10}"


# Per-client overrides that hold a secret (the JIT 802.1X password the hub
# delivers). Served to the client by /api/config unmasked; masked everywhere an
# operator can see overrides (Clients view, Control Panel GET/SET replies).
# Placeholder shown instead of a secret value.
SECRET_OVERRIDE_KEYS = ("dot1x_password",)
SECRET_MASK = "********"


def mask_secret_overrides(overrides: Any) -> Dict[str, Any]:
    """Return a copy of ``overrides`` with secret values replaced by the mask."""
    # Copy the overrides (empty if not a dict).
    ov = dict(overrides or {}) if isinstance(overrides, dict) else {}
    # Replace each secret that has a value.
    for k in SECRET_OVERRIDE_KEYS:
        if ov.get(k):
            ov[k] = SECRET_MASK
    return ov


def strip_masked_secrets(overrides: Any) -> Dict[str, Any]:
    """Drop secret keys whose value is the mask — a UI round-tripping the
    masked overrides (Control Panel Apply) must not overwrite the real value."""
    # Copy the overrides (empty if not a dict).
    ov = dict(overrides or {}) if isinstance(overrides, dict) else {}
    # Remove secrets that still hold only the mask.
    for k in SECRET_OVERRIDE_KEYS:
        if ov.get(k) == SECRET_MASK:
            ov.pop(k, None)
    return ov


def username_for(hostname: str) -> str:
    """``hostname`` with the first ``-`` segment stripped (``jsmith-1`` → ``jsmith``).

    Falls back to the whole hostname when there is no ``-``.
    """
    # Strip the part after the first "-".
    return hostname.split("-", 1)[0] if "-" in hostname else hostname


def _section_keys(parser: configparser.ConfigParser, section: str) -> Dict[str, str]:
    """Return a section's keys as a dict, or {} if the section is missing."""
    # Missing section: nothing to return.
    if not parser.has_section(section):
        return {}
    return dict(parser.items(section))


def resolve_profile(
    hostname: str,
    sim_conf: configparser.ConfigParser,
    user_conf: Optional[configparser.ConfigParser] = None,
) -> Dict[str, object]:
    """Resolve the effective profile for *hostname*.

    Returns ``{"hostname", "username", "simulation_id", "profile": {...}}``.
    """
    # Use an empty override parser if none was given; derive username and bucket.
    user_conf = user_conf if user_conf is not None else _new_parser()
    username = username_for(hostname)
    simulation_id = bucket_for(hostname)

    # [username] may pin a specific bucket, overriding the hash.
    if user_conf.has_section(username):
        pinned = user_conf.get(username, "simulation_id", fallback="").strip()
        if _SLOT_RE.match(pinned):
            simulation_id = pinned

    # Overlay in precedence order: lowest → highest. Last write wins.
    profile: Dict[str, str] = {}
    profile.update(_section_keys(sim_conf, "simulation"))
    profile.update(_section_keys(sim_conf, "address"))
    profile.update(_section_keys(sim_conf, "server"))
    profile.update(_section_keys(sim_conf, simulation_id))  # bucket
    profile.update(_section_keys(user_conf, username))       # per-user override

    # Return the identity and the merged profile.
    return {
        "hostname": hostname,
        "username": username,
        "simulation_id": simulation_id,
        "profile": profile,
    }


def pure_bucket_profile(
    hostname: str,
    config_dir: os.PathLike | str,
) -> Dict[str, str]:
    """The ``simulation.conf`` bucket default for *hostname* WITHOUT the
    ``[username]`` overlay from ``user-overrides.conf``.

    Used by :meth:`ClientRegistry.set_overrides` to prune redundant per-client
    registry overrides: when an override's on/off value matches this pure
    bucket default, the override entry is DROPPED so the client falls back to
    the bucket (overrides stay a true diff over the bucket). The ``[username]``
    overlay is deliberately excluded — the WebUI mirrors each toggle into
    ``user-overrides.conf`` (best-effort sync for the Config/User-Overrides
    card), so including it would make the "bucket default" reflect the mirror's
    own prior writes and defeat the prune. Comparing against the pure
    ``simulation.conf`` bucket is the user's intent: "turn off → revert to the
    bucket default".
    """
    # Load the config and resolve with an empty user-override parser.
    sim_conf, _ = load_configs(config_dir)
    return resolve_profile(hostname, sim_conf, _new_parser())["profile"]


# The exact spellings a client may report as its certified USB media type. The
# legacy spelling "wired" is accepted and means Ethernet.
_USB_PHY_CANON = {
    "wired": "ethernet",
    "ethernet": "ethernet",
    "wireless": "wireless",
    "unknown": "unknown",
}


def usb_phy_from_config(reported_config: Any) -> Optional[str]:
    """Validated USB media hint from a client's reported ``config``.

    Returns ``None`` when no hint was reported: the config is absent, or its
    ``usb_sim_phy`` is absent or the empty string. Otherwise returns
    ``"ethernet"``, ``"wireless"`` or ``"unknown"``. Only the exact spellings
    ``wired``, ``ethernet``, ``wireless`` and ``unknown`` are accepted. Case or
    whitespace variants, non-strings (bool, number, list, dict) and a config
    that is not a mapping all fail closed to ``"unknown"``.

    The raw reported value is never logged, only its type name, so an unsafe
    payload cannot reach the logs.
    """
    if reported_config is None:
        return None
    if not isinstance(reported_config, dict):
        logger.warning("usb_sim_phy ignored: client config is %s, not a mapping; "
                       "failing closed to unknown", type(reported_config).__name__)
        return "unknown"
    raw = reported_config.get("usb_sim_phy")
    if "usb_sim_phy" not in reported_config or raw == "":
        return None
    if isinstance(raw, str) and raw in _USB_PHY_CANON:
        return _USB_PHY_CANON[raw]
    logger.warning("usb_sim_phy ignored: invalid %s hint; failing closed to unknown",
                   "string" if isinstance(raw, str) else type(raw).__name__)
    return "unknown"


def _apply_usb_hint(cfg: Dict[str, Any], hint: Optional[str]) -> None:
    """Make a validated USB hint the effective ``sim_phy`` and keep it as evidence.

    A ``None`` hint changes nothing, so legacy clients keep their profile value.
    """
    if hint is None:
        return
    cfg["sim_phy"] = hint
    cfg["usb_sim_phy"] = hint


def effective_client_fields(
    hostname: str,
    sim_conf: Optional[configparser.ConfigParser],
    user_conf: Optional[configparser.ConfigParser],
    reported_sim_id: str = "",
    reported_config: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str]]:
    """Server-resolved Sim-ID / Site / PHY for a client — the original hub's
    ``effective_config``.

    The bash client's status write omits ``wsite`` and ``sim_phy`` entirely and
    may report a stale ``simulation_id`` (old character-position hashing →
    letters like ``"sl"``). Resolve the authoritative bucket profile from the
    hostname so the Clients view always shows the correct ``s0``–``s9`` bucket +
    Site + PHY, regardless of what the (possibly un-updated) client reported.

    Returns ``(simulation_id, config)``. Falls back to the reported values on any
    resolve error or when ``sim_conf`` is None. Shared by both the hub-telemetry
    relay (``control_plane``) and the local dashboard (``local_ui_routes``) so
    the two Clients views never diverge."""
    # Start from the client's reported values.
    sim_id = reported_sim_id or ""
    # A certified USB media hint is validated once and applied last, after the
    # profile and sim-toggle resolution below. It applies even without sim_conf.
    usb_hint = usb_phy_from_config(reported_config)
    cfg = dict(reported_config) if isinstance(reported_config, dict) else {}
    # No config to resolve against: keep the reported values.
    if sim_conf is None:
        _apply_usb_hint(cfg, usb_hint)
        return sim_id, cfg
    # Resolve the profile from the hostname.
    try:
        resolved = resolve_profile(hostname, sim_conf, user_conf)
        sim_id = resolved.get("simulation_id") or sim_id
        prof = resolved.get("profile") or {}
        # Surface the FULL resolved profile (simulation+address+server+bucket+
        # [username] overlay), not just wsite/sim_phy — so the Clients view's
        # per-sim buttons reflect the bucket's default-on flags (s1 → ping_test/
        # www_traffic on, s2 → assoc_fail on). Without this a client with no
        # per-client override shipped a config with NO flags, so the UI showed
        # "no simulations" even though its bucket has sims on. The profile is the
        # authoritative default layer; the UI still applies the client's live
        # active_simulations + per-client registry overrides on top.
        if prof:
            cfg.update(prof)
            # A random-pool client rolls its OWN bucket locally each sweep, so its
            # home-bucket profile (prof) no longer reflects which sims it's
            # actually running. Let the client's REPORTED sim flags win back for
            # the sim toggles only — connectivity (wsite/ssid/phy) stays from the
            # profile (it's frozen and the client may under-report it). Only when
            # the client actually reported a value; else the profile default holds
            # (still fixes the "no simulations" case for clients that reported none).
            rc = reported_config or {}
            for flag in _SIM_TOGGLE_KEYS:
                v = rc.get(flag)
                if v not in (None, ""):
                    cfg[flag] = v
    # Any resolve error keeps the reported values.
    except Exception:  # noqa: BLE001 — degrade to reported values
        pass
    # Certified USB type wins over bucket, global and profile sim_phy.
    _apply_usb_hint(cfg, usb_hint)
    # Return the bucket and config.
    return sim_id, cfg


def flag_on(profile: Dict[str, str], key: str) -> bool:
    """Truthy helper: a flag is "on" iff its value lowercased == ``"on"``."""
    # Compare the trimmed, lowercased value with "on".
    return str(profile.get(key, "")).strip().lower() == "on"


def render_ini_for_client(
    sim_conf: configparser.ConfigParser,
    hostname: str,
    overrides: Optional[Dict[str, str]] = None,
) -> str:
    """Render ``simulation.conf`` text for a client, applying in-spoke overrides.

    The client re-derives its own bucket from ``crc32(hostname) % 10``, so the
    overrides are baked into that ``[sX]`` section as ``key=value`` replacements
    (matching the ``CLIENT_API.md`` contract). Values not present in the section
    are added; existing keys are overwritten.
    """
    # Bucket the client will pick for itself.
    sim_id = bucket_for(hostname)
    # Write each override into that bucket section (creating it if needed).
    if overrides:
        if not sim_conf.has_section(sim_id):
            sim_conf.add_section(sim_id)
        for k, v in overrides.items():
            sim_conf.set(sim_id, k, str(v))
    # Render the whole config as INI text.
    buf = io.StringIO()
    sim_conf.write(buf)
    return buf.getvalue()


def validate_ini_text(text: str) -> configparser.ConfigParser:
    """Parse *text* as INI, raising ``ValueError`` on a malformed file.

    Used by ``CS_UPDATE_CONFIG`` / ``PUT /api/config/...`` so a bad edit is
    rejected before it overwrites the canon.
    """
    # Parse the text; a parse error becomes a ValueError.
    p = _new_parser()
    try:
        p.read_string(text)
    except configparser.Error as exc:
        raise ValueError(f"Invalid INI: {exc}") from exc
    return p