#!/usr/bin/env bash
# ============================================================================ #
# GENERATED-COPY NOTICE — canonical source: clients/lib/common.sh              #
# clients/linux/common.sh is a byte-identical generated copy (the client       #
# deploy paths only ship flat per-platform files, so the lib cannot be served  #
# directly). Edit clients/lib/common.sh, then re-sync:                         #
#           cp clients/lib/common.sh clients/linux/common.sh                   #
# Verify:   cmp clients/lib/common.sh clients/linux/common.sh                  #
# ============================================================================ #
# common.sh — shared helpers for the linux sim client scripts.
#
# Deployed flat to /usr/local/scripts/common.sh: the API scripts list
# (/api/scripts/list), the GitHub linux/*.sh sync, the SMB share and
# install.sh's `cp *.sh` all ship every top-level .sh in clients/linux/, so it
# always travels with the scripts that source it. Source AFTER ini-parser.sh
# (apply_override reads the parsed config via get_value).
#
# Every helper here replaces copies that had drifted between simulation.sh,
# dashboard.sh and startup.sh — edit HERE (clients/lib/), not per-script.
version=0.02

# ── script version reporting ─────────────────────────────────────────────────
# So an operator can tell FOR SURE which script + which deployment is running.
# The deployed VERSION file (/usr/local/scripts/VERSION) is CI-maintained and
# can't drift, so it anchors each script's hand-bumped ``version=``.
#   sim_version_banner <name> <version>  → one startup line for a single script
#   sim_versions_report                  → a table of every deployed script's
#                                          version (startup.sh prints it at boot)
_sim_deploy_version() {
  local v; v=$(< /usr/local/scripts/VERSION 2>/dev/null)
  [[ -n "$v" ]] && printf '%s' "$v" || printf '?'
}
sim_version_banner() {
  echo "[${1:-script} v${2:-?} · deploy $(_sim_deploy_version)] running" \
    | tee -a /usr/local/scripts/sim.log 2>/dev/null
}
sim_versions_report() {
  echo "=== client script versions (deploy $(_sim_deploy_version)) ===" \
    | tee -a /usr/local/scripts/sim.log 2>/dev/null
  local f v
  for f in /usr/local/scripts/*.sh; do
    v=$(grep -m1 -oE '^version=[^[:space:]]*' "$f" 2>/dev/null | cut -d= -f2)
    printf '  %-22s v%s\n' "$(basename "$f")" "${v:-—}" \
      | tee -a /usr/local/scripts/sim.log 2>/dev/null
  done
}

# ── username ────────────────────────────────────────────────────────────────
# Sets $username from $HOSTNAME: the prefix before the first '-' (the whole
# hostname when there is no dash). Pure bash — replaces the
# `echo $HOSTNAME | cut -d "-" -f 1` pipeline every script forked.
derive_username() {
  username="${HOSTNAME%%-*}"
}

# ── s0-s9 bucket ────────────────────────────────────────────────────────────
# Sets $bucket (0-9) via zlib.crc32(hostname) % 10 — MUST stay identical to
# sim_config.bucket_for() on the spoke. The python3 fork happens ONCE per boot
# and is cached in /tmp keyed by hostname; simulation.sh, dashboard.sh and
# startup.sh each used to fork python3 for the same constant on every refresh.
_BUCKET_CACHE="/tmp/client-sim-bucket.cache"
derive_bucket() {
  bucket=""
  local cached_host="" cached_bucket=""
  if [[ -r "$_BUCKET_CACHE" ]]; then
    read -r cached_host cached_bucket < "$_BUCKET_CACHE" 2>/dev/null || true
    if [[ "$cached_host" == "$HOSTNAME" && "$cached_bucket" =~ ^[0-9]$ ]]; then
      bucket="$cached_bucket"
      return 0
    fi
  fi
  bucket=$(python3 -c "import zlib; print(zlib.crc32('${HOSTNAME}'.encode()) % 10)")
  if [[ "$bucket" =~ ^[0-9]$ ]]; then
    # startup.sh sources this as ROOT at boot and populates the cache (root:644),
    # so a later sim-user write on a miss would fail. GROUP the redirect (a bare
    # `> file 2>/dev/null` does NOT suppress a redirection-open failure) and
    # chmod 0666 so any tier can rewrite it.
    { printf '%s %s\n' "$HOSTNAME" "$bucket" > "$_BUCKET_CACHE"; } 2>/dev/null || true
    chmod 0666 "$_BUCKET_CACHE" 2>/dev/null || true
  fi
}

# ── adapter detection ───────────────────────────────────────────────────────
# Sets $wladapter / $eadapter. Unified SUPERSET patterns — startup.sh's wired
# pattern included `ens` while simulation.sh's didn't; the superset wins.
# `enx*` (USB-Ethernet/wired-dongle MAC-keyed naming) is included so a T2
# wired dongle isn't missed the way it was before this fix.
# NetworkManager device types that are never a radio or a wired port (virtual
# bridges/bonds/tunnels, cellular modems, other non-network devices). A name that
# looks like wl*/en*/eth* must not turn these into wireless or wired.
_NM_OTHER_TYPES=" bridge bond team vlan vxlan veth tun tap dummy loopback macvlan ipvlan gsm cdma wwan wimax infiniband bluetooth olpc-mesh wifi-p2p generic ovs-bridge ovs-interface ovs-port vrf "

# Classify interface $1 as wireless | wired | other. The NAME is only a last
# resort, so enx*/eth* radios and non-wl* wifi are classified by their facts:
#   1. a sysfs wireless/ or phy80211/ dir          -> wireless (any name)
#   2. NetworkManager GENERAL.TYPE                  -> wifi/802-11-wireless = wireless,
#      ethernet/802-3-ethernet = wired, a recognized virtual/cellular type = other
#   3. sysfs present (no useful NM answer)          -> device + type 1 = wired, else other
#   4. sysfs absent and NM unavailable/unrecognized -> name fallback: wl* wireless,
#      en*/eth* wired, anything else other
# A "@peer" suffix (veth pairs) is stripped. Root is ${_CS_SYS_CLASS_NET:-/sys/class/net}
# (overridable so tests can use a synthetic tree).
_adapter_media_type() {
  local name="${1%%@*}" sys nm
  sys="${_CS_SYS_CLASS_NET:-/sys/class/net}/$name"
  if [[ -e "$sys/wireless" || -e "$sys/phy80211" ]]; then echo wireless; return 0; fi
  nm=$(nmcli -g GENERAL.TYPE device show "$name" 2>/dev/null | head -1)
  case "$nm" in
    wifi|802-11-wireless) echo wireless; return 0 ;;
    ethernet|802-3-ethernet) echo wired; return 0 ;;
  esac
  if [[ -n "$nm" && "$_NM_OTHER_TYPES" == *" $nm "* ]]; then echo other; return 0; fi
  if [[ -d "$sys" ]]; then
    if [[ -e "$sys/device" && "$(cat "$sys/type" 2>/dev/null)" == 1 ]]; then echo wired; else echo other; fi
    return 0
  fi
  case "$name" in
    wl*) echo wireless ;;
    en*|eth*) echo wired ;;
    *) echo other ;;
  esac
}

# Interface names from `ip -br link`, loopback skipped and "@peer" stripped, one
# per line in ip's order. The selectors take the FIRST match, so the pick is
# deterministic.
_adapter_names() {
  ip -br link 2>/dev/null | awk '$1 != "lo" { sub(/@.*/, "", $1); print $1 }'
}

# True when interface $1 has a 169.253/169.254 link-local (APIPA) address, i.e. a
# management NIC with no DHCP lease. Only the wired selector skips these; the
# inventory still lists them.
_adapter_apipa() {
  ip -4 -o addr show dev "$1" 2>/dev/null | grep -q 'inet 169\.25[34]\.'
}

# Sets $wladapter to the first wireless interface (see _adapter_media_type), or "".
detect_wlan_adapter() {
  local n
  wladapter=""
  while read -r n; do
    if [[ "$(_adapter_media_type "$n")" == wireless ]]; then wladapter="$n"; return 0; fi
  done < <(_adapter_names)
}

# Sets $eadapter to the first wired interface that is not a management APIPA NIC, or "".
detect_eth_adapter() {
  local n
  eadapter=""
  while read -r n; do
    [[ "$(_adapter_media_type "$n")" == wired ]] || continue
    _adapter_apipa "$n" && continue
    eadapter="$n"; return 0
  done < <(_adapter_names)
}

# Presence-only transport check for the current sim_phy: true when the matching
# physical interface exists (wireless -> detect_wlan_adapter, ethernet ->
# detect_eth_adapter). No carrier, DHCP, gateway, route or enabled-state tests.
# wladapter/eadapter are local so the selectors never change the caller's globals.
# Any other sim_phy (unknown, invalid, empty) is unavailable.
sim_transport_available() {
  local wladapter="" eadapter=""
  case "${sim_phy:-}" in
    wireless) detect_wlan_adapter; [[ -n "$wladapter" ]] ;;
    ethernet) detect_eth_adapter; [[ -n "$eadapter" ]] ;;
    *) return 1 ;;
  esac
}

# Standard sim scripts this client launches from run_simulation (Linux). Basenames
# only: launch, single-instance checks and stop all match the exact full path
# <dir>/<name>, never a substring. client_offline and the T3/iot, update and agent scripts are not standard
# sims and are never matched.
STANDARD_SIM_SCRIPTS="dns_fail.sh dns_latency.sh dhcp_fail.sh collab.sh iperf.sh download.sh ping_test.sh www_traffic.sh www_discover.sh rogue_dns.sh rogue_dns_burst.sh"

# Directory the standard sim scripts run from. Overridable so tests can use a tree.
_standard_sim_dir() { printf '%s' "${_CS_SCRIPTS_DIR:-/usr/local/scripts}"; }

