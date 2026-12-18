#!/bin/bash
version=0.01
log="/usr/local/scripts/sim.log"
debug="/usr/local/scripts/debug-update.log"
# Ensure log files exist and are writable by the running user.
# /usr/local/scripts/ is root-owned; files created there by sudo are root-owned
# and unwritable by the simulation user.  Touch + chmod once here before any tee.
sudo -n touch "$log" "$debug" 2>/dev/null && sudo -n chmod a+w "$log" "$debug" 2>/dev/null || true
echo "Update Script Version $version" | tee "$debug"
echo "$(date)" | tee -a "$debug"

# Close a stray Firefox, but never one a rogue_dns_burst worker owns. common.sh is
# sourced in a subshell so its globals (version=, banner) never replace this script's;
# that also makes this work standalone or sourced by startup.sh before common.sh loads.
# Exit 0 = worker running (or process table unreadable), 1 = absent, 97 = helper missing.
# Anything but "absent" skips the cleanup; the update below always continues.
# The `if` keeps a normal "absent" status (1) from aborting a caller that runs `set -e`,
# and the readability test keeps a missing common.sh from doing the same (older bash
# aborts on a failed `source`); a helper already loaded by the caller is still used then.
if (
    common_sh="${_CS_SCRIPTS_DIR:-/usr/local/scripts}/common.sh"
    [[ -r "$common_sh" ]] && { source "$common_sh" 2>/dev/null || true; }
    declare -F standard_sim_running >/dev/null || exit 97
    standard_sim_running rogue_dns_burst.sh
); then burst_rc=0; else burst_rc=$?; fi
case $burst_rc in
    1) pkill -f firefox || true ;;
    0) echo "rogue_dns_burst worker running; skipping Firefox cleanup" | tee -a "$debug" ;;
    *) echo "cannot check for a rogue_dns_burst worker (common.sh helper unavailable); skipping Firefox cleanup" | tee -a "$debug" ;;
esac
source '/usr/local/scripts/ini-parser.sh'
process_ini_file '/usr/local/scripts/simulation.conf'

#------------------------------------------------------------
# Read config values
#------------------------------------------------------------
web_server=$(get_value 'simulation' 'web_server')
# Default to ON (hub mode); flip to off ONLY when the conf literally says "off".
# A missing/unreadable conf (empty value) therefore stays ON so the client still
# ATTEMPTS to self-update out of a bad state; anything not exactly "off" → on.
[[ "$web_server" != "off" ]] && web_server="on"
server_url=$(get_value 'server' 'server_url')
server_url="${server_url:-http://169.253.1.1:8080}"
smb_repo=$(get_value 'simulation' 'smb_repo')
smb_address=$(get_value 'address' 'smb_address')
github_repo=$(get_value 'simulation' 'github_repo')
repo_location=$(get_value 'simulation' 'repo_location')
repo_branch=$(get_value 'simulation' 'repo_branch')