# Publish a digest-pinned worker without ever replacing a snapshot another scheduler uses.
_burst_prepare_snapshot() {
  python3 - "$1" "$2" "$3" <<'PY'
import hashlib, os, re, sys, tempfile

source, root, digest = sys.argv[1:]
if not re.fullmatch(r"[0-9a-f]{64}", digest):
    sys.exit("invalid burst worker digest")
directory = os.path.join(root, digest)
target = os.path.join(directory, "rogue_dns_burst.sh")
os.makedirs(directory, exist_ok=True)
if not os.path.exists(target):
    with open(source, "rb") as f:
        content = f.read()
    if hashlib.sha256(content).hexdigest() != digest:
        sys.exit("burst worker digest mismatch")
    fd, temporary = tempfile.mkstemp(prefix=".worker-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)
with open(target, "rb") as f:
    if hashlib.sha256(f.read()).hexdigest() != digest:
        sys.exit("burst snapshot digest mismatch")
print(target)
PY
}

# Read one kernel identity record: parent, session, start ticks and process state.
# The final ") " closes comm even when a process name contains spaces or ")".
_proc_stat() {
  local pid="$1" stat tail
  local -a fields
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  { stat=$(<"${_CS_PROC_ROOT:-/proc}/$pid/stat"); } 2>/dev/null || return 1
  [[ "${stat%% *}" == "$pid" && "$stat" == *") "* ]] || return 1
  tail="${stat##*) }"
  read -r -a fields <<< "$tail"
  [[ ${#fields[@]} -ge 20 ]] || return 1
  [[ "${fields[1]}" =~ ^[0-9]+$ && "${fields[3]}" =~ ^[0-9]+$ && "${fields[19]}" =~ ^[0-9]+$ ]] || return 1
  printf '%s %s %s %s\n' "${fields[1]}" "${fields[3]}" "${fields[19]}" "${fields[0]}"
}

# Stable process records: "pid ppid sid start_ticks state args". Bracket cmdline
# with stat reads so a recycled PID cannot acquire its predecessor's arguments.
_proc_snapshot() {
  local root="${_CS_PROC_ROOT:-/proc}" strict="${1:-0}" entry pid before after args
  local parent session started state next_parent next_session next_start next_state
  [[ -d "$root" && -r "$root" && -x "$root" ]] || return 1
  for entry in "$root"/[0-9]*; do
    pid="${entry##*/}"
    before=$(_proc_stat "$pid") || { [[ "$strict" == 1 && -d "$entry" ]] && return 1; continue; }
    { args=$(tr '\000\r\n' '   ' < "$entry/cmdline"); } 2>/dev/null || { [[ "$strict" == 1 && -d "$entry" ]] && return 1; continue; }
    after=$(_proc_stat "$pid") || { [[ "$strict" == 1 && -d "$entry" ]] && return 1; continue; }
    read -r parent session started state <<< "$before"
    read -r next_parent next_session next_start next_state <<< "$after"
    [[ "$started" == "$next_start" ]] || { [[ "$strict" == 1 ]] && return 1; continue; }
    printf '%s %s %s %s %s %s\n' "$pid" "$next_parent" "$next_session" "$started" "$next_state" "$args"
  done
}

# Separate capability keeps a new scheduler fail-closed with an older library.
_proc_snapshot_strict() { _proc_snapshot 1; }

# Print the PIDs of standard sim workers from the snapshot on stdin: a process whose
# command line is exactly "bash <dir>/<name>" (optionally followed by arguments).
# $2 limits the match to one basename; empty means every allowlisted script.
_standard_sim_roots() {
  awk -v dir="$1" -v only="${2:-}" -v allow="$STANDARD_SIM_SCRIPTS" '
    function simname(name, parts, count) {
      count = split(name, parts, "/")
      if (count == 3 && parts[1] == ".burst-snapshots" && length(parts[2]) == 64 &&
          parts[2] !~ /[^0-9a-f]/ && parts[3] == "rogue_dns_burst.sh") return parts[3]
      return name
    }
    BEGIN {
      n = split(allow, names, " ")
      for (i = 1; i <= n; i++) want[names[i]] = 1
      if (only != "") { delete want; want[only] = 1 }
      prefix = "bash " dir "/"
    }
    {
      args = ""
      for (i = 6; i <= NF; i++) args = args (i > 6 ? " " : "") $i
      if (index(args, prefix) != 1) next
      name = substr(args, length(prefix) + 1)
      sub(/ .*/, "", name)
      if (simname(name) in want) print $1
    }'
}

# Print pid:start-tick identities to stop from ONE snapshot on stdin: each root,
# its descendants (this includes a worker that moved to its own process group, as
# GNU timeout does), and the members of a session the ROOT ITSELF leads (a worker that
# setsid started, with its tee child). A session is expanded only when sid[root]==root;
# a legacy worker that merely sits in another session (the orchestrator's, or any
# other) gets its descendants stopped and nothing else, so unrelated peers in that
# session survive. Never this shell or its ancestors.
_standard_sim_closure() {
  awk -v dir="$1" -v self="$$" -v allow="$STANDARD_SIM_SCRIPTS" '
    function simname(name, parts, count) {
      count = split(name, parts, "/")
      if (count == 3 && parts[1] == ".burst-snapshots" && length(parts[2]) == 64 &&
          parts[2] !~ /[^0-9a-f]/ && parts[3] == "rogue_dns_burst.sh") return parts[3]
      return name
    }
    BEGIN {
      n = split(allow, names, " ")
      for (i = 1; i <= n; i++) want[names[i]] = 1
      prefix = "bash " dir "/"
    }
    {
      pid = $1; par[pid] = $2; sid[pid] = $3; started[pid] = $4
      args = ""
      for (i = 6; i <= NF; i++) args = args (i > 6 ? " " : "") $i
      kids[$2] = kids[$2] " " pid
      if (index(args, prefix) == 1) {
        name = substr(args, length(prefix) + 1); sub(/ .*/, "", name)
        if (simname(name) in want) root[pid] = 1
      }
    }
    END {
      # Protect this shell and its ancestors.
      p = self
      while (p in par && !(p in prot) && p + 0 > 1) { prot[p] = 1; p = par[p] }
      # A root that leads its own session owns that session.
      for (r in root) if (sid[r] == r && !(r in prot)) sess[r] = 1
      for (q in par) if ((sid[q] in sess) && !(q in prot)) member[q] = 1
      # Breadth-first closure over children, from roots and session members.
      for (q in root) queue[++qn] = q
      for (q in member) queue[++qn] = q
      for (i = 1; i <= qn; i++) {
        q = queue[i]
        if (q in seen || (q in prot)) continue
        seen[q] = 1
        m = split(kids[q], ks, " ")
        for (j = 1; j <= m; j++) if (!(ks[j] in seen)) queue[++qn] = ks[j]
      }
      for (q in seen) print q ":" started[q]
    }'
}

# True only while this PID still names the captured live kernel process.
_pid_is() {
  local record parent session started state
  record=$(_proc_stat "$1") || return 1
  read -r parent session started state <<< "$record"
  [[ "$started" == "$2" && "$state" != Z && "$state" != X ]]
}

# Print captured pid:start-tick identities that still exist, excluding reused PIDs.
_alive_pids() {
  local identity
  for identity in "$@"; do
    _pid_is "${identity%%:*}" "${identity#*:}" || continue
    printf '%s ' "$identity"
  done
}

# Revalidate immediately before each signal, never signalling a recycled identity.
# Like the Windows creation-time guard, this is a check, not an atomic pidfd send.
_signal_sim_pids() {
  local sig="$1" identity pid
  shift
  for identity in "$@"; do
    pid="${identity%%:*}"
    if _pid_is "$pid" "${identity#*:}"; then
      kill "$sig" "$pid" 2>/dev/null || echo "standard sims: $sig failed for $pid" >&2
    fi
  done
}

# True when a standard sim for basename $1 is running from the exact script path.
standard_sim_running() {
  local snap
  if ! snap=$(_proc_snapshot); then
    echo "standard sims: cannot read the process table; skipping launch" >&2
    return 0
  fi
  [[ -n "$(printf '%s\n' "$snap" | _standard_sim_roots "$(_standard_sim_dir)" "$1")" ]]
}

# Stop every standard sim worker and its closure, for a not-ready transport or a
# lost adapter. Sends TERM, waits a few seconds, then KILL, and verifies. Supervised workers
# are also stopped through their supervisor (TERM forwards TERM to the worker and to every
# orphan it adopted, USR2 forwards KILL) and count as stopped only once it wrote done, so a
# descendant that left the worker's session or was re-parented is still covered. Returns 1
# and logs when a process survives or a supervised launch has not finished (or is held), so
# the caller can surface it. It never touches apt_update/client_offline (waited for), T3/iot,
# updates, the agent or any other path.
stop_standard_sims() {
  local dir snap pids alive i limit=3
  dir=$(_standard_sim_dir)
  snap=$(_proc_snapshot) || { echo "standard sims: cannot read the process table" | tee -a "${LOG_FILE:-/dev/null}"; return 1; }
  pids=$(printf '%s\n' "$snap" | _standard_sim_closure "$dir")
  _marker_scan
  if [[ -z "$pids" ]] && ! _markers_match "$_MARKER_LIVE" "std burst"; then return 0; fi
  # A burst worker restores DHCP in its EXIT trap: give it time before any KILL.
  if [[ -n "$(printf '%s\n' "$snap" | _standard_sim_roots "$dir" rogue_dns_burst.sh)" ]] \
     || _markers_match "pending running" burst; then
    limit=${_burst_stop_grace:-60}
  fi
  echo "stopping standard sim workers: ${pids:-(supervised only)}" | tee -a "${LOG_FILE:-/dev/null}"
  # Bounded TERM wait, then KILL the survivors, then verify once more.
  _signal_sim_pids -TERM $pids
  for ((i = 0; i < limit; i++)); do
    _signal_marker_supers -TERM "std burst"
    alive=$(_alive_pids $pids)
    _marker_scan
    [[ -z "$alive" ]] && ! _markers_match "pending running" "std burst" && break
    sleep 1
  done
  if [[ -n "$alive" ]] || _markers_match "pending running" "std burst"; then
    _signal_sim_pids -KILL $alive
    _signal_marker_supers -USR2 "std burst"
    for ((i = 0; i < 10; i++)); do
      sleep 0.5
      alive=$(_alive_pids $pids)
      _marker_scan
      [[ -z "$alive" ]] && ! _markers_match "pending running" "std burst" && break
    done
  fi
  if [[ -n "$alive" ]]; then
    echo "standard sims still running after SIGKILL: $alive" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  if _markers_match "$_MARKER_LIVE" "std burst"; then
    echo "standard sims: a supervised worker has not reported all its processes finished (or is held)" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  return 0
}

# --- rogue_dns_burst update/launch exclusion ------------------------------------------
# One cross-process lock ($dir/.scripts.lock) serialises: scheduler arm/reserve/launch,
# restore-marker reclaim, and every updater copy phase. It is an flock on fd 9 (python,
# so no util-linux dependency); every child started while it is held must use 9>&-.
# Limits (not provable here): an updater or scheduler from before this protocol cannot
# take the lock; an in-flight NetworkManager/D-Bus request is not cancelled by process or
# session emptiness, so nothing below relies on that proof.
_cs_lock_file() { printf '%s/.scripts.lock' "$(_standard_sim_dir)"; }
_CS_LOCK_DEPTH=0
# Open lock file $1 on fd 9 and take its flock within $2 seconds: 0 = held, 1 = busy (timed
# out), 2 = unusable (cannot create/open, a symlink or non-regular file, the fd is not the
# inode at the path, or flock itself errors). The lock is shared across accounts (the root
# agent runs update.sh; the scheduler runs as the sim user), so it is created once at 0644
# regardless of umask (O_EXCL: concurrent creators all end up on one inode) and opened for
# append when writable, read-only otherwise (a local-filesystem flock needs no write access).
# An existing lock is never replaced, unlinked or chmodded.
# TWIN: update.sh _burst_gate_lock_take has the identical body; change both.
_cs_lock_take() {
  local lock=$1 rc
  [[ -L $lock ]] && return 2
  if [[ ! -e $lock ]]; then
    python3 - "$lock" <<'PY' || return 2
import os, sys
os.umask(0o022)
try:
    os.close(os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644))
except FileExistsError:
    pass  # another process created it first; use that inode
except OSError:
    sys.exit(1)
PY
  fi
  if [[ -w $lock ]]; then
    { exec 9>>"$lock"; } 2>/dev/null || return 2
  else
    { exec 9<"$lock"; } 2>/dev/null || return 2
  fi
  python3 - "$lock" "${2:-30}" <<'PY'
import fcntl, os, stat, sys, time
path, end = sys.argv[1], time.time() + float(sys.argv[2])
def same():
    try:
        fd, at = os.fstat(9), os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(fd.st_mode) and (fd.st_dev, fd.st_ino) == (at.st_dev, at.st_ino)
if not same():
    sys.exit(2)
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.time() >= end:
            sys.exit(1)
        time.sleep(0.1)
    except OSError:
        sys.exit(2)
sys.exit(0 if same() else 2)  # the path must still name the inode now locked
PY
  rc=$?
  (( rc == 0 )) || { exec 9>&-; } 2>/dev/null
  return $rc
}
# Acquire (re-entrant in this shell) within $1 seconds. Returns 1 on any failure.
_cs_lock_acquire() {
  if (( _CS_LOCK_DEPTH > 0 )); then _CS_LOCK_DEPTH=$((_CS_LOCK_DEPTH + 1)); return 0; fi
  _cs_lock_take "$(_cs_lock_file)" "${1:-30}" || return 1
  _CS_LOCK_DEPTH=1
}
_cs_lock_release() {
  (( _CS_LOCK_DEPTH > 0 )) || return 0
  _CS_LOCK_DEPTH=$((_CS_LOCK_DEPTH - 1))
  (( _CS_LOCK_DEPTH == 0 )) && { exec 9>&-; } 2>/dev/null
  return 0
}

# Kernel boot identity; empty when unreadable.
_boot_id() { { tr -d '[:space:]' < "${_CS_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"; } 2>/dev/null; }

# Print none, dhcp, static or invalid for a sim state file (strict JSON, same rule as the workers).
_sim_state_phase() {
 [[ -e "$1" ]] || { echo none; return; }
 python3 - "$1" 2>/dev/null <<'PY' || echo invalid
import json, sys
try:
    with open(sys.argv[1]) as f:
        s = json.load(f)
    ok = isinstance(s, dict) and s.get('phase') in ('dhcp', 'static') and type(s.get('start')) is int and s['start'] >= 0
except (OSError, ValueError, RecursionError):
    ok = False
print(s['phase'] if ok else 'invalid')
PY
}

# update.pending: a deferred script replacement. While it exists no new burst arms.
_update_pending_file() { printf '%s/update.pending' "$(_standard_sim_dir)"; }
_update_pending_held() { [[ -e "$(_update_pending_file)" || -L "$(_update_pending_file)" ]]; }
_update_pending_set() { { date +%s > "$(_update_pending_file)"; } 2>/dev/null; }
_update_pending_clear() { rm -f "$(_update_pending_file)" 2>/dev/null; ! _update_pending_held; }

# 0 = scripts may be replaced now (caller holds the lock). Anything else defers the copy:
# a burst not in a verified DHCP-and-idle state, a reservation, a restore marker, a live
# burst worker (legacy or v2), an unreadable process table, or a burst/restore/check launch
# marker not yet done (held or unreadable included; a marker of unknown kind counts). A held
# standard/apt/offline launch does not defer the copy (scripts are replaced by new inodes).
_burst_update_gate() {
  local dir
  dir=$(_standard_sim_dir)
  [[ -e "$dir/rogue_dns_burst.launch" || -e "$dir/rogue_restore.intent" ]] && return 1
  case "$(_sim_state_phase "$dir/rogue_dns_burst.state")" in none|dhcp) ;; *) return 1 ;; esac
  standard_sim_running rogue_dns_burst.sh && return 1
  # A burst, restore or check launch still in flight, or any held/unreadable marker.
  declare -F _marker_scan >/dev/null || return 1
  _marker_scan
  _markers_match "$_MARKER_LIVE" "burst restore check" && return 1
  return 0
}

# 0 when a process that may run pre-protocol update/scheduler code exists, or when that
# cannot be excluded. Hosts are bash/sh running update.sh, startup.sh or simulation.sh
# (this shell excluded: it is the only process executing the code it sourced, and an
# exec into new code discards the old image). A host started at or before the installed
# update.sh mtime (+2s) is treated as possibly old. Conservative: it may also match an
# exec'd-into-new-code peer; that only delays arming.
_updater_hosts_maybe_legacy() {
  local root="${_CS_PROC_ROOT:-/proc}" snap btime clk mtime pid ppid sid ticks state args started
  local -a w
  snap=$(_proc_snapshot_strict) && [[ -n "$snap" ]] || return 0
  btime=$(awk '$1=="btime"{print $2}' "$root/stat" 2>/dev/null)
  [[ "$btime" =~ ^[0-9]+$ ]] || return 0
  clk=$(getconf CLK_TCK 2>/dev/null)
  [[ "$clk" =~ ^[1-9][0-9]*$ ]] || return 0
  mtime=$(python3 -c 'import os,sys;print(int(os.stat(sys.argv[1]).st_mtime))' "$(_standard_sim_dir)/update.sh" 2>/dev/null) || return 0
  [[ "$mtime" =~ ^[0-9]+$ ]] || return 0
  while read -r pid ppid sid ticks state args; do
    [[ "$pid" == "$$" ]] && continue
    read -r -a w <<< "$args"
    case "${w[0]##*/}" in bash|sh|dash) ;; *) continue ;; esac
    case "${w[1]##*/}" in update.sh|startup.sh|simulation.sh) ;; *) continue ;; esac
    started=$(( btime + ticks / clk ))
    (( started <= mtime + 2 )) && return 0
  done <<< "$snap"
  return 1
}

# --- launch markers and the launch supervisor -----------------------------------------
# Every asynchronous launch that may change the network (standard workers, apt_update,
# client_offline, the armed burst, restore-only and the readiness check) runs under
# cs_supervise.py, a child subreaper that reaps the command AND every descendant that
# outlives its parent, whatever session or process group it moved to. Every launch, and
# every inline network section of a scheduler, has a marker file $dir/.launch.XXXXXX shared
# by all schedulers on the host (0644: other accounts read it, only its owner appends).
#   v2 BOOT OWNER KIND NAME  header, created and fsynced under the scripts lock before anything
#                            starts. KIND is std, nonstd (apt/offline), burst, restore, check
#                            or inline. OWNER is the scheduler's pid:start-ticks.
#   spawn PID:TICKS          the launcher: the supervisor process it started
#   super PID                the supervisor: it is a subreaper and starts the command now
#   noreaper REASON          the supervisor: no subreaper, so nothing was started
#   child PID                the supervisor: the command's pid
#   done RC                  the supervisor: the command and every descendant are reaped
#                            (inline: the scheduler finished the section). RC is only the
#                            command's status; it never means the network was restored.
#   abandoned                a restarted scheduler found its own section still open
# _marker_resolve FILE prints "STATE KIND NAME ID": done | stale (an earlier boot) | empty |
# pending (being started) | running (its supervisor or section owner is alive; ID is what to
# signal) | hold | unknown. hold = the launch ended without "done" (supervisor or scheduler
# killed or crashed, so descendants may live on outside any proof), or a noreaper, damaged
# or legacy (.handoff.*) marker. unknown = unreadable. Only done, stale and empty markers are
# deleted, and only under the scripts lock. hold and unknown are reported as network_hold
# and block arming; a reboot (new boot id) releases them. Nothing here proves that a request
# already handed to NetworkManager/systemd over D-Bus is finished.
_launch_ledger=()                 # previous in-memory API, kept empty for older callers
_spawned_pid=""                   # the command's pid of the last launch (empty: not yet known)
_spawned_marker=""                # its marker file
_spawned_super=""                 # its supervisor's pid:start-ticks
_MARKER_LIVE="pending running hold unknown"
_marker_kinds=" std nonstd burst restore check inline "
# Print pid:start-tick of a live process.
_pid_identity() {
  local record parent session started state
  record=$(_proc_stat "$1") || return 1
  read -r parent session started state <<< "$record"
  printf '%s:%s' "$1" "$started"
}
# live | dead | unknown for an identity "pid:ticks" ("pid:?" = ticks unreadable). A process
# that exists but cannot be read, or an unreadable process table, is unknown, never dead.
_identity_state() {
  local pid="${1%%:*}" ticks="${1#*:}" record parent session started state root="${_CS_PROC_ROOT:-/proc}"
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || { echo unknown; return; }
  if [[ "$ticks" != "?" ]] && _pid_is "$pid" "$ticks"; then echo live; return; fi
  if record=$(_proc_stat "$pid"); then
    read -r parent session started state <<< "$record"
    if [[ "$state" == Z || "$state" == X ]]; then echo dead
    elif [[ "$ticks" == "?" ]]; then echo unknown
    elif [[ "$started" == "$ticks" ]]; then echo live
    else echo dead; fi
    return
  fi
  [[ -e "$root/$pid" ]] && { echo unknown; return; }
  [[ -d "$root" && -r "$root" && -x "$root" ]] || { echo unknown; return; }
  echo dead
}
_cs_supervisor() { printf '%s' "${_CS_SUPERVISOR:-$(_standard_sim_dir)/cs_supervise.py}"; }
_marker_resolve_once() {
  local f=$1 k a b c d boot="" owner="" kind="" name="" spawn="" sup="" rc="" bad=0 nr=0 ab=0 hdr=0
  local now id st legacy=0 idre='^[1-9][0-9]*:([0-9]+|\?)$' pidre='^[1-9][0-9]*$'
  [[ -f $f && ! -L $f && -r $f ]] || { echo "unknown ? ? ?"; return; }
  [[ ${f##*/} == .handoff.* ]] && legacy=1
  [[ -s $f ]] || { echo "empty ? ? ?"; return; }
  { while read -r k a b c d; do
      case $k in
        v2) hdr=$((hdr + 1)); boot=$a; owner=$b; kind=$c; name=$d ;;
        launch) if (( legacy )); then boot=$a; else bad=1; fi ;;
        spawn) if [[ -z $spawn && $a =~ $idre ]]; then spawn=$a; else bad=1; fi ;;
        super) if [[ -z $sup && $a =~ $pidre ]]; then sup=$a; else bad=1; fi ;;
        child) [[ $a =~ $pidre ]] || bad=1 ;;
        done) if [[ -z $rc && $a =~ ^[0-9]+$ ]]; then rc=$a; else bad=1; fi ;;
        noreaper) nr=1 ;;
        abandoned) ab=1 ;;
        *) (( legacy )) || bad=1 ;;
      esac
    done < "$f"; } 2>/dev/null || { echo "unknown ? ? ?"; return; }
  now=$(_boot_id)
  # A marker of an earlier boot names nothing alive: a reboot ends every process of that boot.
  if [[ -n $boot && $boot != unknown && -n $now && $boot != "$now" ]] && (( legacy || hdr == 1 )); then
    echo "stale ${kind:-?} ${name:-?} ?"; return
  fi
  (( legacy )) && { echo "hold ? legacy ?"; return; }
  if (( hdr != 1 )) || [[ -z $boot || ! $owner =~ $idre || $_marker_kinds != *" $kind "* || ! $name =~ ^[A-Za-z0-9_.-]+$ ]]; then
    echo "hold ? damaged ?"; return
  fi
  (( bad || nr || ab )) && { echo "hold $kind $name ?"; return; }
  [[ -n $rc ]] && { echo "done $kind $name ?"; return; }
  if [[ $kind == inline ]]; then
    id=$owner; st=$(_identity_state "$id")
    case $st in live) echo "running $kind $name $id" ;; dead) echo "hold $kind $name ?" ;; *) echo "unknown $kind $name ?" ;; esac
    return
  fi
  if [[ -n $sup ]]; then
    if [[ -n $spawn ]]; then
      [[ ${spawn%%:*} == "$sup" ]] || { echo "hold $kind $name ?"; return; }
      id=$spawn
    else
      id="$sup:?"
    fi
    st=$(_identity_state "$id")
    case $st in live) echo "running $kind $name $id" ;; dead) echo "hold $kind $name ?" ;; *) echo "unknown $kind $name $id" ;; esac
    return
  fi
  if [[ -n $spawn ]]; then
    st=$(_identity_state "$spawn")
    case $st in live) echo "pending $kind $name $spawn" ;; dead) echo "hold $kind $name ?" ;; *) echo "unknown $kind $name $spawn" ;; esac
    return
  fi
  # Header only: a live owner is starting it; a dead one may have started something unrecorded.
  [[ $(_identity_state "$owner") == live ]] && { echo "pending $kind $name ?"; return; }
  echo "hold $kind $name ?"
}
# A supervisor writes "done" and then exits: a hold seen after its exit is re-read once, so a
# done written between the first read and the liveness check is not mistaken for a hold.
_marker_resolve() {
  local r
  r=$(_marker_resolve_once "$1")
  [[ $r == hold* ]] && r=$(_marker_resolve_once "$1")
  printf '%s\n' "$r"
}
# Fill _marker_view with "STATE KIND NAME ID FILE" for every marker that is not deleted. Under
# the scripts lock, done, stale and empty markers are deleted (a done restore marker only once
# the restore intent no longer names it). An unlistable directory is one unknown entry.
_marker_view=()
_marker_scan() {
  local dir f r st kind view=() intent=""
  dir=$(_standard_sim_dir)
  _marker_view=()
  if [[ -e $dir && ! ( -d $dir && -r $dir && -x $dir ) ]]; then _marker_view=("unknown ? ? ? $dir"); return 0; fi
  [[ -d $dir ]] || return 0
  if (( _CS_LOCK_DEPTH > 0 )) && [[ -e $dir/rogue_restore.intent ]]; then
    intent=$({ sed -n 's/^marker=//p' "$dir/rogue_restore.intent"; } 2>/dev/null | tail -1)
    [[ -n $intent ]] || intent="(unreadable)"
  fi
  for f in "$dir"/.launch.* "$dir"/.handoff.*; do
    [[ -e $f || -L $f ]] || continue
    r=$(_marker_resolve "$f"); st=${r%% *}; kind=${r#* }; kind=${kind%% *}
    if (( _CS_LOCK_DEPTH > 0 )) && { [[ $st == stale || $st == empty ]] \
         || { [[ $st == done ]] && [[ $kind != restore || ( -z $intent || ( $intent != "$f" && $intent != "(unreadable)" ) ) ]]; }; }; then
      rm -f "$f" 2>/dev/null
      [[ -e $f || -L $f ]] && view+=("unknown ? ? ? $f")
      continue
    fi
    view+=("$r $f")
  done
  _marker_view=("${view[@]}")
}
# 0 when the last scan holds an entry whose state is in $1 and kind in $2 ("all" = any kind;
# an entry of unknown kind matches every kind) and, when $3 is set, whose name is $3.
_markers_match() {
  local states=" $1 " kinds=" $2 " want=${3:-} v st kind nm rest
  for v in "${_marker_view[@]}"; do
    read -r st kind nm rest <<< "$v"
    [[ $states == *" $st "* ]] || continue
    [[ $kinds == " all " || $kind == '?' || $kinds == *" $kind "* ]] || continue
    [[ -z $want || $nm == '?' || $nm == "$want" ]] || continue
    return 0
  done
  return 1
}
# Print the files of held or unknown markers (one per line), from a fresh scan.
_launch_hold_files() {
  local v
  _marker_scan
  for v in "${_marker_view[@]}"; do
    case ${v%% *} in hold|unknown) printf '%s\n' "${v##* }" ;; esac
  done
}
_launch_hold_present() { [[ -n "$(_launch_hold_files)" ]]; }
# Tell the operator once a minute what is held and how it is released.
_launch_hold_log() {
  local files
  (( SECONDS - ${_launch_hold_logged:--999} >= 60 )) || return 0
  files=$(_launch_hold_files | tr '\n' ' ')
  [[ -n $files ]] || return 0
  _launch_hold_logged=$SECONDS
  echo "network_hold launch_hold: a supervised launch or network section ended without proof that all its processes finished, or its marker is unreadable or damaged ($files). The rogue_dns_burst stays unarmed. A reboot of this client releases it (markers carry the boot id); nothing is deleted automatically." | tee -a "${LOG_FILE:-/dev/null}"
}
# Print the exit status recorded in a done marker; nothing (status 1) when it is not done.
_marker_done_rc() {
  local r
  r=$(_marker_resolve "$1")
  [[ ${r%% *} == done ]] || return 1
  awk '$1 == "done" && $2 ~ /^[0-9]+$/ { print $2; exit }' "$1" 2>/dev/null
}
# Create a marker (caller holds the scripts lock): exclusive, 0644, header fsynced with its
# directory. Prints the path; fails, removing what it made, when any step fails.
_marker_create() {
  local kind=$1 name=$2 owner boot
  owner=$(_pid_identity "$$") || owner="$$:?"
  boot=$(_boot_id); [[ -n $boot ]] || boot=unknown
  python3 - "$(_standard_sim_dir)" "v2 $boot $owner $kind $name" <<'PY'
import os, secrets, sys
d, header = sys.argv[1], sys.argv[2]
for _ in range(20):
    path = os.path.join(d, ".launch." + secrets.token_hex(6))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        break
    except FileExistsError:
        continue
else:
    sys.exit(1)
try:
    os.fchmod(fd, 0o644)
    data = (header + "\n").encode()
    if os.write(fd, data) != len(data):
        raise OSError("short write")
    os.fsync(fd)
    os.close(fd)
    fd = -1
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except BaseException:
    if fd >= 0:
        os.close(fd)
    try:
        os.unlink(path)
    except OSError:
        pass
    raise
print(path)
PY
}
# _supervised_launch KIND NAME log|inherit [--never-signal] -- CMD...  (caller holds the lock)
# Creates the marker, starts the supervisor in the background and records it. Returns 0 once
# started; the marker then holds every scheduler until the supervisor writes done. Returns 1
# when nothing was started. Waits up to ~2.5s for the command's pid (_spawned_pid); a slower
# start is still fully held by its marker.
_supervised_launch() {
  local kind=$1 name=$2 outmode=$3 dir sup marker pid ident i line
  shift 3
  local -a flags=()
  while [[ $# -gt 0 && $1 != -- ]]; do flags+=("$1"); shift; done
  [[ ${1:-} == -- ]] && shift
  _spawned_pid=""; _spawned_marker=""; _spawned_super=""
  dir=$(_standard_sim_dir)
  sup=$(_cs_supervisor)
  if [[ ! -r $sup ]]; then
    echo "launch $name: supervisor $sup is missing; not started" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  _marker_scan
  marker=$(_marker_create "$kind" "$name" 2>> "$dir/sim.log") || {
    echo "launch $name: cannot create its launch marker; not started" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  }
  _spawned_marker=$marker
  if [[ $outmode == log ]]; then
    python3 "$sup" "$marker" "${flags[@]}" -- "$@" >> "$dir/sim.log" 2>&1 9>&- &
  else
    python3 "$sup" "$marker" "${flags[@]}" -- "$@" 9>&- &
  fi
  pid=$!
  ident=$(_pid_identity "$pid") || ident="$pid:?"
  _spawned_super=$ident
  { printf 'spawn %s\n' "$ident" >> "$marker"; } 2>/dev/null \
    || echo "launch $name: cannot record its supervisor in $marker; it stays held" | tee -a "${LOG_FILE:-/dev/null}"
  for ((i = 0; i < 25; i++)); do
    line=$(awk '$1 == "child" { print $2; exit } $1 == "noreaper" || $1 == "done" { print "-"; exit }' "$marker" 2>/dev/null)
    [[ -n $line ]] && break
    sleep 0.1
  done
  [[ $line =~ ^[1-9][0-9]*$ ]] && _spawned_pid=$line
  return 0
}
# Signal the supervisors of running markers of kinds $2 (from the last scan). TERM makes a
# supervisor forward TERM to its children, USR2 forwards KILL; it keeps reaping either way.
_signal_marker_supers() {
  local sig=$1 kinds=" $2 " v st kind nm id rest
  for v in "${_marker_view[@]}"; do
    read -r st kind nm id rest <<< "$v"
    [[ $st == running && $kinds == *" $kind "* && $id != *'?'* ]] || continue
    _signal_sim_pids "$sig" "$id"
  done
}
# --- previous ledger API, now answered from the shared markers ---
_ledger_is_nonstandard() { [[ "$1" == apt_update.sh || "$1" == client_offline.sh ]]; }
_ledger_live() {
  local v
  _marker_scan
  for v in "${_marker_view[@]}"; do
    case ${v%% *} in done|stale|empty) ;; *) printf '%s\n' "$v" ;; esac
  done
  return 0
}
# 0 when an apt_update.sh / client_offline.sh may be running (a marker, an unknown marker, or
# the process table), or the table cannot be read. These are waited for, never killed.
_nonstandard_launch_live() {
  local dir snap pid ppid sid ticks state args
  dir=$(_standard_sim_dir)
  _marker_scan
  _markers_match "$_MARKER_LIVE" nonstd && return 0
  snap=$(_proc_snapshot_strict) && [[ -n "$snap" ]] || return 0
  while read -r pid ppid sid ticks state args; do
    case "$args" in "bash $dir/apt_update.sh"*|"bash $dir/client_offline.sh"*) return 0 ;; esac
  done <<< "$snap"
  return 1
}
# _spawn_tracked NAME setsid|plain log|inherit CMD...: start a sim under the supervisor (it is
# the session leader, so the session argument is no longer used). apt_update.sh is never
# signalled; apt_update/client_offline are waited for, never stopped, by arming.
_spawn_tracked() {
  local name=$1 outmode=$3 kind=std
  shift 3
  local -a flags=()
  _ledger_is_nonstandard "$name" && kind=nonstd
  [[ $name == apt_update.sh ]] && flags=(--never-signal)
  _supervised_launch "$kind" "$name" "$outmode" "${flags[@]}" -- "$@"
}
# 0 once no standard or burst launch is still being started (each has a supervisor that a
# stop can signal); 1 after ~3s, or at once for a held or unknown one.
_ledger_standard_settle() {
  local i
  for ((i = 0; i < 30; i++)); do
    _marker_scan
    _markers_match "hold unknown" "std burst" && return 1
    _markers_match pending "std burst" || return 0
    sleep 0.1
  done
  return 1
}
# 0 when every standard launch has finished with all its processes (done).
_ledger_standard_gone() {
  _marker_scan
  ! _markers_match "$_MARKER_LIVE" "std burst"
}
# --- inline network sections -------------------------------------------------------------
# A scheduler's own link/NM work (connect, reconnect, adapter up/down, NM reload) runs between
# _net_section_begin and _net_section_end. Begin takes the scripts lock, re-checks the burst
# guard and writes an inline marker before releasing it, so it is atomic against another
# scheduler's arming (which holds the same lock and refuses while the marker is open). Its
# background nmcli children are tracked by pid and start time (_wait_child). A config reload
# (USR1) does not wait for one: the wait returns at once, the child stays tracked and the
# section stays open, and _net_may_act holds every further network action of this scheduler
# until the child is proved gone; reload, status and the kill switch go on meanwhile. Cleanup
# a held action could not do is queued (_net_defer) and run by _net_section_end inside the
# still-open section. An open section is closed at the next begin, before arming and at each
# loop pass, and only when all its children are proved gone AND its queued cleanup has run;
# one left open by a scheduler that died (or re-exec'd inside it) is held until a reboot.
# Launches that can change the link (apt_update, client_offline, ordinary rogue_dns, a
# rogue_dns restore) check _net_launch_conflict under the same lock, so no scheduler starts
# one beside another scheduler's open, held or unknown section (or client_offline window);
# a begin waits for the same set. A held or unknown one (its owner died; its nmcli or sudo
# child may still run) therefore stops all new network work, sections included, and arming,
# until a reboot (network_hold); status, config reload, the kill switch and non-network sims
# go on.
_net_section_open=""
# 0 when network work must not start: the scheduler's guard when loaded, else (startup.sh)
# the burst's files and markers, conservatively.
_net_guard_held() {
  local dir
  if declare -F rogue_dns_burst_guard_active >/dev/null; then rogue_dns_burst_guard_active; return; fi
  dir=$(_standard_sim_dir)
  [[ -e $dir/rogue_restore.intent || -e $dir/rogue_dns_burst.launch ]] && return 0
  case "$(_sim_state_phase "$dir/rogue_dns_burst.state")" in none|dhcp) ;; *) return 0 ;; esac
  case "$(_sim_state_phase "$dir/rogue_dns.state")" in none|dhcp) ;; *) return 0 ;; esac
  _marker_scan
  _markers_match "$_MARKER_LIVE" "burst restore check" && return 0
  standard_sim_running rogue_dns_burst.sh && return 0
  return 1
}
# _wait_child's status for "reload requested; the child still runs and stays tracked".
_NET_DEFERRED=200
# Cleanup a held action could not do: "function argument" pairs, run by _net_section_end
# before the section may close (so arming cannot overtake it).
_net_deferred=()
# 0 when this scheduler may start network work now ($1 names it for the log). No while a
# reload is pending (the loop is on its way to re-read the config, so nothing new starts and
# the section falls through promptly), and no while a child of the open section that a
# reload stopped waiting for is still running or of unknown state.
_net_may_act() {
  local left
  if [[ "${_sim_reload:-0}" == 1 ]]; then
    echo "network: reload pending; ${1:-network work} skipped" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  (( ${#_net_section_pids[@]} )) || return 0
  if left=$(_net_section_drained); then
    _net_section_pids=()
    return 0
  fi
  echo "network: nmcli pid ${left%%:*} from an interrupted operation is still running; ${1:-network work} held" | tee -a "${LOG_FILE:-/dev/null}"
  return 1
}
# The reload check of _net_may_act alone, for polling loops (no log line per poll).
_net_reload_pending() { [[ "${_sim_reload:-0}" == 1 ]]; }
_net_defer() {
  local i
  for ((i = 0; i < ${#_net_deferred[@]}; i += 2)); do
    [[ ${_net_deferred[i]} == "$1" && ${_net_deferred[i+1]} == "${2-}" ]] && return 0
  done
  _net_deferred+=("$1" "${2-}")
  echo "network: $1 ${2-} deferred until its section can close" | tee -a "${LOG_FILE:-/dev/null}"
}
# Run queued cleanup inside the open section; an entry that fails or is held again stays queued.
_net_run_deferred() {
  local i keep=()
  (( ${#_net_deferred[@]} )) || return 0
  for ((i = 0; i < ${#_net_deferred[@]}; i += 2)); do
    if ! "${_net_deferred[i]}" "${_net_deferred[i+1]}"; then
      keep+=("${_net_deferred[i]}" "${_net_deferred[i+1]}")
    fi
  done
  _net_deferred=("${keep[@]}")
}
# 0 (with a log line naming $2) when, in the last scan, another network section (any
# scheduler; this one's own open section is excluded, its children are _net_may_act's job) or
# a client_offline window is in one of the states $1, or an entry is unreadable. Called under
# the scripts lock, so the check and the work that follows are atomic against a section begin
# or a launch of another scheduler.
_net_conflict() {
  local states=" $1 " v st kind nm id f
  _marker_scan
  for v in "${_marker_view[@]}"; do
    read -r st kind nm id f <<< "$v"
    [[ $states == *" $st "* ]] || continue
    [[ -n $_net_section_open && $f == "$_net_section_open" ]] && continue
    case $kind in
      inline|'?') ;;
      nonstd) [[ $nm == client_offline.sh || $nm == '?' ]] || continue ;;
      *) continue ;;
    esac
    echo "network: ${2:-network work} waits: ${kind} ${nm} is ${st} ($f)" | tee -a "${LOG_FILE:-/dev/null}"
    [[ $st == hold || $st == unknown ]] && declare -F _launch_hold_log >/dev/null && _launch_hold_log
    return 0
  done
  return 1
}
# A section begin or a launch that can change the link (apt_update, client_offline, ordinary
# rogue_dns, a rogue_dns restore) waits for every such section or window, a held or unknown
# one included (until its reboot).
_net_launch_conflict() { _net_conflict "$_MARKER_LIVE" "$1"; }
_net_section_begin() {
  local reuse=0
  if ! _net_section_end; then
    # The section stays open: a child of it still runs, or its queued cleanup has not run. Only
    # the second case (and no reload pending) goes on, inside the same open section, so the
    # cleanup is retried at its end and the network is still managed meanwhile.
    if _net_reload_pending || { [[ -n $_net_section_open ]] && ! _net_section_drained >/dev/null; }; then
      echo "network section $1: the previous section's network process is still running; skipped this pass" | tee -a "${LOG_FILE:-/dev/null}"
      return 1
    fi
    [[ -n $_net_section_open ]] && reuse=1
  fi
  if ! _cs_lock_acquire "${_launch_lock_secs:-2}"; then
    echo "network section $1: scripts lock busy (arming?); skipped this pass" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  if _net_guard_held; then _cs_lock_release; return 1; fi
  # Two schedulers' sections never overlap, and none begins in a client_offline window (the link
  # is down on purpose) or beside a held or unknown one: its owner died and its child may still
  # change the link, so no reconnect or recovery starts until a reboot (network_hold).
  if _net_launch_conflict "network section $1"; then
    _cs_lock_release
    return 1
  fi
  if (( reuse )); then
    _cs_lock_release
    echo "network section $1: continuing in $_net_section_open (queued cleanup pending)" | tee -a "${LOG_FILE:-/dev/null}"
    return 0
  fi
  if ! _net_section_open=$(_marker_create inline "$1" 2>/dev/null); then
    _net_section_open=""
    _cs_lock_release
    echo "network section $1: cannot write its marker; skipped" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  _cs_lock_release
  return 0
}
# Register a background network child (nmcli started with `&`) of THIS shell with the open
# section, by pid and start time. A child already gone (kill -0 fails: bash has reaped it, so
# the pid is not reused yet for us) needs no record; one that exists but cannot be read is
# recorded as unknown, which keeps the section open.
_net_section_pids=()
# Returns 0 only when the child was recorded.
_net_section_track() {
  local id
  [[ -n $_net_section_open ]] || return 1
  kill -0 "$1" 2>/dev/null || return 1
  id=$(_pid_identity "$1") || id="$1:?"
  _net_section_pids+=("$id")
}
# Forget a child once it has exited (its status was collected by wait).
_net_section_untrack() {
  local id keep=()
  for id in "${_net_section_pids[@]}"; do
    [[ ${id%%:*} == "$1" ]] || keep+=("$id")
  done
  _net_section_pids=("${keep[@]}")
}
# 0 when every child the section started is proved gone; else prints the first that is not.
_net_section_drained() {
  local id
  for id in "${_net_section_pids[@]}"; do
    [[ $(_identity_state "$id") == dead ]] || { printf '%s' "$id"; return 1; }
  done
  return 0
}
# Close the section only once its children are proved gone and its queued cleanup has run:
# done is appended then, never for an interrupted wait, a child that is still (or may be)
# running, or cleanup still queued. Until then the marker stays open, so this scheduler and
# every other one refuse to arm (and other schedulers' link-changing launches wait), and 1 is
# returned (the caller skips new network work; the next end retries). The cleanup runs here,
# inside the open section, once no reload is pending. If the scheduler dies meanwhile the
# open marker is held until a reboot. Queued cleanup with no section open also returns 1.
_net_section_end() {
  local left
  if [[ -z $_net_section_open ]]; then
    (( ${#_net_deferred[@]} == 0 ))
    return
  fi
  if ! left=$(_net_section_drained); then
    echo "network section: network process ${left%%:*} still running; section $_net_section_open stays open (arming held)" | tee -a "${LOG_FILE:-/dev/null}"
    return 1
  fi
  _net_section_pids=()
  if (( ${#_net_deferred[@]} )); then
    _net_reload_pending && return 1
    _net_run_deferred
    if ! left=$(_net_section_drained); then
      echo "network section: cleanup left network process ${left%%:*} running; section $_net_section_open stays open (arming held)" | tee -a "${LOG_FILE:-/dev/null}"
      return 1
    fi
    _net_section_pids=()
    if (( ${#_net_deferred[@]} )); then
      echo "network section: queued cleanup (${_net_deferred[*]}) not done; section $_net_section_open stays open (arming held)" | tee -a "${LOG_FILE:-/dev/null}"
      return 1
    fi
  fi
  { printf 'done 0\n' >> "$_net_section_open"; } 2>/dev/null \
    || echo "network section: cannot close $_net_section_open; it holds arming while this scheduler runs" | tee -a "${LOG_FILE:-/dev/null}"
  _net_section_open=""
  _net_section_pids=()
  return 0
}
# At scheduler start: a section of THIS process identity still open was cut off by an exec or
# never closed; its children may still run, so it is marked abandoned (held until a reboot).
_net_sections_abandon_own() {
  local dir f me k b owner kind rest
  dir=$(_standard_sim_dir)
  me=$(_pid_identity "$$") || return 0
  for f in "$dir"/.launch.*; do
    [[ -f $f && ! -L $f ]] || continue
    { read -r k b owner kind rest < "$f"; } 2>/dev/null || continue
    [[ $k == v2 && $kind == inline && $owner == "$me" ]] || continue
    grep -q '^done ' "$f" 2>/dev/null && continue
    { printf 'abandoned\n' >> "$f"; } 2>/dev/null
    echo "network section $f was left open by this scheduler before a restart; held until a reboot" | tee -a "${LOG_FILE:-/dev/null}"
  done
}

# Enumerate EVERY non-loopback interface (not just the default-route one that
# detect_phy_type classifies) and classify each wired/wireless/other, so the
# hub/spoke can see a client's full adapter mix — e.g. a T2 box with one wired
# dongle and one wireless dongle — rather than just whichever iface currently
# owns the route. This is what gets reported off-box (see simulation.sh's
# report_status); detect_phy_type/detect_wlan_adapter/detect_eth_adapter stay
# local-only (dashboard display, connect/reset targeting).
# Sets $adapters_json — a JSON array of
#   {"name","mac","media_type":"wired"|"wireless"|"other","is_default_route","is_management"}
# is_management is additive: true only for a wired interface that has a
# 169.253/169.254 APIPA address (the same _adapter_apipa condition the wired
# selector uses). media_type stays truthful for every interface.
detect_adapter_inventory() {
  adapters_json="[]"
  local default_iface entries="" first=true line name mac media is_default is_mgmt
  default_iface=$(ip route show default 2>/dev/null \
    | awk '/default/{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
  while read -r line; do
    [[ -z "$line" ]] && continue
    name=$(awk '{print $1}' <<<"$line")
    name="${name%%@*}"
    [[ "$name" == "lo" ]] && continue
    mac=$(awk '{print $3}' <<<"$line")
    [[ "$mac" =~ ^[0-9a-fA-F:]{17}$ ]] || mac=""
    # Same classifier as the selectors and detect_phy_type (sysfs/NM first, name last).
    media=$(_adapter_media_type "$name")
    is_default=false
    [[ "$name" == "$default_iface" ]] && is_default=true
    is_mgmt=false
    [[ "$media" == wired ]] && _adapter_apipa "$name" && is_mgmt=true
    [[ $first == true ]] && first=false || entries+=","
    entries+=$(printf '{"name":"%s","mac":"%s","media_type":"%s","is_default_route":%s,"is_management":%s}' \
      "$(json_escape "$name")" "$(json_escape "$mac")" "$media" "$is_default" "$is_mgmt")
  done < <(ip -br link 2>/dev/null)
  adapters_json="[${entries}]"
}

# Detect hardware PHY, not configuration intent. With no argument, classify only
# the interface that owns the
# DEFAULT ROUTE (the box's real uplink, the one with a gateway):
#   wireless  → the negotiated 802.11 standard (ac/ax/n/g) via `iw dev link`
#               (VHT=ac, HE=ax, HT=n; legacy rates → g), else just "wireless"
#   ethernet  → "ethernet"
#   other     → the driver iface prefix (e.g. "br", "ppp")
# The backend/management API NIC gets an IP but NO default gateway (often a
# 169.254 link-local), so it is NEVER selected — that gateway-less NIC being
# grabbed by the old "first carrier-up iface" fallback (while wifi was still
# associating) was the "PHY shows ethernet for a few cycles then corrects"
# symptom. No default route yet → stay "unknown"; never guess "ethernet".
# Sets $phy_type. Best-effort + offline-tolerant (no network I/O — `iw`/`ip`
# read kernel/netlink state). Used by dashboard.sh so the PHY row reflects what
# is actually present, not merely the config's choice.
#
# Optional interface argument: when $1 is nonempty, skip the default-route lookup
# and IPv4 prerequisites and classify the given interface directly (the caller has
# already selected a real simulation interface).
detect_phy_type() {
  phy_type="unknown"
  local iface base
  if [[ -z "${1:-}" ]]; then
    # Default-route mode: look up the active default route, skip if none.
    iface=$(ip route show default 2>/dev/null \
      | awk '/default/{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
    [[ -z "$iface" ]] && return 0
    # Belt-and-suspenders: never classify off a link-local-only (169.254 APIPA)
    # interface — a NIC that never got a real DHCP lease. (A gateway-less iface
    # can't hold a default route, so this only guards a pathological route.)
    if ! ip -4 -o addr show dev "$iface" 2>/dev/null | grep 'inet ' | grep -qv '169\.25[34]\.'; then
      return 0
    fi
  else
    # Explicit-interface mode: use the provided interface directly.
    iface="$1"
  fi
  base="${iface%%@*}"
  # Same classifier as the adapter selectors and the inventory, so the active PHY
  # and the reported media_type always agree for the selected interface.
  case "$(_adapter_media_type "$base")" in
    wireless) phy_type="wireless"; _detect_wifi_std "$base" ;;
    wired)    phy_type="ethernet" ;;
    *)        phy_type="$base" ;;
  esac
}
# Resolve the negotiated 802.11 standard from `iw dev <iface> link`'s TX line.
# `iw` is present on these boxes (simulation.sh uses `iw event`); if missing or
# not associated, leaves phy_type as "wireless". VHT checked before HT because
# "VHT-MCS" contains the "HT-" substring.
_detect_wifi_std() {
  local iface="$1" tx
  tx=$(iw dev "$iface" link 2>/dev/null | awk '/TX:/{print; exit}')
  case "$tx" in
    *VHT-*) phy_type="802.11ac" ;;
    *HE-*)  phy_type="802.11ax" ;;
    *HT-*)  phy_type="802.11n"  ;;
    *Bit/s*) phy_type="802.11g" ;;
    *)      phy_type="wireless" ;;
  esac
}

# ── per-user override ───────────────────────────────────────────────────────
# CS_OVERRIDE_KEYS is the SUPERSET of the per-script lists that had drifted:
# dashboard.sh was missing the collab_* / dns_* / dot1x_password / address
# keys, simulation.sh was missing web_server. apply_override reads the
# [$username] section (get_value) and, when set, wins over the bucket/global
# value. Requires ini-parser.sh sourced first and $username set
# (derive_username). simulation_id pinning stays per-script (it must be
# validated against ^s[0-9]$ before use).
CS_OVERRIDE_KEYS=(kill_switch sim_load github_repo repo_location site_based_ssid iperf_bw \
  wsite sim_phy ssid ssidpw ssid_auth dhcp_fail dns_fail dns_latency assoc_fail port_flap ping_test download iperf \
  www_traffic www_discover ssidpw_fail auth_fail mac_auth_fail mac_auth_fail_mac smb_address ping_address \
  rogue_dns rogue_dns_server rogue_dns_dhcp_interval rogue_dns_duration rogue_dns_browse_interval \
  rogue_dns_burst rogue_dns_burst_server rogue_dns_burst_dhcp_interval rogue_dns_burst_duration \
  rogue_dns_burst_browse_interval rogue_dns_burst_rate rogue_dns_burst_max_pending rogue_dns_burst_domains \
  dns_bad_ip_1 dns_bad_ip_2 dns_bad_ip_3 dns_bad_record_1 dns_bad_record_2 \
  dns_bad_record_3 iperf_server dot1x_password \
  collab collab_app collab_bw collab_time collab_server web_server client_offline)

apply_override() {
  local var=$1
  local val
  val=$(get_value "$username" "$var")
  [[ -n "${val}" ]] && declare -g "$var=$val"
}

apply_overrides() {
  local _k
  for _k in "${CS_OVERRIDE_KEYS[@]}"; do
    apply_override "$_k"
  done
}

# The provisioned USB type wins over bucket/user intent on every refresh.
# Treat the legacy file as strictly validated DATA, never source or eval it.
resolve_sim_phy() {
  local file="${_CS_PHY_OVERRIDE_FILE:-/usr/local/scripts/usb-phy-override.conf}"
  local value="${sim_phy:-wireless}" raw="" invalid=false hint=false
  sim_phy=unknown
  usb_sim_phy=""
  if [[ -e "$file" || -L "$file" ]]; then
    hint=true
    usb_sim_phy=unknown
    if [[ ! -f "$file" || ! -r "$file" ]]; then
      invalid=true
    else
      # read -d '' reports success only if it encounters a NUL; reject that,
      # extra lines, and executable syntax rather than accepting a prefix.
      if IFS= read -r -d '' raw < "$file"; then invalid=true; fi
      raw="${raw%$'\n'}"
      raw="${raw%$'\r'}"
      case "$raw" in
        sim_phy=wired|sim_phy=ethernet|sim_phy=wireless) value="${raw#sim_phy=}" ;;
        *) invalid=true ;;
      esac
    fi
  fi
  if [[ "$invalid" != true ]]; then
    case "$value" in
      wired|ethernet) sim_phy=ethernet ;;
      wireless) sim_phy=wireless ;;
    esac
    if [[ "$sim_phy" != unknown ]]; then
      [[ "$hint" == true ]] && usb_sim_phy="$sim_phy"
      return 0
    fi
  fi
  printf '%s\n' '[phy] invalid transport configuration or USB hint; network actions disabled' \
    | tee -a "${LOG_FILE:-/usr/local/scripts/sim.log}" >&2
  return 1
}

# ── JSON string escaping ────────────────────────────────────────────────────
# Escape a value for embedding in a double-quoted JSON string (pure bash).
json_escape() {
  local value="${1-}"
  value=${value//\\/\\\\}
  value=${value//\"/\\\"}
  value=${value//$'\n'/\\n}
  value=${value//$'\r'/\\r}
  value=${value//$'\t'/\\t}
  printf '%s' "$value"
}

# ── query-name rotation (negative-cache aware) ──────────────────────────────
# Every burst used to run `shuf` over the whole name file and consume only the
# first few hundred entries. Successive bursts therefore re-drew at random and
# overlapped heavily -- and a resolver CACHES NXDOMAIN (negative TTL, commonly
# 300-3600s), so a repeated name answers instantly from cache with no recursion
# and produces NO latency. Roughly the same failure as a typo'd TLD: the query
# fires, something comes back fast, and the sim looks busy while generating no
# signal.
#
# A persisted cursor walks the shuffled list end-to-end before any name repeats.
# With 10k names and a few hundred consumed per burst, a given name is not seen
# again for many bursts -- far beyond any negative TTL. The order is reshuffled
# only when the list is exhausted, so the walk stays a walk rather than a
# re-draw. State lives on tmpfs: losing it at boot just means a fresh shuffle.
_DNS_NAMES_SRC="/usr/local/scripts/dns_fail.txt"
_DNS_NAMES_ORDER=""
_DNS_NAMES_CURSOR=""

# Write a shuffled copy ATOMICALLY. `shuf src > order` truncates the target
# BEFORE shuf runs, so on a client without coreutils' shuf the order file was
# left EMPTY -- and an empty order file makes dns_names_take fall back to
# `head -n`, returning the SAME names forever. That is silent and permanent, and
# it recreates the exact negative-cache problem the cursor exists to avoid.
_dns_names_shuffle() {
  local tmp="${_DNS_NAMES_ORDER}.tmp.$$"
  if shuf "$_DNS_NAMES_SRC" > "$tmp" 2>/dev/null && [[ -s "$tmp" ]]; then
    mv -f "$tmp" "$_DNS_NAMES_ORDER" 2>/dev/null && return 0
  fi
  # No shuf (or it failed): an UNSHUFFLED walk still visits every name exactly
  # once per pass, which is what the negative cache actually cares about.
  if cp "$_DNS_NAMES_SRC" "$tmp" 2>/dev/null && [[ -s "$tmp" ]]; then
    mv -f "$tmp" "$_DNS_NAMES_ORDER" 2>/dev/null && return 0
  fi
  rm -f "$tmp" 2>/dev/null
  return 1
}

_dns_names_init() {
  [[ -n "$_DNS_NAMES_ORDER" ]] && return 0
  local d
  for d in /dev/shm /tmp; do
    [[ -d "$d" && -w "$d" ]] || continue
    _DNS_NAMES_ORDER="$d/dns_names_order"
    _DNS_NAMES_CURSOR="$d/dns_names_cursor"
    break
  done
  [[ -n "$_DNS_NAMES_ORDER" ]] || return 1
  if [[ ! -s "$_DNS_NAMES_ORDER" ]]; then
    _dns_names_shuffle || return 1
    printf '0' > "$_DNS_NAMES_CURSOR" 2>/dev/null
    chmod 0666 "$_DNS_NAMES_ORDER" "$_DNS_NAMES_CURSOR" 2>/dev/null || true
  fi
  [[ -s "$_DNS_NAMES_CURSOR" ]] || printf '0' > "$_DNS_NAMES_CURSOR" 2>/dev/null
  return 0
}

# Echo the next $1 names and advance the cursor. Reshuffles and wraps at the end
# of the list. Falls back to a plain shuf slice if state is unavailable, so a
# read-only /tmp degrades to the old behaviour instead of firing nothing.
dns_names_take() {
  local n="${1:-500}" cur total
  if ! _dns_names_init; then
    shuf -n "$n" "$_DNS_NAMES_SRC" 2>/dev/null || head -n "$n" "$_DNS_NAMES_SRC"
    return
  fi
  # NB: `$(< f)` is bash's fast-read form and CANNOT be piped -- `$(< f | tr)`
  # leaves the redirect with no command to feed and yields an EMPTY string, so
  # the cursor read silently returned 0 every time and the walk restarted from
  # the top on every call. Strip with parameter expansion instead of a pipe.
  # `$(< f)` is bash's fast-read and is defeated by ANY extra redirection:
  # both `$(< f | tr)` and `$(< f 2>/dev/null)` yield an EMPTY string, because
  # what is left is a redirect with no command to run. That made every cursor
  # read return 0, so the walk restarted from the top on each call and the
  # rotation silently did nothing. Guard with -r and read bare.
  cur=""
  [[ -r "$_DNS_NAMES_CURSOR" ]] && cur=$(< "$_DNS_NAMES_CURSOR")
  cur="${cur//[^0-9]/}"
  [[ "$cur" =~ ^[0-9]+$ ]] || cur=0
  # BSD `wc -l < f` pads with leading spaces ("    1000") while GNU does not.
  # Unstripped, the numeric test below fails, total reads 0, and the function
  # silently falls back to `head -n` and NEVER advances the cursor -- the whole
  # rotation quietly stops working.
  total=$(wc -l < "$_DNS_NAMES_ORDER" 2>/dev/null | tr -d '[:space:]')
  [[ "$total" =~ ^[0-9]+$ ]] || total=0
  (( total == 0 )) && { head -n "$n" "$_DNS_NAMES_SRC"; return; }
  if (( cur >= total )); then          # full pass done -> reshuffle, start over
    _dns_names_shuffle || true
    cur=0
  fi
  sed -n "$(( cur + 1 )),$(( cur + n ))p" "$_DNS_NAMES_ORDER" 2>/dev/null
  printf '%s' "$(( cur + n ))" > "$_DNS_NAMES_CURSOR" 2>/dev/null
}

# How far through the list are we (for logging)?
dns_names_progress() {
  _dns_names_init || { printf 'n/a'; return; }
  local cur total
  # NB: `$(< f)` is bash's fast-read form and CANNOT be piped -- `$(< f | tr)`
  # leaves the redirect with no command to feed and yields an EMPTY string, so
  # the cursor read silently returned 0 every time and the walk restarted from
  # the top on every call. Strip with parameter expansion instead of a pipe.
  # `$(< f)` is bash's fast-read and is defeated by ANY extra redirection:
  # both `$(< f | tr)` and `$(< f 2>/dev/null)` yield an EMPTY string, because
  # what is left is a redirect with no command to run. That made every cursor
  # read return 0, so the walk restarted from the top on each call and the
  # rotation silently did nothing. Guard with -r and read bare.
  cur=""
  [[ -r "$_DNS_NAMES_CURSOR" ]] && cur=$(< "$_DNS_NAMES_CURSOR")
  cur="${cur//[^0-9]/}"
  [[ "$cur" =~ ^[0-9]+$ ]] || cur=0
  total=$(wc -l < "$_DNS_NAMES_ORDER" 2>/dev/null | tr -d '[:space:]'); [[ "$total" =~ ^[0-9]+$ ]] || total=0
  printf '%s/%s' "$cur" "$total"
}

# ── DNS flood self-throttle (gateway circuit-breaker) ───────────────────────
# dns_fail / dns_latency flood background digs to trip Central's rate-based
# alarm. Pushed too hard on a small VM the box saturates until its OWN default
# gateway stops answering — the adapter drops association. That is the clean
# "I've DOSed myself" signal: a client whose gateway is gone emits nothing
# useful, so the sim BAILS (simulation.sh's cycle-top _wait_gateway recovery then
# re-associates the adapter) and ratchets its sustainable rate DOWN 20%, persisted.
# The next burst starts at that lower rate; if it DOSes again it drops another
# 20%, converging on a stable rate in a couple of cycles — "close enough, not
# wasteful". ONE shared ceiling for both DNS sims (same dig capacity). The stored
# value is a rate in failures/min — the currency the quota engine will consume
# once learning-mode reporting lands (Phase 2). Down-only in Phase 1: the upward
# re-probe is a learning-mode behavior (Phase 2); clear the state file to reset.
# BOOT-VOLATILE ON PURPOSE. This lives on tmpfs (/dev/shm), so every reboot
# restores the CONFIGURED rate. It used to sit in /usr/local/scripts and survive
# reboots, which meant the ratchet was effectively one-way: a bail multiplies the
# rate by 0.8 EVERY time, while the up-probe only fires on ~1 in 5 clean bursts,
# so a client that had a bad period never climbed back and the whole fleet's DNS
# output drifted toward the floor with nothing reporting it. With the floor at 0
# a client could even pin itself at "generate nothing" permanently.
#
# /dev/shm rather than /tmp: it is tmpfs on every target (so it is genuinely
# cleared at boot, which /tmp is not guaranteed to be on Debian) and it is 1777,
# so the sim can write it without root.
_DNS_CEILING_FILE="/dev/shm/dns_ceiling.state"                  # self-throttle rate (failures/min), cleared at boot
_DNS_CEILING_FILE_LEGACY="/usr/local/scripts/dns_ceiling.state"  # pre-tmpfs location; removed on first use
# [simulation] dns_rate_floor — the lowest rate the ratchet may fall to.
# It used to be a hard 0, which let a client that kept tripping ratchet itself
# all the way to ZERO and then generate no DNS traffic at all -- silently, since
# a sidelined client still looks healthy. Several clients reached near-0 that way
# and the fleet stopped producing alerts. A floor still self-throttles a
# struggling client without ever removing it from the fleet.
dns_rate_floor() {
  local t; t=$(get_value 'simulation' 'dns_rate_floor' 2>/dev/null)
  [[ "$t" =~ ^[0-9]+$ ]] || t=100
  printf '%s' "$t"
}
_DNS_UPPROBE_EVERY=5    # production AIMD: ~1 in N clean bursts, nudge the rate UP to re-test capacity

# Default-gateway IP (the sim's real uplink), empty if there is no default route.
dns_default_gw() { ip route 2>/dev/null | grep -oP 'default via \K\S+' | head -1; }

# [simulation] gw_ping_timeout_s — per-ping ICMP timeout (seconds) for the gateway
# liveness checks (default 4). Under heavy DNS-flood load the gateway RTT climbs
# toward ~1.5s and beyond; a timeout at/under that reads a slow-but-ALIVE gateway
# as dead and false-ratchets the DNS rate toward zero. Keep it comfortably above
# the loaded RTT. Editable in the WebUI sim-config (sim-views.js).
gw_ping_timeout_s() { local t; t=$(get_value 'simulation' 'gw_ping_timeout_s'); [[ "$t" =~ ^[0-9]+$ ]] || t=4; printf '%s' "$t"; }

# Gateway UP? Send 5 pings; UP if ANY of them replies (`ping -c5` exits 0 on any
# reply). Five tries + a tolerant per-ping timeout mean one slow/dropped echo under
# load never reads as down — so the flood KEEPS FIRING while the gateway is alive.
dns_gw_alive() { local gw="${1:-}"; [[ -n "$gw" ]] && ping -c5 -i0.3 -W"$(gw_ping_timeout_s)" "$gw" >/dev/null 2>&1; }

# "Is the gateway REALLY offline?" — a SECOND independent 5-ping round; returns 0
# (offline) ONLY when all 5 miss. Paired with dns_gw_alive above (in the bail
# condition), declaring the gateway down needs 10/10 loss across two rounds = a
# real outage, not a WiFi/busy-VM/high-RTT blip.
dns_gw_confirmed_down() {
  local gw="${1:-}"; [[ -n "$gw" ]] || return 1
  ! ping -c5 -i0.3 -W"$(gw_ping_timeout_s)" "$gw" >/dev/null 2>&1
}

# ── gateway probe: BACKGROUND, non-blocking ─────────────────────────────────
# The probe used to run INLINE in the dig loop: `ping -c5 -i0.3 -W4` blocks for
# ~1.2s even when the gateway answers instantly, and it fired every 2s. The
# flood therefore ran ~2s, froze ~1.2s, repeated -- roughly a 38% duty-cycle
# loss on a HEALTHY client, so a configured 750/min actually delivered ~465.
#
# Worse, an inline probe competes with the very load it is measuring: under a
# heavy burst the ping process can simply fail to be scheduled, and 5 missed
# replies then look identical to a real outage. Running it in a separate process
# that only writes a state file means the dig loop's cost to check the gateway
# is one file read, and the probe keeps its own timing regardless of how busy
# the flood is.
_DNS_GW_STATE_FILE=""        # set by dns_gw_probe_start (PID-suffixed)
_DNS_GW_PROBE_PID=""

# Start the background prober. Per-PID state file so dns_fail and dns_latency
# running concurrently never share (or double-write) one file.
dns_gw_probe_start() {
  local gw="$1" interval="${2:-2}"
  [[ -n "$gw" ]] || return 1
  # tmpfs preferred (never touches the SD card / disk on a client that writes
  # this every 2s), but fall back to /tmp rather than failing: a start failure
  # means the burst runs with NO gateway protection at all, which is far worse
  # than writing the state a little slower.
  local _d
  for _d in /dev/shm /tmp; do
    [[ -d "$_d" && -w "$_d" ]] || continue
    _DNS_GW_STATE_FILE="$_d/dns_gw_state.$$"
    printf 'unknown' > "$_DNS_GW_STATE_FILE" 2>/dev/null && break
    _DNS_GW_STATE_FILE=""
  done
  [[ -n "$_DNS_GW_STATE_FILE" ]] || return 1
  chmod 0666 "$_DNS_GW_STATE_FILE" 2>/dev/null || true
  (
    while :; do
      if dns_gw_alive "$gw"; then printf 'up' > "$_DNS_GW_STATE_FILE" 2>/dev/null
      else                        printf 'down' > "$_DNS_GW_STATE_FILE" 2>/dev/null; fi
      sleep "$interval"
    done
  ) &
  _DNS_GW_PROBE_PID=$!
  # Detach from job control so stopping it does not print "Terminated" into
  # sim.log — the prober is stopped on EVERY burst, so that message would appear
  # constantly and read like an error.
  disown "$_DNS_GW_PROBE_PID" 2>/dev/null || true
  return 0
}

# Always call from an EXIT trap: a leaked prober keeps pinging forever after the
# burst ends, and a fleet of them would be a real load of its own.
dns_gw_probe_stop() {
  [[ -n "$_DNS_GW_PROBE_PID" ]] && kill "$_DNS_GW_PROBE_PID" 2>/dev/null
  [[ -n "$_DNS_GW_STATE_FILE" ]] && rm -f "$_DNS_GW_STATE_FILE" 2>/dev/null
  _DNS_GW_PROBE_PID=""; _DNS_GW_STATE_FILE=""
}

# up | down | unknown. 'unknown' before the first round completes — callers must
# treat it as "do not act", never as down, or every burst would pause on startup.
dns_gw_probe_state() {
  local s=""
  [[ -n "$_DNS_GW_STATE_FILE" && -f "$_DNS_GW_STATE_FILE" ]] && s=$(< "$_DNS_GW_STATE_FILE")
  printf '%s' "${s:-unknown}"
}

# Seconds the gateway must read 'up' CONTINUOUSLY before the flood resumes.
# Resuming the instant the gateway answers one ping re-loads a link that has not
# finished clearing, which just trips the next pause immediately.
dns_gw_settle_s() {
  local t; t=$(get_value 'simulation' 'dns_gw_settle_s' 2>/dev/null)
  [[ "$t" =~ ^[0-9]+$ ]] || t=10
  printf '%s' "$t"
}

# Block until the gateway has been continuously up for the settle window, or
# until $1 (an absolute SECONDS deadline) passes. Echoes the seconds waited.
dns_gw_wait_settled() {
  local deadline="$1" settle start=$SECONDS ok=0
  settle=$(dns_gw_settle_s)
  while (( SECONDS < deadline )); do
    if [[ "$(dns_gw_probe_state)" == "up" ]]; then
      ok=$(( ok + 1 ))
      (( ok >= settle )) && break
    else
      ok=0            # any miss restarts the settle window
    fi
    sleep 1
  done
  printf '%s' "$(( SECONDS - start ))"
}

# ── pause accounting (sliding window) ───────────────────────────────────────
# "More than N pauses in W seconds" is the signal that the client genuinely
# cannot sustain the rate -- as opposed to one transient, which pausing alone
# recovers from. A TRUE sliding window, not a per-burst counter: a per-burst
# count resets at the boundary, so 5 pauses at the end of one burst plus 5 at
# the start of the next would never trip.
# [simulation] dns_pause_window_s / dns_pause_max — "more than MAX pauses inside
# WINDOW seconds means the rate itself is too high". Knobs because the right
# values depend on how twitchy a given fleet's gateway is, and getting them wrong
# in either direction is costly: too strict ratchets a healthy client, too loose
# lets a struggling one pause forever without ever slowing down.
dns_pause_window_s() {
  local t; t=$(get_value 'simulation' 'dns_pause_window_s' 2>/dev/null)
  [[ "$t" =~ ^[0-9]+$ ]] || t=300
  printf '%s' "$t"
}
dns_pause_max() {
  local t; t=$(get_value 'simulation' 'dns_pause_max' 2>/dev/null)
  [[ "$t" =~ ^[0-9]+$ ]] || t=5
  printf '%s' "$t"
}
# Resolved LAZILY on first use, never at source time: common.sh is sourced
# BEFORE process_ini_file runs, so reading the config here would silently pin
# both to their defaults and the knobs would appear to do nothing.
_DNS_PAUSE_WINDOW_S=""
_DNS_PAUSE_MAX=""
_dns_pause_init() {
  [[ -n "$_DNS_PAUSE_WINDOW_S" ]] || _DNS_PAUSE_WINDOW_S=$(dns_pause_window_s)
  [[ -n "$_DNS_PAUSE_MAX" ]]      || _DNS_PAUSE_MAX=$(dns_pause_max)
}
_dns_pause_times=()
_dns_pause_recent=0

# Record a pause and refresh _dns_pause_recent. Call DIRECTLY (not in $( )) —
# it prunes the array in place, which a subshell would discard.
dns_pause_record() {
  local now cutoff t keep=()
  _dns_pause_init
  now=$(date +%s); cutoff=$(( now - _DNS_PAUSE_WINDOW_S ))
  _dns_pause_times+=("$now")
  for t in ${_dns_pause_times[@]+"${_dns_pause_times[@]}"}; do
    (( t >= cutoff )) && keep+=("$t")
  done
  _dns_pause_times=(${keep[@]+"${keep[@]}"})
  _dns_pause_recent=${#_dns_pause_times[@]}
}

# Has the client paused too often to be believed at this rate?
dns_pause_over_budget() { _dns_pause_init; (( _dns_pause_recent > _DNS_PAUSE_MAX )); }

# RECOVERY HOLD: gateway is STABLY up = $2 (default 4) consecutive dns_gw_alive
# rounds all pass (each round = 5 pings, any reply), ~2s apart. The pre-flood gate.
# These dongles hang off a USB PCI card
# passed through to the guest; on bus contention the guest CANNOT reset the bus
# (it doesn't own the PCI device), so the only recovery is to remove the load and
# let the bus clear. Resuming the flood the instant the adapter blips back
# re-contends a bus that hasn't finished clearing → it never recovers. So the
# flood stays OFF until the adapter answers several pings in a row (bus cleared),
# THEN resumes at the throttled rate. $3 = seconds between pings (default 2).
dns_gw_stable() {
  local gw="${1:-}" n="${2:-4}" gap="${3:-2}" i
  [[ -n "$gw" ]] || return 1
  for (( i = 0; i < n; i++ )); do
    dns_gw_alive "$gw" || return 1
    (( i < n - 1 )) && sleep "$gap"
  done
  return 0
}

# Persisted rate, empty if none/invalid. NB: `$(< f 2>/dev/null)` is NOT the bash
# read-shortcut (the extra redirect makes it a null command that yields ""), and
# reading a missing file leaks a "No such file" error — so guard on -f.
_dns_ceiling_saved() {
  local saved=""
  # Drop any pre-tmpfs ceiling left on disk. It is NOT migrated: its whole
  # problem was surviving reboots, and a client carrying a ratcheted-down value
  # from a bad period would keep it forever. Deleting it is the reset. Left in
  # place it would also mislead anyone inspecting /usr/local/scripts, since the
  # file would still be there but no longer read.
  [[ -f "$_DNS_CEILING_FILE_LEGACY" ]] && rm -f "$_DNS_CEILING_FILE_LEGACY" 2>/dev/null
  [[ -f "$_DNS_CEILING_FILE" ]] && saved=$(< "$_DNS_CEILING_FILE")
  [[ "$saved" =~ ^[0-9]+$ ]] && echo "$saved"
}

# Effective per-burst rate = min(configured target, persisted self-throttle).
# NB: >= 0 (not > 0) so a persisted ceiling of 0 is HONORED — a fully-throttled
# (sidelined) client stays at 0, not silently reset to the configured rate.
dns_ceiling_rate() {
  local configured=$1 saved
  saved=$(_dns_ceiling_saved)
  [[ -n "$saved" ]] && (( saved >= 0 && saved < configured )) && { echo "$saved"; return; }
  echo "$configured"
}

# Persist a rate (cross-tier writable — same root/sim ownership trap as
# client-sim-update.stamp: grouped redirect + world-writable).
_dns_ceiling_write() {
  { printf '%s' "$1" > "$_DNS_CEILING_FILE"; } 2>/dev/null || true
  chmod 0666 "$_DNS_CEILING_FILE" 2>/dev/null || true
}

# Gateway offline (we overloaded it) → AIMD multiplicative DECREASE: persist a new
# ceiling of (rate * 0.8), floored, and echo it.
# Multiplicative decrease. Gentle (x0.95) BY DESIGN: the ratchet no longer fires
# on a single transient -- the flood now PAUSES and resumes for those, and this
# only runs when the client has paused more than _DNS_PAUSE_MAX times inside
# _DNS_PAUSE_WINDOW_S. A rare, well-evidenced signal deserves a small nudge, not
# the old x0.8 cliff that took ~15 clean bursts to climb back from.
_DNS_RATE_PENALTY=0.95
dns_ceiling_penalize() {
  local achieved=$1 next _floor
  next=$(awk -v a="$achieved" -v f="$_DNS_RATE_PENALTY" 'BEGIN { printf "%d", a * f }')
  # x0.95 of a small number can floor to itself and never move; force progress.
  (( next >= achieved )) && next=$(( achieved - 1 ))
  _floor=$(dns_rate_floor)
  (( next < _floor )) && next=$_floor
  _dns_ceiling_write "$next"
  echo "$next"
}

# Production AIMD up-probe (additive increase): on a clean burst while throttled
# BELOW the configured target, nudge the rate ~+20% to test whether conditions
# improved (dongle recovered, or the shared USB bus freed up as other clients
# dropped off). If the nudge reaches the target, clear the throttle entirely
# (fully recovered). $1=current rate, $2=configured target. Echoes the next rate.
# A DOS at the higher rate is caught by the 20% multiplicative decrease — so the
# client rides its VARYING capacity (e.g. 50→80 when things improve) instead of
# staying pinned at a transient low. Caller gates on frequency + throttled state.
dns_ceiling_upprobe() {
  local cur=$1 configured=$2 next
  next=$(awk -v c="$cur" 'BEGIN { printf "%d", c * 1.2 + 1 }')
  if (( next >= configured )); then
    dns_ceiling_reset      # recovered to the target — drop the throttle state
    echo "$configured"
  else
    _dns_ceiling_write "$next"
    echo "$next"
  fi
}

# Clear the persisted self-throttle (fully recovered → back to the configured target).
# Drop the self-throttle entirely — back to the CONFIGURED rate. Clears the
# legacy on-disk path as well, so calling this on a client that has not yet had
# its /usr/local/scripts copy removed still fully resets it.
dns_ceiling_reset() {
  rm -f "$_DNS_CEILING_FILE" "$_DNS_CEILING_FILE_LEGACY" 2>/dev/null || true
}

# ── DNS-latency server selection (self-healing) ──────────────────────────────
# The dns_latency sim needs a server whose lookups take >= the latency threshold
# so Central's DNS-latency alert fires. Real external DNS servers BLACKLIST a
# flooding client over time — they start REFUSING FAST, so lookups are no longer
# slow and the alert dies. So dns_latency.sh keeps a POOL of servers (any number)
# and uses ONE confirmed slow, rotating to the next when the current drops below
# the threshold (probed at burst start AND periodically mid-burst). A TIMEOUT
# (~1s) counts as slow (kept) — a blacklist that DROPS packets still produces the
# latency condition; only a FAST response (fast-refuse or genuinely quick) rotates.
_DNS_LAT_STATE_FILE="/usr/local/scripts/dns_latency_server.state"  # persisted current server
_DNS_LAT_MAX_PROBES=10   # cap the rotation walk so a mostly-blacklisted pool can't stall a burst

# [simulation] dns_latency_threshold_ms (default 500) / dns_latency_recheck_s (default 30).
dns_lat_threshold_ms() { local t; t=$(get_value 'simulation' 'dns_latency_threshold_ms'); [[ "$t" =~ ^[0-9]+$ ]] || t=500; printf '%s' "$t"; }
dns_lat_recheck_s()    { local s; s=$(get_value 'simulation' 'dns_latency_recheck_s');    [[ "$s" =~ ^[0-9]+$ ]] || s=30;  printf '%s' "$s"; }

# Wall-clock ms of ONE dig against $1 (record $2). A fast answer reads < threshold;
# a slow answer OR a +time timeout (~1s) both read high — so both keep the server.
dns_lat_probe_ms() {
  local server="$1" record="${2:-example.com}" a b
  a=$(date +%s%3N 2>/dev/null) || a=$(( $(date +%s) * 1000 ))
  dig +time=1 +tries=1 +short @"$server" "$record" >/dev/null 2>&1
  b=$(date +%s%3N 2>/dev/null) || b=$(( $(date +%s) * 1000 ))
  printf '%s' "$(( b - a ))"
}

# True when $1's lookups are still slow enough (>= threshold) to feed the alert.
dns_lat_ok() { local s="$1"; [[ -n "$s" ]] || return 1; (( $(dns_lat_probe_ms "$s" "${2:-}") >= $(dns_lat_threshold_ms) )); }

_dns_lat_saved() { [[ -f "$_DNS_LAT_STATE_FILE" ]] && { local v; v=$(< "$_DNS_LAT_STATE_FILE"); printf '%s' "${v//[$'\n\r ']/}"; }; }
_dns_lat_write() { { printf '%s' "$1" > "$_DNS_LAT_STATE_FILE"; } 2>/dev/null || true; chmod 0666 "$_DNS_LAT_STATE_FILE" 2>/dev/null || true; }

# Pick a server from the pool (args after $1=record) whose lookups clear the
# threshold. Starts from the persisted current (so a good one STICKS), probes it,
# and only if it's dropped below threshold walks the rest for the first that
# clears (capped at _DNS_LAT_MAX_PROBES). Persists + echoes the chosen server;
# if none of the probed set clears, keeps current (else the first) best-effort.
dns_lat_select() {
  local record="$1"; shift
  local pool=("$@"); (( ${#pool[@]} )) || { printf ''; return; }
  local cur; cur=$(_dns_lat_saved)
  local ordered=() s
  [[ -n "$cur" ]] && for s in "${pool[@]}"; do [[ "$s" == "$cur" ]] && ordered+=("$s"); done
  for s in "${pool[@]}"; do [[ "$s" == "$cur" ]] || ordered+=("$s"); done
  local n=0
  for s in "${ordered[@]}"; do
    (( n++ >= _DNS_LAT_MAX_PROBES )) && break
    if dns_lat_ok "$s" "$record"; then _dns_lat_write "$s"; printf '%s' "$s"; return; fi
  done
  local best="${cur:-${pool[0]}}"; _dns_lat_write "$best"; printf '%s' "$best"
}