source_found=false
# cs_update_gate_protocol=2  (the scheduler arms rogue_dns_burst only when the installed
# update.sh carries this marker: 2 = also defers on supervised launch markers, .launch.*.)
# Script replacement is serialised with burst arming by the scripts lock, and deferred
# (never forced) while a burst is reserved, static, restoring or running. A deferral sets
# update.pending, which stops the next burst arming until a later run completes the copy.
# Nothing is killed. config (simulation.conf, user-overrides.conf: kill switch, stop) is never
# deferred. An unavailable or unreadable gate helper fails closed unless _burst_gate_fallback
# proves from the files and process table (lock held) that no protocol burst exists. An older
# updater cannot be made to honour this.
_UPD_DIR="${_CS_SCRIPTS_DIR:-/usr/local/scripts}"
# Open lock file $1 on fd 9 and take its flock within $2 seconds: 0 = held, 1 = busy (timed
# out), 2 = unusable (cannot create/open, a symlink or non-regular file, the fd is not the
# inode at the path, or flock itself errors). The lock is shared across accounts (the root
# agent runs update.sh; the scheduler runs as the sim user), so it is created once at 0644
# regardless of umask (O_EXCL: concurrent creators all end up on one inode) and opened for
# append when writable, read-only otherwise (a local-filesystem flock needs no write access).
# An existing lock is never replaced, unlinked or chmodded.
# TWIN: common.sh _cs_lock_take has the identical body (update.sh cannot rely on common.sh).
_burst_gate_lock_take() {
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
_burst_gate_begin() {
    local rc
    _burst_gate_lock_take "$_UPD_DIR/.scripts.lock" "${_cs_lock_secs:-60}"
    rc=$?
    if (( rc == 2 )); then
        echo "update gate: cannot open the scripts lock; script copy deferred" | tee -a "$debug"; return 1
    elif (( rc != 0 )); then
        { date +%s > "$_UPD_DIR/update.pending"; } 2>/dev/null
        echo "update gate: scripts lock busy; script copy deferred (update pending)" | tee -a "$debug"
        return 1
    fi
    ( common_sh="$_UPD_DIR/common.sh"
      [[ -r "$common_sh" ]] || exit 97
      source "$common_sh" >/dev/null 2>&1 || exit 97
      declare -F _burst_update_gate >/dev/null || exit 97
      _burst_update_gate ) 9>&-
    rc=$?
    if (( rc == 97 )); then
        _burst_gate_fallback; rc=$?
    fi
    if (( rc != 0 )); then
        { date +%s > "$_UPD_DIR/update.pending"; } 2>/dev/null
        { exec 9>&-; } 2>/dev/null
        echo "update gate: rogue_dns_burst is reserved/active/restoring (or unverifiable); script copy deferred (update pending)" | tee -a "$debug" "$log"
        return 1
    fi
    return 0
}
# Helper-free proof, run with the lock held (so nothing can arm meanwhile): no reservation,
# no restore intent, state file absent or strict dhcp, and no process running from a burst
# snapshot. Any doubt returns non-zero (defer).
_burst_gate_fallback() {
    local d="$_UPD_DIR" ps_out f
    [[ -e "$d/rogue_dns_burst.launch" || -e "$d/rogue_restore.intent" ]] && return 1
    # Without the marker helpers no launch marker can be told apart: any one defers.
    for f in "$d"/.launch.* "$d"/.handoff.*; do [[ -e "$f" || -L "$f" ]] && return 1; done
    ps_out=$(ps -eo args= 2>/dev/null) || return 1
    [[ -n "$ps_out" ]] || return 1
    printf '%s\n' "$ps_out" | grep -Eq '/\.burst-snapshots/[0-9a-f]{64}/' && return 1
    [[ -e "$d/rogue_dns_burst.state" ]] || return 0
    python3 - "$d/rogue_dns_burst.state" <<'PY' || return 1
import json, sys
try:
    with open(sys.argv[1]) as f:
        s = json.load(f)
except (OSError, ValueError, RecursionError):
    sys.exit(1)
sys.exit(0 if isinstance(s, dict) and s.get("phase") == "dhcp" else 1)
PY
    return 0
}
# End of a copy phase: release the lock. The update is no longer pending only on verified
# success ($1 = ok); anything else keeps (or sets) update.pending so no burst arms ahead of it.
_burst_gate_end() {
    if [[ "${1:-}" == ok ]]; then rm -f "$_UPD_DIR/update.pending" 2>/dev/null
    else { date +%s > "$_UPD_DIR/update.pending"; } 2>/dev/null; fi
    { exec 9>&-; } 2>/dev/null
    return 0
}

_return_or_exit() {
    if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
        return "${1:-0}"
    else
        exit "${1:-0}"
    fi
}

#------------------------------------------------------------
# Compare two dotted-numeric versions ($1=remote, $2=local).
# A leading dot means an implicit 0 major (".103" → 0.103, "1.50" → 1.50).
# Echoes "newer", "equal" or "older" describing remote relative to local.
# Used to gate syncs: "equal" = up to date (config-only fetch); ANY difference
# ("newer" OR "older") triggers a full sync. Downgrades ARE applied on purpose —
# a hand-reset or rollback of the served VERSION must land on the fleet (a frozen
# or mis-set VERSION otherwise strands every client, which has bitten us before).
# The served build is authoritative; the client mirrors it either direction.
#------------------------------------------------------------
_version_cmp() {
    local a="$1" b="$2"
    [[ "$a" == .* ]] && a="0$a"
    [[ "$b" == .* ]] && b="0$b"
    local IFS=.
    local -a av=($a) bv=($b)
    local i max=${#av[@]}
    (( ${#bv[@]} > max )) && max=${#bv[@]}
    for (( i=0; i<max; i++ )); do
        local ai="${av[i]:-0}" bi="${bv[i]:-0}"
        ai="${ai//[^0-9]/}"; bi="${bi//[^0-9]/}"
        ai=$((10#${ai:-0})); bi=$((10#${bi:-0}))
        if (( ai > bi )); then echo "newer"; return 0; fi
        if (( ai < bi )); then echo "older"; return 0; fi
    done
    echo "equal"
    return 0
}

#------------------------------------------------------------
# CONTENT-HASH sync decision ($1 = server_url) — the robust replacement for the
# monotonic VERSION gate. Fetches the spoke's per-file sha256 manifest and
# compares each to the local file under /usr/local/scripts. Echoes:
#   changed  — a served script differs (or is missing locally) → full sync
#   same     — every served script matches → config-only
#   unknown  — no manifest endpoint / empty / no sha256sum → caller falls back
#              to the legacy VERSION compare (old-spoke compatibility)
# No version number, no downgrade guard, no CI-bump dependency: the client
# mirrors the served bytes, so a rollback/reset/frozen-VERSION all self-correct.
# Manifest is scoped to /usr/local/scripts-mirrored files (excludes kill_switch.txt,
# which is fetched live); per-host config is NOT in it (fetched separately).
#------------------------------------------------------------
_scripts_sync_decision() {
    local url="$1" manifest
    manifest=$(curl -sS --max-time 10 "$url/api/scripts/manifest?platform=linux" 2>/dev/null)
    case "$manifest" in
        '{}'|'') echo "unknown"; return ;;   # empty/no files → fall back
        \{*\}) ;;                             # JSON object → parse
        *) echo "unknown"; return ;;          # not JSON (404 body, error) → fall back
    esac
    command -v sha256sum >/dev/null 2>&1 || { echo "unknown"; return; }
    local line f h local_h decision="same"
    # Flat {"file":"hash",...} — filenames + hex hashes contain no ':' or ',',
    # so strip braces, split on commas, split each pair on the first colon.
    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        f="${line%%:*}"; h="${line#*:}"
        f="${f//[\"[:space:]]/}"; h="${h//[\"[:space:]]/}"
        [[ -z "$f" || -z "$h" ]] && continue
        _safe_script_name "$f" || continue
        if [[ ! -f "/usr/local/scripts/$f" ]]; then decision="changed"; break; fi
        local_h=$(sha256sum "/usr/local/scripts/$f" 2>/dev/null | awk '{print $1}')
        [[ "$local_h" != "$h" ]] && { decision="changed"; break; }
        # printf adds a trailing \n so `read` doesn't DROP the last manifest entry
        # (a change in the last file would otherwise go undetected).
    done < <(printf '%s\n' "$manifest" | tr -d '{}' | tr ',' '\n')
    echo "$decision"
}

#------------------------------------------------------------
# True if $1 is a bare script file name the spoke may serve: letters, digits,
# '.', '_' and '-', not starting with '.'. A served list or manifest is used
# to build local paths, so a name with '/' or '..' must never reach one.
#------------------------------------------------------------
_safe_script_name() {
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]
}

#------------------------------------------------------------
# Verify required payload files exist in a base directory.
# Every required file must be a regular file and not a symlink (-f alone
# follows links, so -L is rejected explicitly).
#
# Checks:
#   $base_dir/cs_supervise.py    — regular, non-empty, readable, executable
#   $base_dir/rogue_dns_burst_v2.sh — regular, non-empty, readable, executable
#     (executable is skipped when $2 is "source_clone": a git clone may not
#      carry +x; the deployed copies are chmod'ed and then checked live)
#   T3 pair at one of: $base_dir/t3/, $base_dir/, $base_dir/linux/
#     (catalog.py + iot_catalog.json, both regular, readable, non-empty)
#
# Usage:
#   Live deployment:  _required_payload_present /usr/local/scripts
#   Web/cache tier:   _required_payload_present /usr/local/scripts
#   GitHub clone:     _required_payload_present "linux" source_clone
#                       (run from the clone root: checks linux/cs_supervise.py,
#                        linux/rogue_dns_burst_v2.sh, and linux/t3, linux,
#                        linux/linux for T3)
#------------------------------------------------------------
_required_payload_present() {
    local base_dir="$1" mode="${2:-live}" _script
    # Check cs_supervise.py and rogue_dns_burst_v2.sh: regular, non-empty,
    # readable, and executable unless validating a source clone.
    for _script in cs_supervise.py rogue_dns_burst_v2.sh; do
        [[ ! -L "$base_dir/$_script" ]] || return 1
        [[ -f "$base_dir/$_script" && -s "$base_dir/$_script" && -r "$base_dir/$_script" ]] || return 1
        [[ "$mode" == source_clone || -x "$base_dir/$_script" ]] || return 1
    done
    # Check T3 pair: catalog.py + iot_catalog.json in any of three layouts
    local _t3_layout
    for _t3_layout in "$base_dir/t3" "$base_dir" "$base_dir/linux"; do
        if [[ ! -L "$_t3_layout/catalog.py" && -f "$_t3_layout/catalog.py" && -s "$_t3_layout/catalog.py" && -r "$_t3_layout/catalog.py" && \
              ! -L "$_t3_layout/iot_catalog.json" && -f "$_t3_layout/iot_catalog.json" && -s "$_t3_layout/iot_catalog.json" && -r "$_t3_layout/iot_catalog.json" ]]; then
            return 0
        fi
    done
    return 1
}

#------------------------------------------------------------
# Suppress duplicate nm-applet tray icon.
# linux/nm-applet.desktop (Hidden=true) is distributed to ~/.config/autostart/
# by the API/GitHub sync, overriding the system /etc/xdg/autostart/nm-applet.desktop.
# This function only needs to handle the lxsession side (@nm-applet in autostart).
#------------------------------------------------------------
suppress_nm_applet() {
    # The lxsession profile is LXDE-pi only where raspberrypi-ui-mods is
    # installed; plain Debian's lxde-core calls it LXDE. Hard-coding LXDE-pi made
    # this silently no-op on a straight-Debian client — the `[ -f ]` below just
    # failed, so the duplicate tray icon came back with nothing logged.
    local _profile="LXDE"
    [ -f "/etc/xdg/lxsession/LXDE-pi/autostart" ] && _profile="LXDE-pi"
    local _lxsession_sys="/etc/xdg/lxsession/$_profile/autostart"
    local _lxsession_user="$HOME/.config/lxsession/$_profile/autostart"
    if [ -f "$_lxsession_sys" ]; then
        mkdir -p "$(dirname "$_lxsession_user")"
        if [ ! -f "$_lxsession_user" ]; then
            grep -v 'nm-applet' "$_lxsession_sys" > "$_lxsession_user" || true
        elif grep -q 'nm-applet' "$_lxsession_user"; then
            sed -i '/nm-applet/d' "$_lxsession_user"
        fi
    fi
}

#------------------------------------------------------------
# Remove .desktop autostart entries we used to ship but no longer do.
#
# Deployment was copy-only, so dropping a .desktop from the payload removed it
# from the repo and NOWHERE ELSE — every existing client kept launching it
# forever, and the only fix was touching each box by hand.
#
# Pruning an autostart dir is destructive: it also holds the user's own entries
# and other packages'. So we never delete on "not in payload" alone — a file must
# also be provably OURS:
#   * X-LM-Sim=1  — the marker every .desktop we ship now carries, or
#   * one of LEGACY_OWNED — the names we shipped BEFORE the marker existed, which
#     is what is sitting on the current fleet. Without this, already-deployed
#     files would be unprunable (no marker) and the fix would only work for
#     clients installed after today.
#
#   prune_stale_desktops <dir> <payload_basename>...
#------------------------------------------------------------
LEGACY_OWNED=("journalctl.desktop" "logview.desktop" "startup.desktop" "nm-applet.desktop")

prune_stale_desktops() {
    local _dir="$1"; shift
    local _payload=("$@")
    [ -d "$_dir" ] || return 0

    local _f _base _keep _owned _l
    for _f in "$_dir"/*.desktop; do
        [ -e "$_f" ] || continue
        _base=$(basename "$_f")

        # Still shipped? leave it alone.
        _keep=0
        for _p in "${_payload[@]}"; do
            [ "$_base" = "$_p" ] && { _keep=1; break; }
        done
        [ "$_keep" = "1" ] && continue

        # Not shipped — only remove it if it is ours.
        _owned=0
        grep -q '^X-LM-Sim=1[[:space:]]*$' "$_f" 2>/dev/null && _owned=1
        if [ "$_owned" = "0" ]; then
            for _l in "${LEGACY_OWNED[@]}"; do
                [ "$_base" = "$_l" ] && { _owned=1; break; }
            done
        fi
        [ "$_owned" = "0" ] && continue

        rm -f "$_f" \
            && echo "Removed stale autostart entry $_base (no longer in payload)" | tee -a "$debug" \
            || echo "WARNING: could not remove stale $_base" | tee -a "$debug"
    done
}

#------------------------------------------------------------
# Helper: copy files from a local directory into /usr/local/scripts
# Called after a successful web or SMB sync
#------------------------------------------------------------
copy_local_files() {
    local src_dir="$1"
    # Defer script replacement (scripts, update.sh, VERSION) while a burst needs them stable.
    # Config (kill switch, overrides) is applied regardless, and a deferral returns 3 so no
    # caller reports the scripts as installed.
    if ! _burst_gate_begin; then
        [[ -f "$src_dir/simulation.conf" ]] && cp --remove-destination "$src_dir/simulation.conf" /usr/local/scripts/
        [[ -f "$src_dir/user-overrides.conf" ]] && cp --remove-destination "$src_dir/user-overrides.conf" /usr/local/scripts/user-overrides.conf
        chmod a+r /usr/local/scripts/simulation.conf /usr/local/scripts/user-overrides.conf 2>/dev/null || true
        return 3
    fi
    echo "Copying files from $src_dir..." | tee -a "$debug"
    shopt -s nullglob
    local sh_files=( "$src_dir"/*.sh )
    local txt_files=( "$src_dir"/*.txt )
    local desktop_files=( "$src_dir"/*.desktop )
    local py_files=( "$src_dir"/*.py )
    local conf_files=( "$src_dir"/simulation.conf )

    # /usr/local/scripts is chown root:sim-user chmod 775 — group-writable without
    # sudo. All copies to that directory use plain cp/mv/chmod to avoid sudo
    # password prompts hanging in non-interactive (no-TTY) contexts.
    # sudo is reserved only for system dirs (/etc, /var) that require root.

    # Copy all .sh files except update.sh first — update.sh is copied last so
    # that if bash re-reads this file after the copy it doesn't hit a parse error.
    # Track success: VERSION is only committed if all .sh copies succeed, so a
    # partial failure leaves local VERSION unchanged and the next cycle retries.
    local _copy_ok=true
    for _f in "${sh_files[@]}"; do
        [[ "$(basename "$_f")" == "update.sh" ]] && continue
        if ! cp --remove-destination "$_f" /usr/local/scripts/; then
            echo "ERROR: failed to copy $(basename "$_f") — aborting VERSION commit" | tee -a "$debug" "$log"
            _copy_ok=false
        fi
    done
    # Copy .py helpers (e.g. dhcp_fire.py used by dhcp_fail.sh). Invoked via
    # `python3 <path>` so they only need to be readable; chmod a+rw below.
    for _f in "${py_files[@]}"; do
        if ! cp --remove-destination "$_f" /usr/local/scripts/; then
            echo "ERROR: failed to copy $(basename "$_f") — aborting VERSION commit" | tee -a "$debug" "$log"
            _copy_ok=false
        fi
    done
    # Required: cs_supervise.py must be present in src_dir for IoT Linux.
    if [[ ! -f "$src_dir/cs_supervise.py" ]]; then
        echo "ERROR: cs_supervise.py missing from src_dir — aborting VERSION commit" | tee -a "$debug" "$log"
        _copy_ok=false
    fi
    # Required: rogue_dns_burst_v2.sh must be present in src_dir.
    if [[ ! -f "$src_dir/rogue_dns_burst_v2.sh" ]]; then
        echo "ERROR: rogue_dns_burst_v2.sh missing from src_dir — aborting VERSION commit" | tee -a "$debug" "$log"
        _copy_ok=false
    fi
    # T3 IoT-fleet data: catalog.py + iot_catalog.json are required for IoT.
    # Accept three sibling/root layouts (one must be complete):
    #   $src_dir/../t3/catalog.py + $src_dir/../t3/iot_catalog.json
    #   $src_dir/t3/catalog.py     + $src_dir/t3/iot_catalog.json
    #   $src_dir/catalog.py        + $src_dir/iot_catalog.json
    _t3_found=false
    for _layout in "$src_dir/../t3" "$src_dir/t3" "$src_dir"; do
        if [[ -f "$_layout/catalog.py" && -f "$_layout/iot_catalog.json" ]]; then
            _t3_found=true
            for _iot in "$_layout/catalog.py" "$_layout/iot_catalog.json"; do
                cp --remove-destination "$_iot" /usr/local/scripts/ || {
                    echo "ERROR: failed to copy $(basename "$_iot") — aborting VERSION commit" | tee -a "$debug" "$log"
                    _copy_ok=false
                }
            done
            break
        fi
    done
    if [[ "$_t3_found" != true ]]; then
        echo "ERROR: required T3 files (catalog.py + iot_catalog.json) missing from any layout — aborting VERSION commit" | tee -a "$debug" "$log"
        _copy_ok=false
    fi
    # .json data files that arrive by NAME in src_dir (the API/content-hash tier
    # downloads iot_catalog.json into tmp_web via /api/scripts/list). The local-
    # install/GitHub tiers get it from the t3 sibling above instead.
    # Track per-file cp failures so a missing JSON does not silently succeed.
    local json_files=( "$src_dir"/*.json )
    if (( ${#json_files[@]} )); then
        for _j in "${json_files[@]}"; do
            cp --remove-destination "$_j" /usr/local/scripts/ || {
                echo "ERROR: failed to copy $(basename "$_j") — aborting VERSION commit" | tee -a "$debug" "$log"
                _copy_ok=false
            }
        done
    fi
    # Never copy kill_switch.txt — gkill_switch is always fetched live at runtime
    local filtered_txt=()
    for _t in "${txt_files[@]}"; do
        [[ "$(basename "$_t")" == "kill_switch.txt" ]] && continue
        filtered_txt+=("$_t")
    done
    for _t in "${filtered_txt[@]}"; do
        cp --remove-destination "$_t" /usr/local/scripts/ || {
            echo "ERROR: failed to copy $(basename "$_t") — aborting VERSION commit" | tee -a "$debug" "$log"
            _copy_ok=false
        }
    done
    # Deploy .desktop files to the user autostart dir (~/.config/autostart/).
    # LXDE/Pi OS reads both /etc/xdg/autostart/ (system, root-owned) and
    # ~/.config/autostart/ (user, no sudo needed). User dir takes precedence,
    # so updates land here without requiring sudo cp to the system dir.
    _user_autostart="$HOME/.config/autostart"
    mkdir -p "$_user_autostart"
    _payload_names=()
    for _d in "${desktop_files[@]}"; do
        _dname=$(basename "$_d")
        _payload_names+=("$_dname")
        cp -f "$_d" "$_user_autostart/$_dname" \
            && echo "Updated $_dname" | tee -a "$debug" \
            || echo "WARNING: could not update $_dname" | tee -a "$debug"
    done
    # Only prune when the payload actually carried .desktop files. An empty list
    # means a truncated or failed sync, not "we removed them all" — pruning on
    # that would strip every autostart window off the client on a transient
    # fetch failure, and nothing would put them back until the next good sync.
    if (( ${#_payload_names[@]} )); then
        prune_stale_desktops "$_user_autostart" "${_payload_names[@]}"
        # Installs before the user-dir switch dropped copies in the system dir;
        # a stale entry there still autostarts even once the user copy is gone.
        [ -w /etc/xdg/autostart ] && prune_stale_desktops /etc/xdg/autostart "${_payload_names[@]}"
    fi
    suppress_nm_applet
    (( ${#conf_files[@]} )) && cp --remove-destination "${conf_files[@]}" /usr/local/scripts/

    if [[ -f "$src_dir/user-overrides.conf" ]]; then
        cp --remove-destination "$src_dir/user-overrides.conf" /usr/local/scripts/user-overrides.conf
    fi

    # System config files — these dirs are root-owned, sudo required.
    # Reload rsyslog only when the file actually changed, so the newly
    # distributed config takes effect immediately instead of waiting for the
    # next reboot (imfile tail of sim.log → syslog forwarding).
    if [[ -f "$src_dir/10-rsyslog.conf" ]]; then
        if ! cmp -s "$src_dir/10-rsyslog.conf" /etc/rsyslog.d/10-rsyslog.conf 2>/dev/null; then
            if sudo -n cp "$src_dir/10-rsyslog.conf" /etc/rsyslog.d/10-rsyslog.conf 2>/dev/null; then
                sudo -n systemctl restart rsyslog 2>/dev/null || \
                    sudo -n pkill -HUP rsyslogd 2>/dev/null || \
                    echo "WARNING: rsyslog.conf updated but reload failed (no sudo)" | tee -a "$debug"
            else
                echo "WARNING: could not update rsyslog.conf (no sudo)" | tee -a "$debug"
            fi
        fi
    fi
    # Deploy polkit rule to suppress NM graphical auth dialogs
    if [[ -f "$src_dir/50-client-sim-nm.rules" ]]; then
        sudo -n mkdir -p /etc/polkit-1/rules.d 2>/dev/null
        sudo -n cp "$src_dir/50-client-sim-nm.rules" /etc/polkit-1/rules.d/50-client-sim-nm.rules 2>/dev/null || \
            echo "WARNING: could not update polkit rules (no sudo)" | tee -a "$debug"
    fi
    # update.sh: atomic inode swap (cp to .new + mv) instead of cp-in-place.
    # cp truncates the existing file in place (same inode); bash has that inode
    # open and reads garbled content as the new bytes stream in. mv replaces
    # the directory entry atomically — bash keeps the old fd and finishes reading
    # the old content cleanly, then the next `source update.sh` gets the new file.
    # This runs BEFORE the VERSION commit and folds its result into _copy_ok so a
    # failed update.sh copy blocks the VERSION bump — otherwise the box would be
    # stuck on the old update.sh while claiming the new version.
    if [[ -f "$src_dir/update.sh" ]]; then
        if ! { cp "$src_dir/update.sh" /usr/local/scripts/update.sh.new \
                && chmod a+rx /usr/local/scripts/update.sh.new \
                && mv -f /usr/local/scripts/update.sh.new /usr/local/scripts/update.sh; }; then
            echo "ERROR: failed to copy update.sh — aborting VERSION commit" | tee -a "$debug" "$log"
            _copy_ok=false
        fi
    fi
    # Only commit VERSION if all .sh copies (including update.sh) succeeded —
    # ensures next update cycle retries the full sync rather than treating a
    # partial copy as complete.
    if [[ "$_copy_ok" == true && -f "$src_dir/VERSION" ]]; then
        cp "$src_dir/VERSION" /usr/local/scripts/VERSION.new \
            && mv -f /usr/local/scripts/VERSION.new /usr/local/scripts/VERSION \
            || { echo "ERROR: VERSION commit failed" | tee -a "$debug" "$log"; _copy_ok=false; }
    elif [[ -f "$src_dir/VERSION" ]]; then
        echo "Skipping VERSION commit — one or more script copies failed" | tee -a "$debug" "$log"
    fi
    chmod a+rx /usr/local/scripts/*.sh 2>/dev/null || true
    chmod a+rx /usr/local/scripts/*.py 2>/dev/null || true
    chmod a+rw "$log" "$debug" 2>/dev/null || true
    # Verify required payload is present in /usr/local/scripts; if not, gate
    # _copy_ok and do not clear update.pending so the next cycle retries.
    if [[ "$_copy_ok" == true ]]; then
        if ! _required_payload_present /usr/local/scripts; then
            _copy_ok=false
        fi
    fi
    if [[ "$_copy_ok" == true ]]; then _burst_gate_end ok; return 0; fi
    _burst_gate_end
    return 1
}

#------------------------------------------------------------
# Helper: check if the web server API is genuinely up
# Step 1 - TCP port reachable (rules out ICMP-only responses and dead IPs)
# Step 2 - HTTP 200 + JSON body contains "status":"ok"
# Ping is intentionally NOT used; a pingable IP does not mean the API is up.
#------------------------------------------------------------
check_api_up() {
    local url="$1"
    # Parse host and port from URL (http://host:port[/path])
    local host port
    host=$(echo "$url" | sed -E 's|https?://([^:/]+).*|\1|')
    port=$(echo "$url" | sed -E 's|https?://[^:]+:([0-9]+).*|\1|')
    [[ -z "$port" ]] && port=80

    # server_url comes from the served simulation.conf: accept only a plain
    # host name or IPv4 address and a numeric port, and pass them to the
    # child shell as arguments, never as part of its program text.
    if [[ ! "$host" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ || ! "$port" =~ ^[0-9]{1,5}$ ]]; then
        echo "server_url host/port is not valid — API is DOWN" | tee -a "$debug" "$log"
        return 1
    fi

    echo "Checking TCP $host:$port ..." | tee -a "$debug"
    if ! timeout 3 bash -c 'cat < /dev/null > "/dev/tcp/$1/$2"' _ "$host" "$port" 2>/dev/null; then
        echo "TCP port $port on $host is not open — API is DOWN" | tee -a "$debug" "$log"
        return 1
    fi

    echo "TCP open. Checking HTTP response..." | tee -a "$debug"
    local tmp
    tmp=$(mktemp)
    local http_code
    http_code=$(curl -sS --max-time 5 -o "$tmp" -w "%{http_code}" "$url/api/health" 2>/dev/null)
    local body
    body=$(cat "$tmp")
    rm -f "$tmp"

    if [[ "$http_code" != "200" ]]; then
        echo "HTTP check failed (code: $http_code) — API is DOWN" | tee -a "$debug" "$log"
        return 1
    fi
    if ! echo "$body" | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
        echo "HTTP 200 but body missing status:ok — API is DOWN" | tee -a "$debug" "$log"
        return 1
    fi

    echo "API confirmed UP" | tee -a "$debug"
    return 0
}

# Snapshot simulation.sh before any update. If THIS run replaces it, we re-exec
# the running loop into the new code at the end (no reboot, no sudo). Because
# update.sh is SOURCED fresh by simulation.sh's loop every pass, this recovery
# runs even inside a client still executing an OLD simulation.sh — which is how a
# box stuck on stale code (its scheduled reboot silently failed) gets unstuck the
# next time scripts sync. The sub-sims + config are re-read live, so only
# simulation.sh needs this.
_pre_simsh=$(md5sum /usr/local/scripts/simulation.sh 2>/dev/null | awk '{print $1}')

#============================================================
# Config sync from the spoke — ALWAYS, independent of the script update tier
#============================================================
# The [username] engine/quota assignments are injected by the spoke at
# /api/config serve time; they live ONLY on the spoke, never in GitHub. Tier 1
# below pulls the config when web_server=on — but a web_server=off client updates
# its SCRIPTS from GitHub (Tier 2) and would then NEVER receive its engine
# assignment. So pull the config from the spoke here whenever Tier 1 won't.
if [[ "$web_server" != "on" && -n "$server_url" ]] && check_api_up "$server_url"; then
    echo "Config sync from spoke ($server_url) — web_server off, pulling /api/config anyway" | tee -a "$debug" "$log"
    _cfg_tmp=$(mktemp)
    _cfg_code=$(curl -sS --max-time 10 -o "$_cfg_tmp" -w "%{http_code}" \
        "$server_url/api/config?hostname=$(hostname)" 2>/dev/null)
    if [[ "$_cfg_code" == "200" && -s "$_cfg_tmp" ]]; then
        if ! diff -q "$_cfg_tmp" /usr/local/scripts/simulation.conf >/dev/null 2>&1; then
            echo "simulation.conf changed (spoke) — updating" | tee -a "$debug" "$log"
            mv -f -- "$_cfg_tmp" /usr/local/scripts/simulation.conf
            # mktemp creates 0600; mv preserves it. The sim/dashboard scripts run
            # unprivileged, so make the config world-readable or they can't parse it.
            chmod a+r /usr/local/scripts/simulation.conf 2>/dev/null || true
        else
            rm -f "$_cfg_tmp"
        fi
    else
        echo "Config fetch failed (code: $_cfg_code) — keeping existing" | tee -a "$debug"
        rm -f "$_cfg_tmp"
    fi
    # Human per-user pins (user-overrides.conf) — 404 is acceptable.
    _ov_tmp=$(mktemp)
    _ov_code=$(curl -sS --max-time 10 -o "$_ov_tmp" -w "%{http_code}" \
        "$server_url/api/config/overrides" 2>/dev/null)
    if [[ "$_ov_code" == "200" && -s "$_ov_tmp" ]] && ! diff -q "$_ov_tmp" /usr/local/scripts/user-overrides.conf >/dev/null 2>&1; then
        mv -f -- "$_ov_tmp" /usr/local/scripts/user-overrides.conf
        chmod a+r /usr/local/scripts/user-overrides.conf 2>/dev/null || true
    else
        rm -f "$_ov_tmp"
    fi
fi

#============================================================
# TIER 1 — Web Server
#============================================================
echo "Updating Scripts" | tee -a "$debug" "$log"

if [[ "$web_server" == "on" && -n "$server_url" ]]; then
    echo "Tier 1: Trying Web Server ($server_url)..." | tee -a "$debug"

    if check_api_up "$server_url"; then
        # Sync decision by CONTENT HASH (per-file sha256 manifest) — the robust
        # replacement for the monotonic VERSION gate. Falls back to the legacy
        # VERSION compare ONLY for an old spoke with no manifest endpoint.
        _decision=$(_scripts_sync_decision "$server_url")
        if [[ "$_decision" == "unknown" ]]; then
            local_ver=$(cat /usr/local/scripts/VERSION 2>/dev/null | tr -d '[:space:]')
            remote_ver=$(curl -sS --max-time 5 \
                "$server_url/api/scripts/linux/VERSION" 2>/dev/null | tr -d '[:space:]')
            echo "manifest unavailable — VERSION fallback: local=$local_ver remote=$remote_ver" | tee -a "$debug"
            if [[ -z "$remote_ver" ]]; then _decision="skip"
            elif [[ "$(_version_cmp "$remote_ver" "$local_ver")" == "equal" ]]; then _decision="same"
            else _decision="changed"; fi
        else
            echo "content-hash sync decision: $_decision" | tee -a "$debug"
        fi
        if [[ "$_decision" == "skip" ]]; then
            echo "remote VERSION empty — skipping sync" | tee -a "$debug" "$log"
        elif [[ "$_decision" == "same" ]]; then
            echo "Already up to date (v$local_ver) — checking for config changes..." | tee -a "$debug" "$log"
            # Only clear update.pending if the required payload is present.
            # If payload is missing, keep pending and still fetch config.
            if _required_payload_present /usr/local/scripts; then
                rm -f "$_UPD_DIR/update.pending" 2>/dev/null   # scripts already current
            fi
            # Scripts are current, but simulation.conf may have changed independently.
            # Always fetch and apply it so kill_switch / other config tweaks propagate
            # without requiring a full script version bump.
            _cfg_tmp=$(mktemp)
            _cfg_code=$(curl -sS --max-time 10 \
                -o "$_cfg_tmp" \
                -w "%{http_code}" \
                "$server_url/api/config?hostname=$(hostname)" 2>/dev/null)
            if [[ "$_cfg_code" == "200" && -s "$_cfg_tmp" ]]; then
                if ! diff -q "$_cfg_tmp" /usr/local/scripts/simulation.conf >/dev/null 2>&1; then
                    echo "simulation.conf changed — updating" | tee -a "$debug" "$log"
                    # Atomic write: mv is atomic on the same filesystem, prevents
                    # simulation.sh reading a partial file during rapid_update cycles
                    mv -f -- "$_cfg_tmp" /usr/local/scripts/simulation.conf
                    chmod a+r /usr/local/scripts/simulation.conf 2>/dev/null || true
                else
                    echo "simulation.conf unchanged" | tee -a "$debug"
                fi
            else
                echo "Config fetch failed (code: $_cfg_code) — keeping existing" | tee -a "$debug"
            fi
            rm -f "$_cfg_tmp"

            # Also always fetch user-overrides.conf — it can change without a version bump.
            _ov_tmp=$(mktemp)
            _ov_code=$(curl -sS --max-time 10 \
                -o "$_ov_tmp" \
                -w "%{http_code}" \
                "$server_url/api/config/overrides" 2>/dev/null)
            if [[ "$_ov_code" == "200" && -s "$_ov_tmp" ]]; then
                if ! diff -q "$_ov_tmp" /usr/local/scripts/user-overrides.conf >/dev/null 2>&1; then
                    echo "user-overrides.conf changed — updating" | tee -a "$debug" "$log"
                    mv -f -- "$_ov_tmp" /usr/local/scripts/user-overrides.conf
                    chmod a+r /usr/local/scripts/user-overrides.conf 2>/dev/null || true
                else
                    echo "user-overrides.conf unchanged" | tee -a "$debug"
                fi
            else
                echo "user-overrides.conf not available (code: $_ov_code) — keeping existing" | tee -a "$debug"
                rm -f "$_ov_tmp"
            fi

            source_found=true
        else
            # Scripts differ from the spoke (content-hash mismatch, or the VERSION
            # fallback saw a difference in EITHER direction) — sync. Downgrades/
            # resets/rollbacks land too; the served build is authoritative.
            echo "Scripts differ from spoke — syncing (${local_ver:+local v$local_ver → }served)..." | tee -a "$debug" "$log"
            tmp_web=$(mktemp -d)
            sync_ok=true

            # Pull simulation.conf with hostname-specific overrides
            http_code=$(curl -sS --max-time 10 \
                -o "$tmp_web/simulation.conf" \
                -w "%{http_code}" \
                "$server_url/api/config?hostname=$(hostname)" 2>/dev/null)
            if [[ "$http_code" != "200" || ! -s "$tmp_web/simulation.conf" ]]; then
                echo "Config download failed (code: $http_code)" | tee -a "$debug" "$log"
                sync_ok=false
            fi

            # Pull user-overrides.conf (404 is acceptable — file may not exist in repo)
            if [[ "$sync_ok" == true ]]; then
                ov_code=$(curl -sS --max-time 10 \
                    -o "$tmp_web/user-overrides.conf" \
                    -w "%{http_code}" \
                    "$server_url/api/config/overrides" 2>/dev/null)
                if [[ "$ov_code" != "200" ]]; then
                    echo "user-overrides.conf not available (code: $ov_code) — skipping" | tee -a "$debug"
                    rm -f "$tmp_web/user-overrides.conf"
                fi
            fi

            # Pull script list and download each file
            if [[ "$sync_ok" == true ]]; then
                script_list=$(curl -sS --max-time 10 \
                    "$server_url/api/scripts/list?platform=linux" 2>/dev/null)
                if [[ -z "$script_list" ]]; then
                    echo "Script list empty or unreachable — falling through" | tee -a "$debug" "$log"
                    sync_ok=false
                else
                    for fname in $(echo "$script_list" | tr -d '[]"' | tr ',' '\n' | tr -d ' '); do
                        [[ -z "$fname" ]] && continue
                        if ! _safe_script_name "$fname"; then
                            echo "Skipping unsafe script name from spoke: ${fname//[^A-Za-z0-9._\/-]/?}" | tee -a "$debug" "$log"
                            continue
                        fi
                        fcode=$(curl -sS --max-time 15 \
                            -o "$tmp_web/$fname" \
                            -w "%{http_code}" \
                            "$server_url/api/scripts/linux/$fname" 2>/dev/null)
                        if [[ "$fcode" != "200" ]]; then
                            echo "Failed to download $fname (code: $fcode)" | tee -a "$debug" "$log"
                            sync_ok=false
                            break
                        fi
                    done
                fi
            fi

            if [[ "$sync_ok" == true ]]; then
                echo "Web server download succeeded" | tee -a "$debug" "$log"
                copy_local_files "$tmp_web"; _cl_rc=$?
                case $_cl_rc in
                    0) echo "Web server sync succeeded" | tee -a "$debug" "$log" ;;
                    3) echo "Web server sync: scripts deferred (update pending); config applied" | tee -a "$debug" "$log" ;;
                    *) echo "Web server sync: script copy FAILED (update pending)" | tee -a "$debug" "$log" ;;
                esac
                # Persist a copy of API-downloaded files as a local fallback cache.
                # Prevents an older GitHub version from clobbering API-customised
                # scripts and configs (e.g. per-device simulation.conf) when the
                # API is temporarily unavailable on the next boot.
                API_CACHE="/usr/local/scripts/.api-cache"
                mkdir -p "$API_CACHE"
                cp -r "$tmp_web"/. "$API_CACHE/"
                # Cached scripts get executed later — never leave them
                # world-writable. Dir 755; .sh readable+executable, others
                # readable; strip group/other write from every cached file.
                chmod 755 "$API_CACHE"
                find "$API_CACHE" -type f -name "*.sh" -exec chmod a+rx {} +
                find "$API_CACHE" -type f ! -name "*.sh" -exec chmod a+r {} +
                find "$API_CACHE" -type f -exec chmod go-w {} +
                echo "API cache updated at $API_CACHE" | tee -a "$debug"
                # Also copy API files into the local git repo clone so that the
                # GitHub fallback tier finds the latest version already in place
                # and doesn't overwrite per-device configs with template versions.
                _repo_linux=~/client-sim/linux
                _repo_configs=~/client-sim/configs
                if [[ -d "$_repo_linux" ]]; then
                    cp "$tmp_web"/*.sh  "$_repo_linux/" 2>/dev/null || true
                    cp "$tmp_web"/*.txt "$_repo_linux/" 2>/dev/null || true
                    [[ -f "$tmp_web/VERSION" ]] && cp "$tmp_web/VERSION" "$_repo_linux/VERSION"
                    echo "Local git repo linux/ updated from API" | tee -a "$debug"
                fi
                if [[ -d "$_repo_configs" && -f "$tmp_web/simulation.conf" ]]; then
                    cp "$tmp_web/simulation.conf" "$_repo_configs/simulation.conf"
                    echo "Local git repo configs/ updated from API" | tee -a "$debug"
                fi
                source_found=true
            else
                echo "Web server reachable but sync incomplete — falling through" | tee -a "$debug" "$log"
            fi
            rm -rf "$tmp_web"
        fi
    else
        echo "Web server unreachable — skipping Tier 1" | tee -a "$debug" "$log"
    fi
fi

#============================================================
# TIER 2 — Local API Cache (last successful API download)
# Used when API is unavailable. Prevents falling back to a
# potentially older GitHub/SMB version when the API was the
# source of truth for scripts and per-device configs.
#============================================================
API_CACHE="/usr/local/scripts/.api-cache"
if [[ "$source_found" == false && "$web_server" == "on" && -f "$API_CACHE/VERSION" ]]; then
    echo "Tier 2: Trying local API cache ($API_CACHE)..." | tee -a "$debug"
    cache_ver=$(cat "$API_CACHE/VERSION" 2>/dev/null | tr -d '[:space:]')
    local_ver=$(cat /usr/local/scripts/VERSION 2>/dev/null | tr -d '[:space:]')
    echo "Cache version: $cache_ver  Installed: $local_ver" | tee -a "$debug"
    if [[ -n "$cache_ver" && "$cache_ver" == "$local_ver" ]]; then
        echo "Already running cached version (v$cache_ver) — no update needed" | tee -a "$debug" "$log"
        source_found=true
    elif [[ -n "$cache_ver" ]]; then
        echo "Applying cached API files (v$local_ver → v$cache_ver)..." | tee -a "$debug" "$log"
        copy_local_files "$API_CACHE" || echo "API cache apply not complete (rc=$?); update pending, will retry" | tee -a "$debug" "$log"
        source_found=true
    fi
fi

#============================================================
# TIER 3 — GitHub
#============================================================
if [[ "$source_found" == false && "$github_repo" == "on" ]]; then
    echo "Tier 3: Trying GitHub ($repo_location)..." | tee -a "$debug"
    cd ~ || { echo "WARNING: Failed to cd to home directory" | tee -a "$debug"; _return_or_exit 1; }
    repo_dir="client-sim"
    shopt -s nullglob

    if [[ -d "$repo_dir" && ! -d "$repo_dir/.git" ]]; then
        echo "Directory exists but is not a git repo. Removing..." | tee -a "$debug"
        rm -rf "$repo_dir"
    fi
    if [[ ! -d "$repo_dir" ]]; then
        echo "Cloning repository..." | tee -a "$debug"
        git clone "$repo_location" "$repo_dir" || { echo "ERROR: Clone failed" | tee -a "$debug" "$log"; }
    fi

    if cd "$repo_dir" 2>/dev/null; then
        current_remote=$(git remote get-url origin 2>/dev/null || echo "")
        if [[ "$current_remote" != "$repo_location" ]]; then
            echo "Remote URL mismatch. Fixing..." | tee -a "$debug" "$log"
            git remote set-url origin "$repo_location"
        fi

        if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            echo "Repo corrupted. Re-cloning..." | tee -a "$debug" "$log"
            cd ~
            rm -rf "$repo_dir"
            git clone "$repo_location" "$repo_dir"
            cd "$repo_dir" || { echo "ERROR: Cannot enter repo" | tee -a "$debug" "$log"; }
        fi

        git config --global http.connectTimeout 5
        git config http.lowSpeedLimit 100
        git config http.lowSpeedTime 30
        git config http.maxRequests 2
        git config pull.rebase true
        git fetch origin

        if git show-ref --verify --quiet "refs/heads/$repo_branch"; then
            git switch "$repo_branch"
        elif git ls-remote --exit-code --heads origin "$repo_branch" >/dev/null 2>&1; then
            git switch -c "$repo_branch" "origin/$repo_branch"
        else
            echo "ERROR: Branch '$repo_branch' not found" | tee -a "$debug" "$log"
        fi

        git reset --hard "origin/$repo_branch"

        # git reset --hard wipes any files Tier 1 seeded into this clone from the
        # API cache (latest scripts + per-device configs). Re-apply the cached
        # copies over the freshly reset repo so the GitHub fallback uses the
        # API-current versions and doesn't clobber per-device simulation.conf
        # with the repo template.
        API_CACHE="/usr/local/scripts/.api-cache"
        api_reseed_ok=true
        if [[ -d "$API_CACHE" ]]; then
            echo "Re-seeding repo from API cache after reset..." | tee -a "$debug"
            # Required: cs_supervise.py must be present in API_CACHE.
            if [[ ! -f "$API_CACHE/cs_supervise.py" ]]; then
                echo "ERROR: API_CACHE/cs_supervise.py missing — re-seed fails" | tee -a "$debug" "$log"
                api_reseed_ok=false
            fi
            # Required: rogue_dns_burst_v2.sh must be present in API_CACHE.
            if [[ ! -f "$API_CACHE/rogue_dns_burst_v2.sh" ]]; then
                echo "ERROR: API_CACHE/rogue_dns_burst_v2.sh missing — re-seed fails" | tee -a "$debug" "$log"
                api_reseed_ok=false
            fi
            # T3 payload: check API_CACHE/t3/ or API_CACHE root for catalog files.
            _t3_ok=false
            if [[ -f "$API_CACHE/t3/catalog.py" && -f "$API_CACHE/t3/iot_catalog.json" ]]; then
                cp --remove-destination "$API_CACHE/t3/catalog.py" linux/catalog.py 2>/dev/null || api_reseed_ok=false
                cp --remove-destination "$API_CACHE/t3/iot_catalog.json" linux/iot_catalog.json 2>/dev/null || api_reseed_ok=false
                _t3_ok=true
            elif [[ -f "$API_CACHE/catalog.py" && -f "$API_CACHE/iot_catalog.json" ]]; then
                cp --remove-destination "$API_CACHE/catalog.py" linux/catalog.py 2>/dev/null || api_reseed_ok=false
                cp --remove-destination "$API_CACHE/iot_catalog.json" linux/iot_catalog.json 2>/dev/null || api_reseed_ok=false
                _t3_ok=true
            fi
            if [[ "$_t3_ok" != true ]]; then
                echo "ERROR: T3 payload missing from API_CACHE — re-seed fails" | tee -a "$debug" "$log"
                api_reseed_ok=false
            fi
            [[ -f "$API_CACHE/simulation.conf" && -d configs ]] && \
                { cp "$API_CACHE/simulation.conf" configs/simulation.conf 2>/dev/null || api_reseed_ok=false; }
            if [[ -d linux ]]; then
                shopt -s nullglob
                for _reseed in "$API_CACHE"/*.sh "$API_CACHE"/*.txt "$API_CACHE"/*.py; do
                    [[ -f "$_reseed" ]] && { cp "$_reseed" linux/ 2>/dev/null || api_reseed_ok=false; }
                done
                unset _reseed
                [[ -f "$API_CACHE/VERSION" ]] && \
                    { cp "$API_CACHE/VERSION" linux/VERSION 2>/dev/null || api_reseed_ok=false; }
            fi
        fi
        if [[ "$api_reseed_ok" != true ]]; then
            echo "ERROR: API-cache re-seed FAILED (update pending)" | tee -a "$debug" "$log"
            touch "$_UPD_DIR/update.pending" 2>/dev/null || true
            source_found=true
            api_reseed_failed=true
        else
            api_reseed_failed=false
        fi

        # Version check before copying — skip if already at this version
        local_ver=$(cat /usr/local/scripts/VERSION 2>/dev/null | tr -d '[:space:]')
        remote_ver=$(cat linux/VERSION 2>/dev/null | tr -d '[:space:]')
        echo "Version check: local=$local_ver remote=$remote_ver" | tee -a "$debug"
        _vcmp=""
        [[ -n "$remote_ver" ]] && _vcmp=$(_version_cmp "$remote_ver" "$local_ver")
        if [[ "${api_reseed_failed:-false}" == true ]]; then
            # Re-seed failed: do not run version branches (equal/different/burst)
            # that could rm update.pending or copy from GitHub.
            echo "Re-seed failed — skipping version branches; update.pending remains" | tee -a "$debug" "$log"
            source_found=true
        elif [[ -z "$remote_ver" ]]; then
            echo "remote VERSION empty — skipping sync" | tee -a "$debug" "$log"
        elif [[ "$_vcmp" == "equal" ]]; then
            echo "Already up to date (v$local_ver) — checking for config changes..." | tee -a "$debug" "$log"
            # Scripts are current but configs/ may have changed. Always apply
            # simulation.conf (and user-overrides.conf) so config tweaks like
            # kill_switch propagate without requiring a script version bump.
            [[ -f "configs/simulation.conf" ]]     && cp --remove-destination "configs/simulation.conf"     /usr/local/scripts/simulation.conf
            [[ -f "configs/user-overrides.conf" ]]  && cp --remove-destination "configs/user-overrides.conf"  /usr/local/scripts/user-overrides.conf
            # Only clear update.pending if the required payload is present.
            # If payload is missing, keep pending and still apply config.
            # Try the complete payload first (linux/ cs/worker + T3 pair).
            _payload_ok=false
            if _required_payload_present "linux" source_clone; then
                _payload_ok=true
            fi
            # If complete payload is missing, fall back to the sibling t3
            # layout at repo_root: t3/catalog.py + iot_catalog.json AND
            # linux/ cs/worker (cs_supervise.py + rogue_dns_burst_v2.sh).
            if [[ "$_payload_ok" != true ]]; then
                _sibling_t3_ok=false
                if [[ -f "t3/catalog.py" && -f "t3/iot_catalog.json" ]]; then
                    _sibling_t3_ok=true
                fi
                if [[ "$_sibling_t3_ok" == true && \
                      -f "linux/cs_supervise.py" && \
                      -f "linux/rogue_dns_burst_v2.sh" ]]; then
                    _payload_ok=true
                fi
            fi
            # Additionally check live /usr/local/scripts payload before clearing pending.
            _live_ok=false
            if _required_payload_present /usr/local/scripts; then
                _live_ok=true
            fi
            if [[ "$_payload_ok" == true && "$_live_ok" == true ]]; then
                rm -f "$_UPD_DIR/update.pending" 2>/dev/null
            else
                echo "WARNING: required payload missing — keeping update.pending" | tee -a "$debug" "$log"
                touch "$_UPD_DIR/update.pending" 2>/dev/null || true
            fi
            source_found=true
        elif ! _burst_gate_begin; then
            # Scripts wait; config (kill switch, overrides) never does.
            [[ -f "configs/simulation.conf" ]]     && cp --remove-destination "configs/simulation.conf"     /usr/local/scripts/simulation.conf
            [[ -f "configs/user-overrides.conf" ]] && cp --remove-destination "configs/user-overrides.conf" /usr/local/scripts/user-overrides.conf
            echo "GitHub sync deferred: script replacement waits for the burst (update pending); config applied" | tee -a "$debug" "$log"
            source_found=true
        else
            # Sync on ANY difference (newer OR older) — see the web tier above:
            # a reset/rollback to a lower served VERSION must be applied.
            echo "Version differs (local $local_ver → served $remote_ver) — copying files..." | tee -a "$debug" "$log"
            _gh_ok=true
            if cd linux 2>/dev/null; then
                shopt -s nullglob
                desktop_files=( *.desktop )
                sh_files=( *.sh )
                txt_files=( *.txt )
                py_files=( *.py )
                if [[ -f "10-rsyslog.conf" ]] && ! cmp -s "10-rsyslog.conf" /etc/rsyslog.d/10-rsyslog.conf 2>/dev/null; then
                    sudo -n cp 10-rsyslog.conf /etc/rsyslog.d/10-rsyslog.conf 2>/dev/null && \
                        { sudo -n systemctl restart rsyslog 2>/dev/null || sudo -n pkill -HUP rsyslogd 2>/dev/null || true; }
                fi
                # Deploy .desktop files to user autostart dir (no sudo needed)
                _user_autostart="$HOME/.config/autostart"
                mkdir -p "$_user_autostart"
                for _d in "${desktop_files[@]}"; do
                    cp -f "$_d" "$_user_autostart/$_d" \
                        && echo "Updated $_d" | tee -a "$debug" \
                        || echo "WARNING: could not deploy $_d to autostart" | tee -a "$debug"
                done
                # Same prune as the web path — this dir glob is already relative,
                # so the names ARE the payload basenames. Skip on an empty list
                # (failed sync), never strip the client's windows on a bad fetch.
                if (( ${#desktop_files[@]} )); then
                    prune_stale_desktops "$_user_autostart" "${desktop_files[@]}"
                    [ -w /etc/xdg/autostart ] && prune_stale_desktops /etc/xdg/autostart "${desktop_files[@]}"
                fi
                # Copy all .sh except update.sh first; update.sh copied last
                for _f in "${sh_files[@]}"; do
                    [[ "$_f" == "update.sh" ]] && continue
                    cp --remove-destination "$_f" /usr/local/scripts/ || _gh_ok=false
                done
                # Never copy kill_switch.txt — gkill_switch always fetched live
                _filtered_txt=()
                for _t in "${txt_files[@]}"; do
                    [[ "$_t" == "kill_switch.txt" ]] && continue
                    _filtered_txt+=("$_t")
                done
                for _t in "${_filtered_txt[@]}"; do
                    cp --remove-destination "$_t" /usr/local/scripts/ || _gh_ok=false
                done
                for _f in "${py_files[@]}"; do
                    cp --remove-destination "$_f" /usr/local/scripts/ || _gh_ok=false
                done
                chmod a+rx /usr/local/scripts/*.py 2>/dev/null || true
                cd ..
                # Required: cs_supervise.py and rogue_dns_burst_v2.sh must be
                # present in linux/ before deployment; missing files gate.
                if [[ ! -f "linux/cs_supervise.py" ]]; then
                    echo "ERROR: linux/cs_supervise.py missing — aborting GitHub sync" | tee -a "$debug" "$log"
                    _gh_ok=false
                fi
                if [[ ! -f "linux/rogue_dns_burst_v2.sh" ]]; then
                    echo "ERROR: linux/rogue_dns_burst_v2.sh missing — aborting GitHub sync" | tee -a "$debug" "$log"
                    _gh_ok=false
                fi
                # T3 IoT-fleet data: catalog.py + iot_catalog.json are required.
                # Accept all three layouts: t3/ (sibling), linux/t3/ (nested), linux/ (root).
                _gh_t3_found=false
                for _gh_t3_layout in "t3" "linux/t3" "linux"; do
                    if [[ -f "$_gh_t3_layout/catalog.py" && -f "$_gh_t3_layout/iot_catalog.json" ]]; then
                        _gh_t3_found=true
                        for _gh_t3 in "$_gh_t3_layout/catalog.py" "$_gh_t3_layout/iot_catalog.json"; do
                            cp --remove-destination "$_gh_t3" /usr/local/scripts/ || {
                                echo "ERROR: failed to copy $_gh_t3 — aborting GitHub sync" | tee -a "$debug" "$log"
                                _gh_ok=false
                            }
                        done
                        break
                    fi
                done
                if [[ "$_gh_t3_found" != true ]]; then
                    echo "ERROR: required T3 files (catalog.py + iot_catalog.json) missing from any GitHub layout — aborting GitHub sync" | tee -a "$debug" "$log"
                    _gh_ok=false
                fi
            else
                echo "WARNING: linux directory not found" | tee -a "$debug"
                _gh_ok=false
            fi

            if cd configs 2>/dev/null; then
                [[ -f "simulation.conf" ]]     && cp --remove-destination simulation.conf     /usr/local/scripts/simulation.conf
                [[ -f "user-overrides.conf" ]] && cp --remove-destination user-overrides.conf /usr/local/scripts/user-overrides.conf
                cd ..
            else
                echo "WARNING: configs directory not found" | tee -a "$debug"
            fi

            # update.sh: atomic mv to avoid bash re-read corruption (same fix as copy_local_files)
            if [[ -f "linux/update.sh" ]]; then
                cp linux/update.sh /usr/local/scripts/update.sh.new \
                    && chmod a+rx /usr/local/scripts/update.sh.new \
                    && mv -f /usr/local/scripts/update.sh.new /usr/local/scripts/update.sh \
                    || _gh_ok=false
            fi
            # VERSION is committed last, only when every script copy succeeded, so a partial
            # copy is retried and update.pending stays until it is verified.
            if [[ "$_gh_ok" == true && -f "linux/VERSION" ]]; then
                cp linux/VERSION /usr/local/scripts/VERSION.new \
                    && mv -f /usr/local/scripts/VERSION.new /usr/local/scripts/VERSION || _gh_ok=false
            fi
            chmod a+rx /usr/local/scripts/*.sh 2>/dev/null || true
            if [[ "$_gh_ok" == true ]]; then
                # Verify required payload is present in /usr/local/scripts;
                # if not, gate _gh_ok and do not clear update.pending.
                if ! _required_payload_present /usr/local/scripts; then
                    _gh_ok=false
                fi
            fi
            if [[ "$_gh_ok" == true ]]; then
                _burst_gate_end ok
                echo "GitHub sync succeeded" | tee -a "$debug" "$log"
            else
                _burst_gate_end
                echo "GitHub sync: script copy FAILED (update pending)" | tee -a "$debug" "$log"
            fi
            source_found=true
        fi
    else
        echo "ERROR: Could not enter repo directory" | tee -a "$debug" "$log"
    fi
fi

#============================================================
# TIER 4 — SMB Share (last resort)
#============================================================
if [[ "$source_found" == false && "$smb_repo" == "on" && -n "$smb_address" ]]; then
    echo "Tier 4: Trying SMB ($smb_address)..." | tee -a "$debug"
    tmp_smb=$(mktemp -d)
    if smbclient "$smb_address" -N -c "lcd $tmp_smb; cd Scripts; prompt; mget *" 2>/dev/null; then
        echo "SMB download succeeded" | tee -a "$debug" "$log"
        copy_local_files "$tmp_smb"; _cl_rc=$?
        case $_cl_rc in
            0) echo "SMB sync succeeded" | tee -a "$debug" "$log" ;;
            3) echo "SMB sync: scripts deferred (update pending); config applied" | tee -a "$debug" "$log" ;;
            *) echo "SMB sync: script copy FAILED (update pending)" | tee -a "$debug" "$log" ;;
        esac
        source_found=true
    else
        echo "SMB sync failed — falling through" | tee -a "$debug" "$log"
    fi
    rm -rf "$tmp_smb"
fi

#============================================================
# Result
#============================================================
if [[ "$source_found" == false ]]; then
    echo "ERROR: All update sources failed — no files updated" | tee -a "$debug" "$log"
fi
#============================================================
# Run inbox agent — check for pending commands from server
#============================================================
if [[ "$web_server" == "on" && -n "$server_url" ]]; then
    if [[ -f /usr/local/scripts/agent.sh ]]; then
        bash /usr/local/scripts/agent.sh
    fi
fi

#============================================================
# Always run nm-applet suppression — ensures it takes effect even
# when the device was already up to date and copy_local_files() didn't run
#============================================================
suppress_nm_applet

# Safety net: guarantee the config files are readable by the unprivileged sim/
# dashboard scripts no matter which tier wrote them. An unreadable simulation.conf
# makes the parser bail and every flag (web_server, s0-s9, ...) read as off.
chmod a+r /usr/local/scripts/simulation.conf /usr/local/scripts/user-overrides.conf 2>/dev/null || true

echo "Update complete" | tee -a "$debug"

# Refresh the rapid_update time-gate stamp (see simulation.sh _update_due) so
# ANY completed update run — sourced from the sim loop, startup.sh, or a
# standalone `bash update.sh` (agent update_now) — counts toward the 60s gate.
# GROUP the redirect under 2>/dev/null (a bare `> file 2>/dev/null` does NOT
# suppress a redirection-open failure) and chmod 0666 so the unprivileged sim
# user can rewrite it: this line often runs as root (startup.sh at boot), which
# would otherwise leave the stamp root:644 and lock simulation.sh out of it.
{ date +%s > /tmp/client-sim-update.stamp; } 2>/dev/null || true
# chmod in our own context; if the stamp is already root-owned from a prior boot
# (locking a sim-user run out), heal it via sudo -n best-effort so it recovers
# WITHOUT waiting for the next reboot. Scoped-sudo boxes just fall through.
chmod 0666 /tmp/client-sim-update.stamp 2>/dev/null \
  || sudo -n chmod 0666 /tmp/client-sim-update.stamp 2>/dev/null || true

#============================================================
# Activate a new simulation.sh WITHOUT a reboot (sudo-free)
#============================================================
# If this run replaced simulation.sh, re-exec the running loop into the new code.
# update.sh is SOURCED by simulation.sh's loop, so `exec` here replaces THAT
# process (same PID) with the new script — instant, no reboot, no sudo. This is
# what update.sh used to do with `sudo shutdown -r`, which failed silently when
# the sim user's sudo was command-scoped (nmcli/ip allowed, shutdown not),
# stranding boxes on stale code while update.sh reported "no files updated".
# Guard: only re-exec when SOURCED by the loop (``$0`` is simulation.sh, not
# update.sh) — a standalone ``bash update.sh`` (agent update_now) must NOT spawn a
# duplicate loop; the running loop picks the change up on its next pass instead.
_post_simsh=$(md5sum /usr/local/scripts/simulation.sh 2>/dev/null | awk '{print $1}')
if [[ -n "$_pre_simsh" && "$_pre_simsh" != "$_post_simsh" && "$0" != *update.sh ]]; then
    if declare -F _net_section_end >/dev/null && ! _net_section_end; then
        # The loop's open network section still has a running nmcli child; exec would
        # orphan it (marker held until a reboot). The loop's own changed-files check
        # re-execs on a later pass once the section has drained.
        echo "simulation.sh changed — re-exec deferred until the open network section drains" | tee -a "$debug" "$log"
    elif bash -n /usr/local/scripts/simulation.sh 2>/dev/null; then
        echo "simulation.sh changed — re-exec'ing loop into new code (no reboot)" | tee -a "$debug" "$log"
        sudo shutdown -c 2>/dev/null || true   # cancel any legacy pending reboot
        exec bash /usr/local/scripts/simulation.sh
    else
        echo "simulation.sh changed but failed syntax check — keeping current code" | tee -a "$debug" "$log"
    fi
fi
