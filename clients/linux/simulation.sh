#!/bin/bash
version=0.01
LOG_FILE=/usr/local/scripts/sim.log

echo $(date) | tee -a ${LOG_FILE}
echo ------------------------------| tee -a ${LOG_FILE}
echo Simulation Script Version $version | tee -a ${LOG_FILE}
#------------------------------------------------------------
#DO NOT EDIT BELOW THIS LINE UNLESS YOU KNOW WHAT YOU ARE DOING
#------------------------------------------------------------
source '/usr/local/scripts/ini-parser.sh'
# Shared helpers (derive_username/derive_bucket/adapter detection/
# apply_overrides/json_escape) — canonical source clients/lib/common.sh.
source '/usr/local/scripts/common.sh'
# Network connect / adapter / reset helpers — split into sourced files so each
# concern (PSK connect, 1X connect, open connect, recovery, shared waits/state) can be edited
# in isolation WITHOUT touching the others or this orchestrator. Order matters:
# network_common.sh defines the shared helpers + the _reconnect_fails state that
# the other three call, so it MUST be sourced first.
source '/usr/local/scripts/network_common.sh'
source '/usr/local/scripts/connect_psk.sh'
source '/usr/local/scripts/connect_1x.sh'
source '/usr/local/scripts/connect_open.sh'
# Wired 802.1X / MAC-Auth-Bypass counterparts to connect_1x.sh — auth_fail and
# mac_auth_fail are media="any" (both have a real wired path); see the file
# header for why this is split out from the (wireless-only) connect_1x.sh.
source '/usr/local/scripts/connect_wired_1x.sh'
source '/usr/local/scripts/recovery.sh'
# T3 IoT-fleet mode (vwlan multi-device) — detect_t3_pci + run_iot_simulation.
# Guarded: a T1/T2 client that hasn't been shipped iot_sim.sh yet simply never
# enters iot mode (the branch below type-checks detect_t3_pci first).
[[ -f '/usr/local/scripts/iot_sim.sh' ]] && source '/usr/local/scripts/iot_sim.sh'

#------------------------------------------------------------
# Remote-control support — let agent.sh find and signal this loop.
# startup.sh runs `source .../simulation.sh`, so $$ here is the process
# actually running the sim loop (argv is startup.sh, so pgrep can't match).
# Writing our own PID lets agent.sh signal us via the PID file.
#------------------------------------------------------------
echo $$ > /usr/local/scripts/simulation.pid 2>/dev/null || true
_sim_reload=0
_sleep_pid=""
# _reconnect_fails + _RADIO_CYCLE_AFTER (the connect-state variables) now live
# in network_common.sh (sourced above) — they are owned by the connect paths.
# The USR1 trap below stays HERE: it drives the orchestrator reload + the
# offline-sleep wake, not the connect paths.
# USR1 (from agent.sh restart_sim / kill_switch) triggers a config re-read
# on the next outer-loop iteration instead of default-terminating the process.
# If we're inside an interruptible sleep (_isleep, e.g. the offline window),
# kill that sleep child so the loop wakes immediately and re-reads config — an
# offline client is otherwise deaf to updates for up to 4h.
# The offline window runs under the launch supervisor: USR1 TERMs the supervisor (checked by
# pid and start time), which forwards it to client_offline.sh and keeps reaping.
_offline_marker=""
_offline_super=""
trap '_sim_reload=1; [[ -z "${_sleep_pid:-}" ]] || kill "$_sleep_pid" 2>/dev/null; [[ -z "${_offline_super:-}" ]] || _signal_sim_pids -TERM "$_offline_super"' USR1
# A network section this process left open before an exec into new code is held (reboot).
declare -F _net_sections_abandon_own >/dev/null && _net_sections_abandon_own

require_config_value() {
  local name="$1" value="${2:-}"
  if [[ -z "$value" ]]; then
    echo "Missing required config value: $name" | tee -a ${LOG_FILE}
    exit 1
  fi
}

sed_escape() {
  printf '%s\n' "$1" | sed -e 's/[\/&]/\\&/g'
}


init_simulation_context() {
  # Load simulation.conf only — process_ini_file resets ALL section data on each
  # call, so a second call for user-overrides.conf would wipe [simulation]/[s0-s9].
  # Username-section overrides are defined in simulation.conf; apply_override()
  # reads them from there via get_value $username.
  process_ini_file '/usr/local/scripts/simulation.conf'
  derive_username
  # Hash the hostname to assign a bucket — produces s0-s9 deterministically.
  # (cached once per boot — see common.sh derive_bucket)
  derive_bucket
  simulation_id="s${bucket}"
  # Allow user-overrides.conf to pin a specific bucket via simulation_id key.
  # Only accept valid slot IDs (s0-s9); ignore malformed values.
  # This must happen before the bucket config is read below.
  user_sim_id=$(get_value "$username" 'simulation_id')
  [[ "$user_sim_id" =~ ^s[0-9]$ ]] && simulation_id="$user_sim_id"
  require_config_value "username" "$username"
  require_config_value "simulation_id" "$simulation_id"
}

# Snapshot our OWN script's mtime so the loop can self-re-exec into a NEW
# simulation.sh the instant update.sh replaces it on disk. A sourced `while true`
# loop cannot reload its own CODE (only its config) — re-exec (same PID, no
# reboot, no sudo) is the reliable, immediate activator. This replaces the old
# "schedule a reboot from update.sh" approach, which failed silently whenever the
# sim user lacked passwordless sudo, leaving the box on stale code with the new
# code already on disk (update.sh then reports "no files updated" forever).
_self_path="/usr/local/scripts/simulation.sh"
# The network files sourced at the top of this file. We watch their mtimes
# alongside simulation.sh's own so an edit to ANY of them re-execs the loop into
# fresh code (same mechanism as the old single-file check below, just covering
# every file we source). Listed once here, used by the in-loop change check.
_NET_SOURCE_FILES=(
  /usr/local/scripts/common.sh
  /usr/local/scripts/network_common.sh
  /usr/local/scripts/connect_psk.sh
  /usr/local/scripts/connect_1x.sh
  /usr/local/scripts/connect_open.sh
  /usr/local/scripts/connect_wired_1x.sh
  /usr/local/scripts/recovery.sh
)
# One mtime fingerprint of simulation.sh + every sourced network file, compared
# each loop iteration: if it differs, something we source changed and we re-exec
# (after a bash -n on every file). Built by _source_mtime_fingerprint just below.
_source_mtime_fingerprint() {
  # Print each file's mtime in a fixed order. stat skips a missing file (stderr
  # suppressed), which changes the line count and trips a re-exec.
  stat -c '%Y' "$_self_path" "${_NET_SOURCE_FILES[@]}" 2>/dev/null
}
_source_mtime_snapshot=$(_source_mtime_fingerprint)

#------------------------------------------------------------
# rapid_update time gate — with rapid_update=on the 100-iteration loop used to
# source the FULL update.sh on EVERY pass (config re-parse + TCP probe + curl
# /api/health each time, every ~5-10s). The update source stays exactly where
# it is in the loop (its placement fixed a real bug — see the comment there);
# this gate just skips it until 60s have elapsed since the last run. The
# last-run epoch lives in a variable AND a /tmp stamp file so a re-exec'd
# script (same PID, fresh variables) doesn't immediately re-run the update;
# update.sh refreshes the stamp itself on completion so standalone runs
# (startup.sh, agent update_now) count toward the gate too.
#------------------------------------------------------------
_UPD_STAMP="/tmp/client-sim-update.stamp"
_upd_last=""
_update_due() {
  local now=""
  # Fork-free epoch on bash >=4.2; date fallback + fail-OPEN (run the update)
  # if the time can't be read — never wedge rapid_update off.
  printf -v now '%(%s)T' -1 2>/dev/null || true
  [[ "${now:-}" =~ ^[0-9]+$ ]] || now=$(date +%s 2>/dev/null)
  [[ "${now:-}" =~ ^[0-9]+$ ]] || return 0
  if [[ ! "${_upd_last:-}" =~ ^[0-9]+$ ]]; then
    _upd_last=$(cat "$_UPD_STAMP" 2>/dev/null)
    [[ "${_upd_last:-}" =~ ^[0-9]+$ ]] || _upd_last=0
  fi
  if (( now - _upd_last < 60 )); then
    return 1
  fi
  _upd_last=$now
  # Persist the stamp. GROUP the redirect under 2>/dev/null — a bare
  # `> file 2>/dev/null` does NOT suppress a redirection-OPEN failure (the error
  # is printed before the stderr redirect applies), so a root-owned stamp (see
  # below) leaked "permission denied" every gate check. chmod 0666 so any tier
  # can rewrite it: update.sh may run as root (startup.sh at boot) and would
  # otherwise leave it root:644, locking the unprivileged sim user out. In-memory
  # _upd_last above still gates this process even if the write can't land.
  { printf '%s' "$now" > "$_UPD_STAMP"; } 2>/dev/null || true
  chmod 0666 "$_UPD_STAMP" 2>/dev/null || true
  return 0
}

# One-time self-heal: disable NetworkManager MAC randomization. NM's defaults
# randomize the wifi MAC (scan-rand + stable-random cloned-mac on new profiles),
# which breaks device identity (AP/ClearPass/NetBox see a different MAC per
# scan). install.sh deploys the same conf at install time; this catches
# ALREADY-deployed clients without a reinstall.
# Best-effort `sudo -n` (no TTY hang): the sim user has full sudo on most boxes;
# on scoped-user boxes it silently no-ops and install.sh remains the backstop.
# Runs once when no burst or restore owns the link. Idempotent: skips when the
# conf is already present + correct.
_heal_nm_randomization() {
_no_rand_conf=/etc/NetworkManager/conf.d/99-client-sim-no-mac-random.conf
_no_rand_body='# Managed by client-sim-install.sh — do not edit manually
[device]
wifi.scan-rand-mac-address=no
[connection]
wifi.cloned-mac-address=permanent
ethernet.cloned-mac-address=permanent'
if ! grep -qs 'wifi.scan-rand-mac-address=no' "$_no_rand_conf" 2>/dev/null; then
  if printf '%s\n' "$_no_rand_body" | sudo -n tee "$_no_rand_conf" >/dev/null 2>&1; then
    sudo -n chmod 644 "$_no_rand_conf" 2>/dev/null || true
    sudo -n nmcli general reload 2>/dev/null || sudo -n systemctl reload NetworkManager 2>/dev/null || true
    echo "Disabled NM MAC randomization (self-heal)" | tee -a ${LOG_FILE}
  else
    echo "MAC-randomization self-heal skipped (no sudo — install.sh backstop)" | tee -a ${LOG_FILE}
  fi
fi
}

# Randomized sleep — desynchronizes the fleet so 1000 clients don't all step
# in lockstep. Sleeps a uniformly random duration in [N, 2N]: _rsleep 30 sleeps
# 30-60s, _rsleep 5 sleeps 5-10s. Used for the pacing/stagger timers only (the
# poll loops below use a fixed 1s cadence on purpose; the offline window and
# kill-switch sleep are handled separately). Defined BEFORE the loop: it is
# first called mid-loop (the settle after the config dump) well before the
# in-loop function block, so a loop-body definition left the first iteration
# with "_rsleep: command not found".
_rsleep() {
  local base="${1:-1}"
  sleep $(( base + RANDOM % (base + 1) ))
}

# --- restore intent marker -----------------------------------------------------------
# Every restore child (--restore-only) mutates the link and is bounded by a timeout. Before
# one is launched a marker file is created exclusively and made durable (file and directory
# fsync). Its presence means "a restore may be running or was cut off": no restore, arming,
# network maintenance or sim launch may start while it exists, and an inability to prove it
# absent counts as present. Status, updates, kill switches and stop controls still run. The
# restore runs under the launch supervisor and the intent records its marker (marker=PATH).
# The intent is removed only once that marker says done (the restore and every descendant
# were reaped): by the scheduler that ran it, or by any scheduler later (_restore_intent_reclaim)
# when it was cut off and drained afterwards. With no such proof (a supervisor that died, a
# scheduler that died before launching, a damaged file) it is released by a reboot.
_restore_intent_file() {
 printf '%s/rogue_restore.intent' "$(_standard_sim_dir)"
}
# True (0) when the marker exists, or when its absence cannot be proven.
_restore_intent_held() {
 local rc=0
 python3 - "$(_restore_intent_file)" <<'PY' || rc=$?
import os, sys
path = sys.argv[1]
try:
    os.lstat(path)
except FileNotFoundError:
    try:
        with os.scandir(os.path.dirname(path) or ".") as entries:
            next(entries, None)
    except OSError:
        sys.exit(0)
    try:
        os.lstat(path)
    except FileNotFoundError:
        sys.exit(42)
    except OSError:
        pass
except OSError:
    pass
PY
 [[ $rc == 42 ]] && return 1
 return 0
}
# Create the marker exclusively (never over another one) and fsync file and directory. Fails,
# removing what it made, when any step cannot be done: then nothing may be launched.
_restore_intent_create() {
 python3 - "$(_restore_intent_file)" "$1" "$$" "$(_boot_id)" "$(_pid_identity "$$")" >> "$(_standard_sim_dir)/sim.log" 2>&1 <<'PY'
import os, sys, time
path, op, pid, boot, ident = sys.argv[1:6]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
try:
    os.write(fd, ("operation=%s scheduler_pid=%s epoch=%d boot=%s scheduler=%s\n" % (op, pid, time.time(), boot or "unknown", ident or "unknown")).encode())
    os.fsync(fd)
    os.close(fd)
    fd = -1
    dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except BaseException:
    if fd >= 0:
        os.close(fd)
    os.unlink(path)
    raise
PY
}
# Tell the operator exactly how to recover (logged each time the hold is reported).
_restore_intent_hold_log() {
 # At most once a minute, so a long hold does not flood the log.
 (( SECONDS - ${_restore_hold_logged:--999} >= 60 )) || return 0
 _restore_hold_logged=$SECONDS
 echo "network_hold restore: $(_restore_intent_file) exists or cannot be checked, so no restore, arming or network work runs. It is released automatically once its supervised restore reports every process finished; if that cannot be proven (the restore's supervisor or the scheduler died) a reboot of this client releases it. The normal restore retries on the next pass after that." | tee -a ${LOG_FILE}
}
# Tri-state view of the ordinary rogue_dns worker: live, none or unknown. Unlike
# standard_sim_running (which answers "running" on a snapshot failure, for launch safety),
# unknown is its own answer, so a failed or empty process snapshot is never mistaken for a
# verified live worker or for a verified absent one.
_rogue_dns_worker_state() {
 local snap
 declare -F _proc_snapshot_strict >/dev/null || { echo unknown; return; }
 declare -F _marker_scan >/dev/null || { echo unknown; return; }
 # A supervised rogue_dns.sh counts as live until all its processes are reaped; a held or
 # unreadable marker is never "none".
 _marker_scan
 _markers_match "pending running" std rogue_dns.sh && { echo live; return; }
 _markers_match "hold unknown" std rogue_dns.sh && { echo unknown; return; }
 snap=$(_proc_snapshot_strict) && [[ -n "$snap" ]] || { echo unknown; return; }
 if [[ -n "$(printf '%s\n' "$snap" | _standard_sim_roots "$(_standard_sim_dir)" rogue_dns.sh)" ]]; then
  echo live
 else
  echo none
 fi
}
# Reclaim a restore marker (caller holds the lock) whose supervised restore has drained (its
# launch marker says done), or that was left by an EARLIER BOOT: a reboot ends every process
# and every in-flight request of the old boot. Anything else (a marker of this boot with no
# done proof, an unreadable boot id, an old-format marker) is kept until a reboot.
# Returns 0 when the marker is gone afterwards (reclaimed or absent), 1 when it is kept.
_restore_intent_reclaim() {
 local f now old m
 f=$(_restore_intent_file)
 [[ -e "$f" ]] || return 0
 # The restore it names was cut off but has since drained (its supervisor wrote done).
 m=$({ sed -n 's/^marker=//p' "$f"; } 2>/dev/null | tail -1)
 if [[ -n $m && $m == "$(_standard_sim_dir)"/.launch.* ]] && _marker_done_rc "$m" >/dev/null; then
  echo "rogue restore marker: its restore has finished with all its processes; releasing" | tee -a ${LOG_FILE}
  rm -f "$f" 2>/dev/null
  [[ -e "$f" ]] && return 1
  rm -f "$m" 2>/dev/null
  return 0
 fi
 now=$(_boot_id)
 [[ -n "$now" ]] || return 1
 old=$({ tr ' ' '\n' < "$f"; } 2>/dev/null | sed -n 's/^boot=//p' | head -1)
 [[ -n "$old" && "$old" != unknown && "$old" != "$now" ]] || return 1
 echo "rogue restore marker is from boot $old (now $now): reclaiming, a fresh restore follows" | tee -a ${LOG_FILE}
 rm -f "$f" 2>/dev/null
 [[ ! -e "$f" ]]
}
# Roll back a saved static address left by a rogue DNS sim that was force-stopped
# (a stop's KILL can land mid-restore). The sims' own --restore-only mode does the
# work; it never starts a simulation. Runs every outer pass BEFORE the readiness and
# connection gates, even when the sim flag is now off, and never while that sim's
# worker is still running (a just-launched burst counts: see _burst_worker_present).
# A failure is logged, the saved state stays for the next pass, and the function returns
# 1 so a caller that must not proceed (arming, resuming) can tell; nothing is reported
# as restored.
recover_rogue_dns_state() {
 local rc
 # Never beside an nmcli this scheduler left running after a reload (the restore changes DNS).
 _net_may_act "rogue_dns restore" || return 1
 # Serialised with arming, updates and marker reclaim; no lock means no restore (held).
 _cs_lock_acquire "${_cs_lock_secs:-5}" || { echo "rogue restore: cannot take the scripts lock; held" | tee -a ${LOG_FILE}; return 1; }
 _recover_rogue_dns_state_locked
 rc=$?
 _cs_lock_release
 return $rc
}
_recover_rogue_dns_state_locked() {
 local script dir rc fail=0 state
 dir=$(_standard_sim_dir)
 _restore_intent_reclaim || true
 # A restore intent marker (left by an earlier restore that may still be running, or by a
 # scheduler that died) means no restore may start: two restores must never mutate the link
 # at once. Nothing here clears it; the operator does (see _restore_intent_hold_log).
 if _restore_intent_held; then
  _restore_intent_hold_log
  return 1
 fi
 # A burst, restore or check launch that has not finished with all its processes (running, or
 # held without proof) may still change the link: no restore of either state starts beside it.
 # Not a recovery (1); the guard reports why and holds.
 _marker_scan
 _markers_match "$_MARKER_LIVE" "burst restore check" && return 1
 # Nor beside another scheduler's network section or offline window: a restore reapplies the
 # connection. Waiting is safe: a section does not begin while the saved state holds the guard.
 _net_launch_conflict "rogue_dns restore" && return 1
 for script in rogue_dns.sh rogue_dns_burst.sh; do
  [[ -f "$dir/$script" ]] || continue
  if [[ "$script" == rogue_dns_burst.sh ]]; then
   _burst_worker_present && continue
  else
   state=$(_rogue_dns_worker_state)
   [[ $state == live ]] && continue
   if [[ $state == unknown ]]; then
    # Not a verified live worker and not verified absent: never report this as recovered.
    echo "$script: process table unreadable; restore not started, network work held" | tee -a ${LOG_FILE}
    fail=1
    continue
   fi
  fi
  # Durable intent first; without it nothing is launched (fail closed).
  if ! _restore_intent_create "$script --restore-only"; then
   echo "$script: cannot create the restore intent marker; restore not started, network work held" | tee -a ${LOG_FILE}
   return 1
  fi
  if [[ "$script" == rogue_dns.sh ]]; then
   # Re-check after the marker exists: the worker may have appeared (or the table become
   # unreadable) since the first look. Nothing has started, so the marker is safe to remove.
   state=$(_rogue_dns_worker_state)
   if [[ $state != none ]]; then
    rm -f "$(_restore_intent_file)" 2>/dev/null
    _restore_intent_held && { echo "$script: restore skipped but the intent marker could not be removed; network work held" | tee -a ${LOG_FILE}; return 1; }
    [[ $state == live ]] || fail=1
    continue
   fi
  fi
  # Bounded: a hung restore is killed (the saved state stays) instead of freezing the loop.
  # A reload signal does not cut a mutating restore short, so a routine reload never leaves a marker.
  _bounded_no_reload=1
  _bounded_bind=$(_restore_intent_file)
  _run_bounded "${_burst_restore_secs:-45}" restore "$script" bash "$dir/$script" --restore-only
  rc=$?
  _bounded_bind=""
  _bounded_no_reload=0
  if [[ $_bounded_clean == 1 ]]; then
   # The restore's supervisor reaped it and every descendant (or nothing was started): the
   # intent may go, whether the exit was 0 or a failure. A failure or a cut-off restore
   # proves nothing about the link: the saved state then stays for the next pass.
   rm -f "$(_restore_intent_file)" 2>/dev/null
   if _restore_intent_held; then
    echo "$script: restore finished but the intent marker could not be removed; network work held" | tee -a ${LOG_FILE}
    return 1
   fi
   [[ -n $_bounded_marker ]] && rm -f "$_bounded_marker" 2>/dev/null
   (( rc == 0 )) || echo "$script: restore-only failed or timed out (rc=$rc); saved state kept, retrying next pass" | tee -a ${LOG_FILE}
  else
   # Its supervisor has not reported every process finished: the restore may still run.
   # Leave the intent; it is released when that supervisor writes done (or by a reboot).
   echo "$script: restore-only timed out and has not finished draining; saved state kept, network work held" | tee -a ${LOG_FILE}
   _restore_intent_hold_log
   return 1
  fi
  (( rc == 0 )) || fail=1
 done
 return $fail
}
# --- rogue_dns_burst network guard -------------------------------------------------
# The burst needs the link to itself only while it is static (arming, static window,
# restoring). During its DHCP interval nothing is held and every other sim dispatches.
# The orchestrator is the only launcher, so it arms the burst: a readiness-only check, then
# it quiesces the other workers and restores any rogue_dns static config, then launches
# the worker with --armed and records its process handle. The guard below stays active
# until that worker is gone AND its saved state is back to dhcp.
_burst_state_file() {
 printf '%s/rogue_dns_burst.state' "$(_standard_sim_dir)"
}
_burst_marker_file() {
 printf '%s/rogue_dns_burst.launch' "$(_standard_sim_dir)"
}
# Print pid:start-tick for a live process, the handle the guard rechecks.
_burst_identity() {
 local record parent session started state
 record=$(_proc_stat "$1") || return 1
 read -r parent session started state <<< "$record"
 printf '%s:%s' "$1" "$started"
}
# _run_bounded SECS KIND NAME CMD...: run CMD under the launch supervisor (caller holds the
# scripts lock) and wait at most SECS seconds. Returns the command's status, 124 when it ran
# out of time or a config reload (USR1) interrupted the wait and it was then stopped and
# drained, 125 when its supervisor has not reported every process finished (or ended without
# doing so: a hold), and 126 when nothing could be started. _bounded_clean=1 only when the
# supervisor wrote done (the command and every descendant reaped) or nothing was started:
# the proof a restore intent may be cleared on. _bounded_marker is the launch marker. With
# _bounded_bind set to a file, "marker=PATH" is appended to it right after the launch.
# The wait polls every 0.2s: status, updates and kill switches go on at the caller's next pass.
_bounded_bind=""
_run_bounded() {
 local secs=$1 kind=$2 name=$3 marker rc i deadline
 shift 3
 _bounded_clean=0
 _bounded_marker=""
 if ! _supervised_launch "$kind" "$name" log -- "$@"; then
  _bounded_clean=1
  return 126
 fi
 marker=$_spawned_marker
 _bounded_marker=$marker
 if [[ -n ${_bounded_bind:-} ]]; then
  { printf 'marker=%s\n' "$marker" >> "$_bounded_bind"; } 2>/dev/null \
   || echo "bounded command $name: cannot record its marker in $_bounded_bind; held until a reboot" | tee -a ${LOG_FILE}
 fi
 # Wall-clock bound (each poll itself takes time).
 deadline=$((SECONDS + secs))
 while (( SECONDS < deadline )); do
  if rc=$(_marker_done_rc "$marker"); then _bounded_clean=1; return "$rc"; fi
  _marker_running "$marker" || break
  [[ "${_sim_reload:-0}" == 1 && "${_bounded_no_reload:-0}" != 1 ]] && break
  sleep 0.2
 done
 if rc=$(_marker_done_rc "$marker"); then _bounded_clean=1; return "$rc"; fi
 # Out of time or reloaded: stop it through its supervisor (TERM, then KILL forwarded to every
 # child it has), then wait for its done. A supervisor that is gone without done is a hold.
 if _marker_running "$marker"; then
  _signal_sim_pids -TERM "$_spawned_super"
  for i in 1 2 3 4 5; do _marker_done_rc "$marker" >/dev/null && break; sleep 0.2; done
  _marker_done_rc "$marker" >/dev/null || _signal_sim_pids -USR2 "$_spawned_super"
  for ((i = 0; i < 10; i++)); do _marker_done_rc "$marker" >/dev/null && break; sleep 0.2; done
 fi
 if _marker_done_rc "$marker" >/dev/null; then
  _bounded_clean=1
  return 124
 fi
 echo "bounded command $*: its supervisor has not reported every process finished ($marker); held" | tee -a ${LOG_FILE}
 return 125
}
# 0 while a marker's launch is pending or running (not done, not held).
_marker_running() {
 local r
 r=$(_marker_resolve "$1")
 [[ ${r%% *} == running || ${r%% *} == pending ]]
}
# Pin the scheduler to its protocol worker, so a partially copied or replaced file is never run.
_burst_worker_digest=2eea0d705b878ac30a2c756b67523af55c25b9c229b782f74abc5edab195dad1
_burst_worker_snapshot() {
 local dir
 dir=$(_standard_sim_dir)
 declare -F _burst_prepare_snapshot >/dev/null || return 1
 _burst_prepare_snapshot "$dir/rogue_dns_burst_v2.sh" "$dir/.burst-snapshots" "$_burst_worker_digest"
}
# Write the launch reservation "reserved TOKEN EPOCH [PID:TICK]" atomically (tmp + mv).
_burst_write_reservation() {
 local marker
 marker=$(_burst_marker_file)
 printf 'reserved %s %s %s\n' "$1" "$2" "${3:-}" > "$marker.new" 2>/dev/null && mv -f "$marker.new" "$marker" 2>/dev/null
}
# True while a burst worker exists: visible in the process table, holding a live launch handle
# (reserved TOKEN EPOCH PID:TICK, the pid still the same process), or reserved by the
# orchestrator in the last 90s and not yet recorded. The reservation covers the gap before
# setsid/nohup exec the worker and a scheduler that died before saving the pid: the worker
# itself refuses to start without a reservation under 60s old. An unreadable process table
# counts as present. A dead, expired or damaged handle is dropped.
_burst_worker_present() {
 local marker kind token epoch identity now
 # A supervised burst launch is present until its supervisor reaped every process; a held or
 # unreadable marker (of any kind that may be the burst) counts as present.
 declare -F _marker_scan >/dev/null || return 0
 _marker_scan
 _markers_match "$_MARKER_LIVE" burst && return 0
 standard_sim_running rogue_dns_burst.sh && return 0
 marker=$(_burst_marker_file)
 [[ -e "$marker" ]] || return 1
 kind=""; token=""; epoch=""; identity=""
 { read -r kind token epoch identity < "$marker"; } 2>/dev/null || true
 if [[ $kind == reserved && $epoch =~ ^[0-9]+$ ]]; then
  if [[ $identity =~ ^[0-9]+:[0-9]+$ ]]; then
   _pid_is "${identity%%:*}" "${identity#*:}" && return 0
  elif [[ -z $identity ]]; then
   now=$(date +%s)
   (( now - epoch >= 0 && now - epoch <= 90 )) && return 0
  fi
 fi
 rm -f "$marker" 2>/dev/null
 if [[ -e "$marker" ]]; then
  echo "rogue_dns_burst: cannot remove stale launch handle; treating the worker as present" | tee -a ${LOG_FILE}
  return 0
 fi
 return 1
}
# True (0) while the burst is arming, static, restoring or in an unknown state. Sets
# _burst_guard_reason to worker, static or invalid. Invalid saved state fails closed, and
# it is the operator's to repair: it holds network work but never blocks status or updates.
_burst_guard_reason=""
rogue_dns_burst_guard_active() {
 local phase
 _burst_guard_reason=""
 # A restore intent marker holds everything network-touching, whatever the burst's flags say.
 if _restore_intent_held; then _burst_guard_reason=restore; return 0; fi
 # A held or unreadable launch marker that may be the burst's (or a restore's or check's):
 # its processes may still change the link, so everything network-touching holds until a reboot.
 if declare -F _marker_scan >/dev/null; then
  _marker_scan
  if _markers_match "hold unknown" "burst restore check"; then _burst_guard_reason=launch_hold; return 0; fi
 fi
 if _burst_worker_present; then _burst_guard_reason=worker; return 0; fi
 case "$(_sim_state_phase "$(_burst_state_file)")" in
  static) _burst_guard_reason=static; return 0 ;;
  invalid) _burst_guard_reason=invalid; return 0 ;;
 esac
 # Invalid state always holds; static state may belong to a live ordinary worker.
 phase=$(_sim_state_phase "$(_standard_sim_dir)/rogue_dns.state")
 if [[ $phase == static || $phase == invalid ]]; then
  [[ $phase == static && "$(_rogue_dns_worker_state)" == live ]] && return 1
  _burst_guard_reason="rogue_$phase"
  return 0
 fi
 return 1
}
# Stop every other standard worker and put the link back to DHCP before the burst changes
# it. Only called while no burst worker exists, so the all-workers stop cannot hit a burst.
# Each step is verified; any failure aborts the arming (returns 1) and is reported.
_quiesce_for_rogue_dns_burst() {
 local dir phase
 dir=$(_standard_sim_dir)
 # Workers launched asynchronously may not be in the process table yet: wait until each
 # tracked one is visible (or dead) so the stop below sees it; never arm if that fails.
 _ledger_standard_settle || { echo "rogue_dns_burst: a launched worker is not yet visible; not arming" | tee -a ${LOG_FILE}; return 1; }
 stop_standard_sims || { echo "rogue_dns_burst: cannot stop the standard workers; not arming" | tee -a ${LOG_FILE}; return 1; }
 # Restore a rogue_dns static config (a forced stop skips its own restore) BEFORE the burst
 # captures the lease; the saved state must read dhcp afterwards, not merely "no error".
 recover_rogue_dns_state || { echo "rogue_dns_burst: rogue_dns restore failed; not arming" | tee -a ${LOG_FILE}; return 1; }
 phase=$(_sim_state_phase "$dir/rogue_dns.state")
 [[ $phase == none || $phase == dhcp ]] || { echo "rogue_dns_burst: rogue_dns state is $phase; not arming" | tee -a ${LOG_FILE}; return 1; }
 # One more look: an unreadable process table or a survivor also aborts.
 if standard_sim_running ""; then
  echo "rogue_dns_burst: a standard worker is still present; not arming" | tee -a ${LOG_FILE}
  return 1
 fi
 # Identity check of every tracked launch: none may survive the stop.
 _ledger_standard_gone || { echo "rogue_dns_burst: a tracked worker survived the stop; not arming" | tee -a ${LOG_FILE}; return 1; }
 return 0
}
# Next time (SECONDS) arming may be tried again after an attempt. A due burst that keeps
# failing to arm must not keep stopping the other sims every pass.
_burst_next_arm=0
# Arm the burst when it is on, due and ready. Returns 0 when its worker was launched (the
# guard is then active), 1 when nothing was armed and normal dispatch should go on. The order
# matters: capability (read, never run), bounded readiness check, quiesce, durable reservation,
# launch, handle. Nothing is launched without a written reservation, and the worker refuses to
# go static without one.
arm_rogue_dns_burst() {
 local rc
 [[ "${rogue_dns_burst:-off}" == "on" && "${kill_switch:-off}" != "on" && "${gkill_switch:-off}" != "on" ]] || return 1
 sim_transport_available || return 1
 (( SECONDS >= _burst_next_arm )) || return 1
 # This scheduler's own network work is over before it arms (sections run in the foreground);
 # a section whose nmcli child is not proved gone stays open and blocks the arm.
 if ! _net_section_end; then
  _burst_next_arm=$((SECONDS + 60))
  echo "rogue_dns_burst: this scheduler's network section is still draining; not arming" | tee -a ${LOG_FILE}
  return 1
 fi
 # Check, quiesce, reserve and launch happen under the scripts lock, so an updater cannot
 # replace scripts between them and no second arm can interleave.
 if ! _cs_lock_acquire "${_cs_lock_secs:-5}"; then
  _burst_next_arm=$((SECONDS + 60))
  echo "rogue_dns_burst: cannot take the scripts lock; not arming" | tee -a ${LOG_FILE}
  return 1
 fi
 _arm_rogue_dns_burst_locked
 rc=$?
 _cs_lock_release
 return $rc
}
_arm_rogue_dns_burst_locked() {
 local dir rc pid identity token now worker
 dir=$(_standard_sim_dir)
 # Protocol preconditions: fail closed, never assume an old updater or helper cooperates.
 if ! declare -F _burst_update_gate >/dev/null || ! declare -F _supervised_launch >/dev/null \
    || ! grep -q 'cs_update_gate_protocol=2' "$dir/update.sh" 2>/dev/null || [[ ! -r "$(_cs_supervisor)" ]]; then
  _burst_next_arm=$((SECONDS + 120))
  report_error "rogue_dns_burst: installed updater/common/supervisor lack the launch protocol; burst deferred"
  return 1
 fi
 # Any held or unreadable launch marker: something may still change the link, unproven.
 if _launch_hold_present; then
  _burst_next_arm=$((SECONDS + 60))
  _launch_hold_log
  return 1
 fi
 # Another scheduler's network section, restore or check in flight: wait, nothing is killed.
 _marker_scan
 if _markers_match "pending running" "inline restore check"; then
  _burst_next_arm=$((SECONDS + 30))
  echo "rogue_dns_burst: another scheduler's network work is in progress; not arming yet" | tee -a ${LOG_FILE}
  return 1
 fi
 if _update_pending_held; then
  _burst_next_arm=$((SECONDS + 60))
  echo "rogue_dns_burst: a script update is pending; not arming until it completes" | tee -a ${LOG_FILE}
  return 1
 fi
 if _updater_hosts_maybe_legacy; then
  _burst_next_arm=$((SECONDS + 120))
  echo "rogue_dns_burst: an updater/scheduler started before the installed update.sh may run old code (or cannot be excluded); not arming" | tee -a ${LOG_FILE}
  return 1
 fi
 if _nonstandard_launch_live; then
  _burst_next_arm=$((SECONDS + 30))
  echo "rogue_dns_burst: apt_update/client_offline or an untracked launch may be running; waiting, nothing is killed" | tee -a ${LOG_FILE}
  return 1
 fi
 if ! worker=$(_burst_worker_snapshot 2>> "$dir/sim.log"); then
  _burst_next_arm=$((SECONDS + 120))
  report_error "rogue_dns_burst: verified protocol worker unavailable; burst deferred until it updates"
  return 1
 fi
 # Readiness only: this never changes the link or stops anything, and a hang is cut off.
 _run_bounded "${_burst_check_secs:-20}" check rogue_dns_burst_check bash "$worker" --check
 rc=$?
 case $rc in
  0) ;;
  10) return 1 ;;
  *) _burst_next_arm=$((SECONDS + 120))
     report_error "rogue_dns_burst: readiness check failed (rc=$rc); not arming"
     return 1 ;;
 esac
 _burst_next_arm=$((SECONDS + 120))
 if ! _quiesce_for_rogue_dns_burst; then
  report_error "rogue_dns_burst: could not quiesce the standard workers; not arming"
  return 1
 fi
 # Reserve BEFORE launching. If this cannot be written nothing is started (fail safe).
 now=$(date +%s)
 token="$$.$SECONDS.$RANDOM$RANDOM"
 if ! _burst_write_reservation "$token" "$now"; then
  report_error "rogue_dns_burst: cannot write the launch reservation; not arming"
  return 1
 fi
 # Last look under the lock: nothing else may be in flight (a launch from an older scheduler
 # would not have a marker; the process checks in the quiesce cover those).
 _marker_scan
 if _markers_match "$_MARKER_LIVE" "std nonstd inline restore check"; then
  rm -f "$(_burst_marker_file)" 2>/dev/null
  echo "rogue_dns_burst: a launch or network section is still in flight; not arming" | tee -a ${LOG_FILE}
  return 1
 fi
 echo "rogue_dns_burst due: other sims stopped, starting the static window" | tee -a ${LOG_FILE}
 if ! _supervised_launch burst rogue_dns_burst.sh log -- nohup bash "$worker" --armed "$token"; then
  rm -f "$(_burst_marker_file)" 2>/dev/null
  report_error "rogue_dns_burst: could not start the supervised worker; not arming"
  return 1
 fi
 pid=$_spawned_pid
 # Add the pid handle. A failure here is not fatal: the burst's launch marker holds the guard
 # until its supervisor reaped every process, and the reservation alone holds it for 90s.
 if [[ -n $pid ]] && identity=$(_burst_identity "$pid") && _burst_write_reservation "$token" "$now" "$identity"; then
  :
 else
  report_error "rogue_dns_burst: could not record the worker handle; the launch reservation holds the guard"
 fi
 return 0
}
# Last normal SSID, reused by report_status while a rogue_dns_burst worker runs. Set once
# here, before the outer loop, so it survives across passes. Empty = unknown.
_last_normal_ssid=""
# Announce which build is running (own version= + CI-maintained deploy VERSION).
# Re-prints on every self-re-exec, so the terminal always shows the live build.
sim_version_banner simulation.sh "$version"

while true; do
  #------------------------------------------------------------
  # If a USR1 arrived (agent.sh restart_sim/kill_switch), note the
  # reload and clear the flag; init_simulation_context + the get_value
  # reads below re-read simulation.conf (kill_switch, simulation_id, etc.).
  #------------------------------------------------------------
  if [[ "${_sim_reload:-0}" == 1 ]]; then
    echo "USR1 received — reloading simulation config" | tee -a ${LOG_FILE}
    _sim_reload=0
  fi
  # A section left open by a `continue` of the last pass ended with that pass.
  _net_section_end
  init_simulation_context
  recover_rogue_dns_state
  if [[ "${_no_rand_checked:-0}" == 0 ]] && _net_section_begin heal_nm_randomization; then
    _heal_nm_randomization
    _net_section_end
    _no_rand_checked=1
  fi
  #------------------------------------------------------------
  # Randomized auto-reboot — schedule ONCE per boot.
  # reboot_schedule ([simulation], MINUTES) is the base; add a uniform 0-599min
  # jitter so 1000 clients don't reboot in lockstep. e.g. reboot_schedule=300 ->
  # a reboot 300-899 min (5-15h) out; set 360 for a 6h base.
  #
  # MUST run with sudo: a DELAYED `shutdown -r +N` is a privileged/polkit
  # schedule-shutdown action the autologin sim user can't perform unprivileged,
  # so the old bare `shutdown` (in startup.sh) silently never scheduled and
  # clients stopped auto-rebooting. Guarded by a boot-volatile stamp on /dev/shm
  # (tmpfs, wiped every boot) so neither the outer loop's config re-parse NOR a
  # self-re-exec reschedules — a fresh `shutdown -r +N` each pass would keep
  # pushing the reboot into the future and it would never fire. On sudo failure
  # we DON'T stamp, so it retries next cycle; on a missing/invalid value we stamp
  # to avoid logging the skip every iteration.
  #------------------------------------------------------------
  _reboot_stamp=/dev/shm/client-sim-reboot-scheduled
  if [[ ! -f "$_reboot_stamp" ]]; then
    reboot_schedule=$(get_value 'simulation' 'reboot_schedule')
    if [[ "$reboot_schedule" =~ ^[0-9]+$ ]] && (( reboot_schedule > 0 )); then
      rn=$(( reboot_schedule + RANDOM % 600 ))
      echo "Scheduling reboot in $rn minutes" | tee -a ${LOG_FILE}
      if sudo shutdown -r +"$rn" 2>>${LOG_FILE}; then
        : > "$_reboot_stamp" 2>/dev/null || true
      else
        echo "WARNING: failed to schedule reboot (sudo shutdown) — retrying next cycle" | tee -a ${LOG_FILE}
      fi
    else
      echo "Skipping reboot schedule (reboot_schedule missing/invalid: '${reboot_schedule}')" | tee -a ${LOG_FILE}
      : > "$_reboot_stamp" 2>/dev/null || true
    fi
  fi
#------------------------------------------------------------
#Finding adapter names and setting usable variables for interfaces
#When using a physical piece of hardware we want to diable the
#interface not in use. So that we force the traffic out the interface
#set int he simulation.conf
#------------------------------------------------------------
#------------------------------------------------------------
detect_wlan_adapter
if [[ -n ${wladapter} ]]; then echo WLAN Adapter name $wladapter | tee -a ${LOG_FILE}; fi
detect_eth_adapter
if [[ -n ${eadapter} ]]; then echo Wired Adapter name $eadapter | tee -a ${LOG_FILE}; fi
#------------------------------------------------------------
echo Parsing Config File | tee -a ${LOG_FILE}
#------------------------------------------------------------
#Settings read from the local config file
#Global Simulation settings
#------------------------------------------------------------
kill_switch=$(get_value 'simulation' 'kill_switch')
rapid_update=$(get_value 'simulation' 'rapid_update')
sim_load=$(get_value 'simulation' 'sim_load')
# sim_load MUST be numeric — the `-lt` gate below throws "integer expression
# expected" on an empty/non-numeric value. Coerce: strip to digits, default 0.
[[ "$sim_load" =~ ^[0-9]+$ ]] || sim_load=0
github_repo=$(get_value 'simulation' 'github_repo')
repo_location=$(get_value 'simulation' 'repo_location')
site_based_ssid=$(get_value 'simulation' 'site_based_ssid')
iperf_bw=$(get_value 'simulation' 'iperf_bw')
auth_fail=$(get_value 'simulation' 'auth_fail')
ssidpw_fail=$(get_value 'simulation' 'ssidpw_fail')
# mac_auth_fail: same "connectivity-failure, inline in the connect loop" kind as
# ssidpw_fail/auth_fail (see the section below) — associates with a fixed,
# PREDICTABLE spoofed MAC (mac_auth_fail_mac, [address]) so the operator can
# pre-configure that exact MAC as a RADIUS/ClearPass MAC-Auth deny entry and
# watch it get rejected repeatedly.
mac_auth_fail=$(get_value 'simulation' 'mac_auth_fail')
allow_offline=$(get_value 'simulation' 'allow_offline')
web_server=$(get_value 'simulation' 'web_server')
# Default to ON (hub mode); flip to off ONLY when the conf literally says "off"
# so an unreadable/missing config (empty value) stays ON. See update.sh.
[[ "$web_server" != "off" ]] && web_server="on"
# A [username] override may flip web_server (CS_OVERRIDE_KEYS superset —
# dashboard.sh always honored it, this script didn't). Apply it BEFORE the
# hub/standalone branch below reads it, so the mode decision and the later
# apply_overrides pass agree.
apply_override web_server
# Hub mode (web_server=on): the engine drives placement + harvest and the s0-s9
# buckets are ignored — report "Auto" as the simulation_id so the dashboard shows
# the client is engine-driven rather than pinned to a bucket.
[[ "$web_server" == "on" ]] && simulation_id="Auto"
# 802.1X EAP method: 'peap' (default, PEAP-MSCHAPv2 username/password) or 'tls'
# (EAP-TLS, cert-based — for Cloud NAC; certs provisioned by cloud_nac_onboard.py).
dot1x_eap=$(get_value 'simulation' 'dot1x_eap')
dot1x_eap="${dot1x_eap:-peap}"
# Per-user PEAP password for Cloud NAC: the hub JIT-creates an Entra account for a
# client the moment the engine moves it onto a 1X SSID and delivers that account's
# random password here as a [username] override (apply_override, above). Falls back
# to $ssidpw when unset (a non-cloud-NAC 1X SSID that uses a shared password).
dot1x_password=$(get_value 'simulation' 'dot1x_password')
dot1x_client_cert=$(get_value 'simulation' 'dot1x_client_cert')
dot1x_private_key=$(get_value 'simulation' 'dot1x_private_key')
dot1x_ca_cert=$(get_value 'simulation' 'dot1x_ca_cert')
server_url=$(get_value 'server' 'server_url')
server_url="${server_url:-http://169.253.1.1:8080}"
#------------------------------------------------------------
#Device Specific Simulation settings
#
#Two modes, chosen by web_server:
#  HUB (on)  - the engine is the source of truth; the s0-s9 buckets are IGNORED.
#              Connectivity + failure sims arrive as [username] overrides (applied
#              below, they WIN). Ambient traffic (the ping/download/www/iperf noise
#              that keeps the fleet realistic) is not pinned to a bucket anymore —
#              it is a per-sim roll driven by a WEIGHT so a 5000-client fleet spreads
#              smoothly instead of quantising into 10 bucket combos. See the ambient
#              block below for how the weight becomes a probability.
#  STANDALONE (off) - the s0-s9 bucket drives everything, self-contained (GitHub).
#              Small deployments that pull config straight from a GitHub repo with no
#              hub/engine keep using the buckets exactly as before.
#randomizable_sims + the ambient controls are delivered by the spoke in [simulation]
#(and [ambient_weights] when the operator opts into manual weighting).
#------------------------------------------------------------
randomizable_sims=$(get_value 'simulation' 'randomizable_sims')
if [[ "$web_server" == "on" ]]; then
  # --- HUB / engine-driven ambient placement -----------------------------------
  # Connectivity (wsite/ssid/ssidpw/ssid_auth) is intentionally left blank here: the engine
  # delivers it as a [username] override that apply_override() layers on top LAST,
  # so it always wins. sim_phy is a global default for now (wireless); the T1
  # wired+wireless (Raspberry Pi) case is handled separately, see docs.
  wsite=""; ssid=""; ssidpw=""; ssid_auth=""
  sim_phy=$(get_value 'simulation' 'sim_phy'); sim_phy="${sim_phy:-wireless}"
  # Start every sim OFF. The engine turns failure sims on via the [username]
  # override applied further down; the roll below is what turns AMBIENT traffic on.
  for sim in dhcp_fail dns_fail dns_latency assoc_fail port_flap ssidpw_fail auth_fail \
             mac_auth_fail ping_test download iperf www_traffic www_discover rogue_dns rogue_dns_burst collab client_offline; do declare -g "$sim=off"; done
  #
  # Ambient distribution — two-step model (level, then weighted split)
  # ------------------------------------------------------------------
  # STEP 1 (level): this client is "ambient-active" with probability ambient_pct
  #   (the % of the fleet doing ambient traffic). ambient_pct is delivered already
  #   scaled for THIS client's site — the spoke folded the per-site load weight in
  #   (a site weighted 3 gets 3x the level of a site weighted 1), so the client
  #   just rolls against it. If the client rolls inactive, it runs NO ambient sim.
  # STEP 2 (split): an active client runs exactly ONE randomizable sim, chosen by a
  #   WEIGHTED random pick over [ambient_weights] (relative integers, default 1).
  #   A sim weighted 3 is picked 3x as often as one weighted 1 — so it runs on 3x
  #   the clients. This is the SAME "weight N = N x clients" rule as the SSID
  #   weighted placement rules.
  #
  #   ambient_control = off (DEFAULT): every sim weight is 1 → the active clients
  #       split EVENLY across the randomizable set. The operator does nothing.
  #   ambient_control = on: per-sim weights come from [ambient_weights] and the
  #       per-site level scaling is applied (both delivered by the spoke).
  #
  # Failure sims never enter this pool — the engine owns them via [username].
  ambient_control=$(get_value 'simulation' 'ambient_control'); ambient_control="${ambient_control:-off}"
  ambient_pct=$(get_value 'simulation' 'ambient_pct'); ambient_pct="${ambient_pct:-50}"
  echo "Auto (engine-driven): ambient control=${ambient_control} level=${ambient_pct}% set=[$randomizable_sims]" | tee -a ${LOG_FILE}
  if [[ -n "$randomizable_sims" ]] && (( RANDOM % 100 < ambient_pct )); then
    # Active — weighted single-pick. First total the weights (default 1 each).
    ambient_total=0
    for sim in $randomizable_sims; do
      weight=$(get_value 'ambient_weights' "$sim"); weight="${weight:-1}"
      [[ "$weight" =~ ^[0-9]+$ ]] || weight=1
      ambient_total=$(( ambient_total + weight ))
    done
    if (( ambient_total > 0 )); then
      # Roll a point in [0, total) and walk the cumulative weights to find its sim.
      ambient_roll=$(( RANDOM % ambient_total ))
      ambient_acc=0
      for sim in $randomizable_sims; do
        weight=$(get_value 'ambient_weights' "$sim"); weight="${weight:-1}"
        [[ "$weight" =~ ^[0-9]+$ ]] || weight=1
        ambient_acc=$(( ambient_acc + weight ))
        if (( ambient_roll < ambient_acc )); then
          declare -g "$sim=on"
          echo "  ambient: active → ${sim} ON (weight ${weight}/${ambient_total})" | tee -a ${LOG_FILE}
          break
        fi
      done
    fi
  else
    echo "  ambient: inactive this cycle" | tee -a ${LOG_FILE}
  fi
else
  wsite=$(get_value $simulation_id 'wsite')
  sim_phy=$(get_value $simulation_id 'sim_phy')
  ssid=$(get_value $simulation_id 'ssid')
  ssidpw=$(get_value $simulation_id 'ssidpw')
  # psk/mpsk/1x/open — empty falls back to the SSID-name rule (_ssid_auth).
  ssid_auth=$(get_value $simulation_id 'ssid_auth')
  dhcp_fail=$(get_value $simulation_id 'dhcp_fail')
  dns_fail=$(get_value $simulation_id 'dns_fail')
  dns_latency=$(get_value $simulation_id 'dns_latency')
  assoc_fail=$(get_value $simulation_id 'assoc_fail')
  port_flap=$(get_value $simulation_id 'port_flap')
  ping_test=$(get_value $simulation_id 'ping_test')
  download=$(get_value $simulation_id 'download')
  iperf=$(get_value $simulation_id 'iperf')
  www_traffic=$(get_value $simulation_id 'www_traffic')
  rogue_dns=$(get_value $simulation_id 'rogue_dns')
  rogue_dns="${rogue_dns:-off}"
  rogue_dns_burst=$(get_value $simulation_id 'rogue_dns_burst')
  rogue_dns_burst="${rogue_dns_burst:-off}"
  www_discover=$(get_value $simulation_id 'www_discover')
  www_discover="${www_discover:-off}"
  collab=$(get_value $simulation_id 'collab')
  # Ambient random pool: pick a random bucket, take only its randomizable flags;
  # every failure sim is forced off (harvest-only). A [username] harvest override
  # applied just below still WINS.
  random_pool=$(get_value 'simulation' 'random_pool')
  if [[ "$random_pool" == "on" && -n "$randomizable_sims" ]]; then
    random_bucket="s$(( RANDOM % 10 ))"
    echo "Ambient random pool: rolling behaviour from bucket ${random_bucket}" | tee -a ${LOG_FILE}
    for sim in dhcp_fail dns_fail assoc_fail port_flap ssidpw_fail auth_fail \
               mac_auth_fail ping_test download iperf www_traffic www_discover rogue_dns rogue_dns_burst collab; do
      if [[ " $randomizable_sims " == *" $sim "* ]]; then
        declare -g "$sim=$(get_value $random_bucket "$sim")"
      else
        declare -g "$sim=off"
      fi
    done
  fi
fi
# Lifecycle flag is bucket-owned, never part of the ambient random roll.
client_offline=$(get_value $simulation_id 'client_offline')
client_offline="${client_offline:-off}"
#------------------------------------------------------------
#Simlation IP
#------------------------------------------------------------
smb_address=$(get_value 'address' 'smb_address')
ping_address=$(get_value 'address' 'ping_address')
dns_bad_ip_1=$(get_value 'address' 'dns_bad_ip_1')
dns_bad_ip_2=$(get_value 'address' 'dns_bad_ip_2')
dns_bad_ip_3=$(get_value 'address' 'dns_bad_ip_3')
dns_bad_record_1=$(get_value 'address' 'dns_bad_record_1')
dns_bad_record_2=$(get_value 'address' 'dns_bad_record_2')
dns_bad_record_3=$(get_value 'address' 'dns_bad_record_3')
iperf_server=$(get_value 'address' 'iperf_server')
collab_server=$(get_value 'address' 'collab_server')
# mac_auth_fail_mac: the SHARED, predictable spoofed MAC every mac_auth_fail
# client associates with (same value fleet-wide — a single known RADIUS/
# ClearPass deny-list entry, matching how ssidpw_fail corrupts the SAME real
# password by the same rule rather than deriving a per-client value).
mac_auth_fail_mac=$(get_value 'address' 'mac_auth_fail_mac')
#------------------------------------------------------------
#User/Device Specific Overrides — apply_override + the shared SUPERSET
#CS_OVERRIDE_KEYS list live in common.sh (kept in sync with dashboard.sh).
#------------------------------------------------------------
apply_overrides
# Resolve the final sim_phy (canonical wired/wireless, validated USB hint last).
# An invalid value leaves sim_phy=unknown and the resolver logs why; pause briefly
# (sims have not started yet) and carry on with no Wi-Fi touched.
if ! resolve_sim_phy; then
  echo "sim_phy unresolved — running with unknown phy, no Wi-Fi" | tee -a ${LOG_FILE}
fi
# A [username] override can re-set sim_load to non-numeric — re-coerce so the
# `-lt` gate stays safe.
[[ "$sim_load" =~ ^[0-9]+$ ]] || sim_load=0
#------------------------------------------------------------
#End User/Device Specific Overrides
#------------------------------------------------------------
echo $(date) | tee -a ${LOG_FILE}
echo ------------------------------| tee -a ${LOG_FILE}
echo Simulation Details: | tee -a ${LOG_FILE}
echo Hostname: $HOSTNAME | tee -a ${LOG_FILE}
echo Site: $wsite | tee -a ${LOG_FILE}
echo Site Based SSID: $site_based_ssid | tee -a ${LOG_FILE}
echo "SSID: ${ssid:-unassigned} (auth=$(_ssid_auth))" | tee -a ${LOG_FILE}
echo Phy: $sim_phy | tee -a ${LOG_FILE}
if [[ "$sim_phy" == "wireless" ]] && [[ -n ${wladapter} ]]; then echo Adapter: $wladapter | tee -a ${LOG_FILE}; fi
echo Simulation Load: $sim_load | tee -a ${LOG_FILE}
echo Kill Switch: $kill_switch | tee -a ${LOG_FILE}
echo DHCP Fail: $dhcp_fail | tee -a ${LOG_FILE}
echo DNS Fail: $dns_fail | tee -a ${LOG_FILE}
echo DNS Latency: $dns_latency | tee -a ${LOG_FILE}
echo WWW Traffic: $www_traffic | tee -a ${LOG_FILE}
echo WWW Discover: $www_discover | tee -a ${LOG_FILE}
echo iPerf: $iperf | tee -a ${LOG_FILE}
echo "Collab: $collab app=${collab_app:-teams} server=${collab_server:-unset}" | tee -a ${LOG_FILE}
echo Download: $download | tee -a ${LOG_FILE}
echo Port Flap: $port_flap | tee -a ${LOG_FILE}
echo Incorrect SSID PW: $ssidpw_fail | tee -a ${LOG_FILE}
echo "MAC Auth Fail: $mac_auth_fail (target mac=${mac_auth_fail_mac:-unset})" | tee -a ${LOG_FILE}
echo ------------------------------| tee -a ${LOG_FILE}
_rsleep 5
#------------------------------------------------------------
#Checking global kill switch config
#------------------------------------------------------------
gkill_switch="off"
if [[ -n "${server_url:-}" ]]; then
  _gks=$(curl -sf --max-time 5 "${server_url%/}/api/kill-switch" 2>/dev/null | tr -d '[:space:]')
  [[ "$_gks" == "on" || "$_gks" == "off" ]] && gkill_switch="$_gks"
fi
if [[ "$gkill_switch" == "off" ]] && [[ -f '/usr/local/scripts/kill_switch.txt' ]]; then
  _gks=$(cat /usr/local/scripts/kill_switch.txt 2>/dev/null | tr -d '[:space:]')
  [[ "$_gks" == "on" || "$_gks" == "off" ]] && gkill_switch="$_gks"
fi
#------------------------------------------------------------
#Generating a random number to have some variance in the scripts
#------------------------------------------------------------
rn=$((1 + RANDOM % 60))
rn_iperf_port=$((5201 + RANDOM % 10))
rn_iperf_time=$((1 + RANDOM % 300))
rn_ping_size=$((1 + RANDOM % 65000))
rn_offline_time=$((1 + RANDOM % 14400))
rn_sim_load=$((1 + RANDOM % 99))
#------------------------------------------------------------
#Getting username from hostname extraction
#changing DHCP Client configuration to send the username as the hostname
#Pure aesthetics so the usernames in Central look good
#------------------------------------------------------------
# Run ONCE per boot: after the first sed, gethostname() is gone so the
# substitution is idempotent — but we still forked sudo+sed every cycle for
# nothing. Guard with a marker so we skip the work once it's done. username
# never changes, so a single substitution is correct.
if [[ ! -f /usr/local/scripts/.dhcp_hostname_done ]]; then
  sudo sed -i "s/gethostname()/\"$(sed_escape "$username")\"/g" /etc/dhcp/dhclient.conf
  touch /usr/local/scripts/.dhcp_hostname_done 2>/dev/null || true
fi
#------------------------------------------------------------
# WebUI dashboard reporting
#------------------------------------------------------------
hostname=$HOSTNAME
platform=linux
declare -a error_log=()

# json_escape lives in common.sh (shared).

report_error() {
  local msg="$1" severity="${2:-error}"
  echo "$(date '+%Y-%m-%dT%H:%M:%S') [$severity] $msg" | tee -a ${LOG_FILE}
  error_log+=("$(json_escape "$msg")")
  _in_report_error=true report_status "${z:-0}" || true
  unset _in_report_error
}

report_status() {
  local iteration="${1:-${z:-0}}"
  # Fresh transport readiness (presence only, via the shared helper), computed first
  # so a not-ready transport stops its standard workers BEFORE the status is written.
  # A stop that leaves workers running is surfaced in the published errors.
  local transport_ready=false transport_json=false
  if sim_transport_available; then
    transport_ready=true; transport_json=true
  elif ! stop_standard_sims; then
    error_log+=("standard sims still running after stop")
  fi
  [[ "${web_server:-off}" != "on" ]] && return 0
  [[ -z "${server_url:-}" ]] && return 0
  local connected_ssid sim_ip gateway_json=false first=true active_simulations="" deferred_simulations="" hold="" dfirst=true
  # Only a Wi-Fi intent reads the Wi-Fi scan list; wired and no-radio report no SSID.
  connected_ssid=""
  if _wifi_allowed; then
    # Scan only while the burst does not hold the link; cache even an empty result, so a real
    # disconnect clears it.
    if ! rogue_dns_burst_guard_active; then
      connected_ssid=$(nmcli -t -f active,ssid dev wifi 2>/dev/null | grep '^yes' | cut -d: -f2 | head -n1)
      _last_normal_ssid="$connected_ssid"
    else
      connected_ssid="$_last_normal_ssid"
    fi
  fi
  # IPv4 source address of the default route (the sim interface's address);
  # works for both wifi and wired. Empty when there's no route / no IP yet —
  # relayed to the hub so a T2 client that never got an IP can be detected
  # (its heartbeat rides a separate backend network, so absence here ≠ offline).
  sim_ip=$(ip -4 -o route get 1.1.1.1 2>/dev/null | grep -oP 'src \K\S+' | head -n1)
  [[ "${gateway_reachable:-}" == "true" ]] && gateway_json=true
  # Readiness is computed at the top of report_status; actives below follow transport_ready.
  # While the burst holds the link (arming, static window, restoring, unreadable state) the
  # other enabled sims are configured but not running: they are listed as deferred, not active.
  # The burst itself is active only while its worker runs. Config flags are untouched.
  rogue_dns_burst_guard_active && hold="$_burst_guard_reason"
  # A held standard/apt/offline launch does not hold dispatch, but it blocks the burst: show it.
  [[ -z "$hold" ]] && _launch_hold_present && hold=launch_hold
  for sim in dns_fail dns_latency assoc_fail port_flap iperf download www_traffic www_discover rogue_dns rogue_dns_burst ping_test ssidpw_fail auth_fail mac_auth_fail dhcp_fail collab client_offline; do
    if [[ "${!sim}" == "on" && "$transport_ready" == true ]]; then
      if [[ -n $hold && ( $sim != rogue_dns_burst || $hold != worker ) ]]; then
        [[ $dfirst == true ]] && dfirst=false || deferred_simulations+=","
        deferred_simulations+="\"$sim\""
        continue
      fi
      [[ $first == true ]] && first=false || active_simulations+=","
      active_simulations+="\"$sim\""
    fi
  done
  local errors_json="[]"
  if [[ ${#error_log[@]} -gt 0 ]]; then
    local joined
    printf -v joined '"%s",' "${error_log[@]}"
    errors_json="[${joined%,}]"
  fi
  # Report the client's current DNS self-throttle rate (failures/min the AIMD
  # ratchet settled on for this dongle) up to the hub — VISIBILITY only (the
  # dashboard badge). 0 = not yet throttled / sidelined.
  local dns_ceiling; dns_ceiling=$(_dns_ceiling_saved); [[ "$dns_ceiling" =~ ^[0-9]+$ ]] || dns_ceiling=0
  # Full adapter inventory (wired/wireless/other per interface) — lets the
  # spoke keep media-tagged sims (assoc_fail etc.) off clients that lack a
  # matching adapter. detect_adapter_inventory lives in common.sh.
  detect_adapter_inventory
  local payload
  printf -v payload \
    '{"hostname":"%s","simulation_id":"%s","platform":"%s","iteration":%s,"connected_ssid":"%s","ip":"%s","gateway_reachable":%s,"dns_ceiling":%s,"active_simulations":[%s],"deferred_simulations":[%s],"network_hold":"%s","errors":%s,"adapters":%s,"config":{"sim_phy":"%s","usb_sim_phy":"%s","sim_transport_ready":%s,"kill_switch":"%s","dns_fail":"%s","dns_latency":"%s","iperf":"%s","www_traffic":"%s","www_discover":"%s","rogue_dns":"%s","rogue_dns_burst":"%s","download":"%s","ping_test":"%s","ssidpw_fail":"%s","auth_fail":"%s","mac_auth_fail":"%s","dhcp_fail":"%s","collab":"%s","client_offline":"%s"}}' \
    "$(json_escape "$hostname")" "$(json_escape "${simulation_id:-}")" "$(json_escape "$platform")" \
    "$iteration" "$(json_escape "${connected_ssid:-}")" "$(json_escape "${sim_ip:-}")" "$gateway_json" "$dns_ceiling" "$active_simulations" "$deferred_simulations" "$(json_escape "$hold")" "$errors_json" "$adapters_json" \
    "$(json_escape "${sim_phy:-}")" "$(json_escape "${usb_sim_phy:-}")" "$transport_json" \
    "$(json_escape "${kill_switch:-off}")" "$(json_escape "${dns_fail:-off}")" "$(json_escape "${dns_latency:-off}")" "$(json_escape "${iperf:-off}")" \
    "$(json_escape "${www_traffic:-off}")" "$(json_escape "${www_discover:-off}")" "$(json_escape "${rogue_dns:-off}")" "$(json_escape "${rogue_dns_burst:-off}")" "$(json_escape "${download:-off}")" "$(json_escape "${ping_test:-off}")" \
    "$(json_escape "${ssidpw_fail:-off}")" "$(json_escape "${auth_fail:-off}")" "$(json_escape "${mac_auth_fail:-off}")" "$(json_escape "${dhcp_fail:-off}")" \
    "$(json_escape "${collab:-off}")" "$(json_escape "${client_offline:-off}")"
  local status_file="/usr/local/scripts/client-status.json"
  printf '%s\n' "$payload" > "$status_file" 2>/dev/null && \
    { [[ -z "${_in_report_error:-}" ]] && error_log=(); } || true
  return 0
}
#------------------------------------------------------------
#Functions
#------------------------------------------------------------
# WiFi connect / adapter / reset functions now live in SOURCED files (sourced at
# the top of this script), split by concern so each can be edited in isolation:
#   network_common.sh  — shared waits + connect state (_reconnect_fails etc.)
#   connect_psk.sh     — connect_wifi, connect_wifi_fail
#   connect_1x.sh      — connect_1x, connect_1x_fail
#   recovery.sh        — manage_connection
# What remains below are the orchestrator-only helpers: interruptible sleep
# (the offline window) and the apt-update-once-per-cycle gate.
#------------------------------------------------------------
# Interruptible sleep — broken early by USR1 (the trap kills this sleep child).
# Used for the offline window so a config update / repurpose lands immediately
# instead of waiting out up to 4h with the interfaces down (deaf to updates).
# Returns when the sleep finishes OR USR1 arrives; caller checks _sim_reload.
# _mac_clone_clear SSID — unset the mac_auth_fail cloned-MAC override. 1 when held (the
# caller defers it to the next network section).
_mac_clone_clear() {
  local err rc
  _net_may_act "cloned-MAC clear" || return 1
  err=$(nmcli connection modify "$1" 802-11-wireless.cloned-mac-address "" 2>&1)
  rc=$?
  echo "  [mac_auth_fail] cleared cloned-mac-address override on '$1' before maintenance reconnect (rc=${rc} err='${err}')" | tee -a ${LOG_FILE}
  return 0
}
_isleep() {
  local secs="${1:-1}"
  sleep "$secs" & _sleep_pid=$!
  wait "$_sleep_pid" 2>/dev/null || true
  _sleep_pid=""
}
# Fire apt_update.sh once per outer cycle, the FIRST time we know the network is
# up — not blindly at the end of the loop (which may be after the network
# dropped or after the offline sleep). _apt_done is reset once per outer cycle;
# the first caller launches apt_update.sh in the background and sets the guard,
# every later caller no-ops. The end-of-cycle call is the "at least once per
# cycle" fallback for the case where the network never came up.
# apt/dpkg can restart NetworkManager, so it is a link-changing launch: not while a reload is
# pending or an nmcli this scheduler stopped waiting for still runs (_net_may_act), and, under
# the lock, not beside the burst or another scheduler's network section or offline window.
# A skipped launch leaves _apt_done at 0, so a later call this cycle retries.
_run_apt_once() {
  if [[ "${_apt_done:-0}" == 0 ]]; then
    _net_may_act "apt_update launch" || return 1
    _cs_lock_acquire "${_launch_lock_secs:-2}" || return 1
    if rogue_dns_burst_guard_active; then _cs_lock_release; return 1; fi
    if _net_launch_conflict "apt_update launch"; then _cs_lock_release; return 1; fi
    echo Running Updates | tee -a ${LOG_FILE}
    _spawn_tracked apt_update.sh plain inherit bash /usr/local/scripts/apt_update.sh
    _cs_lock_release
    _apt_done=1
  fi
}
#------------------------------------------------------------
# Hold network-touching work while the burst owns the link (arming, static window,
# restoring), and arm it when it is due. Returns 1 when nothing holds, so the caller goes on
# with normal dispatch (the DHCP interval). While held and the sim is on, it reports status,
# sleeps 5s and returns 0; once a restore succeeded it returns 1 again. When the sim is
# disabled or a kill switch is on, it stops the burst worker, restores the saved state, and
# keeps holding until that restore has succeeded. Status and rapid updates are never held.
#------------------------------------------------------------
pause_for_rogue_dns_burst() {
  local enabled=false
  # A stale static rogue_dns state with no live ordinary worker is restored first (retried every
  # pass, so a clean failure heals). A failed restore leaves the state static, so the guard below
  # still holds; only a verified restore lets arming or dispatch go on.
  rogue_dns_burst_guard_active
  [[ "$_burst_guard_reason" == rogue_static ]] && { recover_rogue_dns_state || true; }
  if ! rogue_dns_burst_guard_active; then
    # The DHCP interval: other sims run. Arm only when the burst is due and ready.
    # A failed arm can still leave a restore intent marker (a cut-off restore): re-check the
    # guard either way, so that case holds instead of dispatching beside a surviving restore.
    arm_rogue_dns_burst || true
    rogue_dns_burst_guard_active || return 1
  fi
  [[ "${rogue_dns_burst:-off}" == "on" && "${kill_switch:-off}" != "on" && "${gkill_switch:-off}" != "on" ]] && enabled=true
  if [[ "$_burst_guard_reason" == restore || "$_burst_guard_reason" == launch_hold ]]; then
    # A restore may still be running, or a burst/restore/check launch ended without proof that
    # its processes finished: no restore, arming or network work, disabled or not. Stop
    # controls and status still work, so a disabled or killed burst worker is stopped.
    if [[ "$_burst_guard_reason" == restore ]]; then _restore_intent_hold_log; else _launch_hold_log; fi
    if [[ $enabled != true ]] && _burst_worker_present; then
      stop_standard_sims || echo "rogue_dns_burst: stop failed while held for a restore intent" | tee -a ${LOG_FILE}
    fi
    report_status 0
    _isleep 5
    return 0
  fi
  if _burst_worker_present; then
    if [[ $enabled == true ]]; then
      echo "rogue_dns_burst running - deferring SSID/network checks and reconnects" | tee -a ${LOG_FILE}
      report_status 0
      _isleep 5
      return 0
    fi
    # Disabled or kill switch: stop the burst (the closure includes any worker). Log a failed stop.
    if ! stop_standard_sims; then
      echo "rogue_dns_burst: stop failed while disabled or kill switch on; holding" | tee -a ${LOG_FILE}
    fi
  elif [[ "$_burst_guard_reason" == invalid ]]; then
    report_error "rogue_dns_burst: unreadable saved state; network work held until it is repaired"
  elif [[ "$_burst_guard_reason" == rogue_invalid ]]; then
    report_error "rogue_dns: unreadable saved state; network work held until it is repaired"
  fi
  # No worker left (stopped, force-stopped or crashed): restore a saved static state. A failed
  # or impossible restore changes nothing: the guard below still sees the static state and holds.
  # (rogue_static was already tried at the top of this pass.)
  [[ "$_burst_guard_reason" == invalid || "$_burst_guard_reason" == rogue_invalid || "$_burst_guard_reason" == rogue_static ]] || recover_rogue_dns_state || true
  if rogue_dns_burst_guard_active; then
    # Still held: a failed stop or restore, or an invalid state. Hold, but keep reporting.
    report_status 0
    _isleep 5
    return 0
  fi
  # Restored (or gone): resume normal dispatch only now.
  return 1
}
#Run simulation scripts
#------------------------------------------------------------
# Own each scheduled browser request separately, preserving the existing five
# requests per cycle while making its whole session eligible for transport cleanup.
run_www_traffic() {
 local dir
 dir=$(_standard_sim_dir)
 sim_transport_available || { stop_standard_sims; return 1; }
 # The burst holds the link while arming, static and restoring: start nothing then.
 rogue_dns_burst_guard_active && return 1
 # Guard re-check and spawn are atomic against arming (same scripts lock): a launch that
 # passed the guard cannot start after the burst's quiesce. No lock means no launch.
 _cs_lock_acquire "${_launch_lock_secs:-2}" || return 1
 rogue_dns_burst_guard_active && { _cs_lock_release; return 1; }
 _spawn_tracked www_traffic.sh setsid log nohup bash "$dir/www_traffic.sh" "$1"
 local _rc=$?
 _cs_lock_release
 return $_rc
}

run_simulation() {
 local script=$1
 local sleep_time=$2
 local dir
 dir=$(_standard_sim_dir)
 # Launch guard first: with no matching transport, start nothing (no process check,
 # no launch) and stop any workers still running, in case the hardware went away
 # since the last gate.
 sim_transport_available || { stop_standard_sims; return 1; }
 # The burst holds the link while arming, static and restoring: start nothing then.
 rogue_dns_burst_guard_active && return 1
 # Ordinary rogue_dns changes the link (reapply, static DNS): not while a reload is pending or
 # an nmcli this scheduler stopped waiting for still runs. The other sims only send traffic.
 local mutating=0
 [[ $script == rogue_dns.sh ]] && mutating=1
 (( mutating )) && { _net_may_act "$script launch" || return 1; }
 if [ -f "$dir/$script" ]; then
  # Single-instance, NON-DESTRUCTIVE: if a copy of THIS sim is already running,
  # leave it running and just take the inter-sim pause. run_simulation fires every
  # inner-loop pass (~30s), but a sim's burst runs far longer (dns_fail_duration=
  # 600s). The old code pkill'd + relaunched on EVERY pass, which chopped the 600s
  # burst into ~30s fragments and dropped fleet DNS volume below the controller's
  # alert threshold (~200 failures/5min) — the DNS alert stopped firing. Skip-if-
  # running lets the burst run to completion while still preventing the 10-15x
  # stacking that pegged CPU. standard_sim_running matches the EXACT script path
  # (bash <dir>/<name>), so dns_fail.sh never matches dns_latency.sh or another copy.
  # Guard re-check, running check and spawn are atomic against arming (same scripts lock).
  _cs_lock_acquire "${_launch_lock_secs:-2}" || return 1
  if rogue_dns_burst_guard_active; then _cs_lock_release; return 1; fi
  # ...nor beside another scheduler's network section or offline window (same lock as its begin).
  if (( mutating )) && _net_launch_conflict "$script launch"; then _cs_lock_release; return 1; fi
  if standard_sim_running "$script"; then
    _cs_lock_release
    _rsleep "$sleep_time"
    return
  fi
  # Each worker starts in its OWN session (setsid), so stop_standard_sims can find
  # every member of it, including a process that moved to its own process group.
  # The DNS wrapper execs the worker, so the exact-path worker is the session leader
  # and its tee (process substitution) is a child in the same session.
  case "$script" in
    dns_fail.sh|dns_latency.sh)
      # DNS sims: surface each fire-and-forget dig on the LIVE console (this
      # loop's stdout — a terminal when simulation.sh is run interactively) AND
      # still append to sim.log, via tee. nohup's stdout is the PIPE (not a tty),
      # so it won't hijack output to nohup.out; when the sim's burst finishes and
      # it exits, the pipe EOFs and tee exits — no orphan. Other sims stay quiet
      # in the log only.
      # The wrapper EXECs nohup+bash, so the exact-path worker keeps its PID and is the
      # session leader itself; the tee is its child inside that same session.
      _spawn_tracked "$script" setsid inherit bash -c 'exec nohup bash "$1" > >(tee -a "$2") 2>&1' _ "$dir/$script" "$dir/sim.log"
      ;;
    dhcp_fail.sh)
      # Pass the parent's resolved PHY so the child picks the same radio/wire the
      # parent certified (its own name grep chose Wi-Fi first). Unknown fails closed.
      _spawn_tracked "$script" setsid log nohup bash "$dir/$script" "--phy=${sim_phy:-unknown}"
      ;;
    *)
      _spawn_tracked "$script" setsid log nohup bash "$dir/$script"
      ;;
  esac
  _cs_lock_release
  _rsleep "$sleep_time"
 fi
}
#------------------------------------------------------------
#DHCP-fail MAC spoof REMOVED.
# dhcp_fail no longer spoofs the adapter MAC. The failure is now driven by a
# standalone dhcp_fail.sh that fires crafted DHCP requests at the real
# (detected) DHCP server and at a dead server (10.10.10.10) with a forged
# client-id — see clients/linux/dhcp_fail.sh. The client's real lease and
# NM profile (including cloned-mac-address) are left untouched here.
#------------------------------------------------------------
#------------------------------------------------------------
# T3 IoT-fleet mode — skip the single-client path entirely.
# If this guest has the passed-through T3 WiFi adapter (its PCI vid:pid is in the
# cs-module t3_pci_vidpids list), it is an IoT host: run the vwlan IoT-fleet sim
# (iot_sim.sh), heartbeat, take an inter-cycle sleep, and re-enter the outer loop
# (which re-reads config each pass). type-guarded so a client without iot_sim.sh
# deployed falls straight through to the normal T1/T2 path.
#------------------------------------------------------------
if type -t detect_t3_pci >/dev/null 2>&1 && detect_t3_pci; then
  echo "T3 adapter detected — running IoT-fleet (vwlan) simulation" | tee -a ${LOG_FILE}
  # An open SSID has no passphrase: an empty psk makes iot_write_wpa_conf write
  # key_mgmt=NONE, and ignores any stale ssidpw left over from a PSK cell.
  if [[ "$(_ssid_auth)" == "open" ]]; then
    run_iot_simulation "$ssid" ""
  else
    run_iot_simulation "$ssid" "$ssidpw"
  fi
  z=$(( ${z:-0} + 1 ))
  report_status "$z"
  iot_cycle=$(get_value 'simulation' 'iot_cycle_sleep'); [[ "$iot_cycle" =~ ^[0-9]+$ ]] || iot_cycle=300
  _isleep "$iot_cycle"
  continue
fi
#------------------------------------------------------------
#Attempting WiFi connection
#------------------------------------------------------------
# Standard transport gate. Runs AFTER the independent T3 branch above and BEFORE
# any standard network work. An unknown/invalid sim_phy, or a valid one with no
# matching physical hardware, runs no standard sim: report, pause, retry the
# outer loop. The T3 branch above has already run for T3 hosts.
if ! sim_transport_available; then
  echo "standard transport unavailable (sim_phy=${sim_phy:-unknown}, no matching hardware) — no standard sims" | tee -a ${LOG_FILE}
  # Stop running workers before the not-ready status is published (report_status
  # also stops, so this is the explicit gate ordering).
  stop_standard_sims
  report_status 0
  _isleep 10
  continue
fi
# Pause while a rogue_dns_burst worker runs: skip the network block below, but do not
# `continue` the outer loop, so the inner loop still runs rapid update and the heartbeat.
# Reset per-cycle patch tracking; retain the last gateway observation while held.
_apt_done=0
# The link work below is one network section: begun under the scripts lock with the guard
# re-checked, so another scheduler cannot arm the burst while it runs (and it does not start
# while one is armed). A busy lock or a guard that became active skips it this pass.
if ! pause_for_rogue_dns_burst && _net_section_begin outer_network; then
  # Probe state is reset only when the network block actually runs, so a held pass keeps the last observed gateway flag.
  gateway_reachable=false
  # The availability helper works on its own locals and never sets these globals.
  # Reselect the matching adapters now, so a replugged or renamed NIC is used and
  # a stale name from an earlier cycle is never sent a link command.
  detect_wlan_adapter
  detect_eth_adapter
  # Only a wireless intent with a real Wi-Fi adapter associates. Wired and no-radio
  # sims skip the association+teardown so we never key a radio the client doesn't
  # have or wasn't asked to use.
  if _wifi_allowed; then
    connect_wifi 30
  fi
  #------------------------------------------------------------
  #Dumping Current Device List
  #------------------------------------------------------------
  echo Disabling unused interface | tee -a ${LOG_FILE}
  if [[ "$sim_phy" == "ethernet" && -n "${wladapter:-}" ]] && _net_may_act "Wi-Fi adapter down"; then sudo ip link set dev "$wladapter" down; fi
  if [[ "$sim_phy" == "wireless" ]]; then ea_down; fi
  #------------------------------------------------------------
  #Checking to see if the default gateway is reachable
  #------------------------------------------------------------
  detect_wlan_adapter
  if _wifi_allowed && _net_may_act "rfkill unblock"; then
    sudo rfkill unblock wifi; sudo rfkill unblock all
  fi
  dfgw=$(ip route | grep -oP 'default via \K\S+')
  if _wait_gateway "$dfgw"; then gw_ok=true; else gw_ok=false; fi
  if [[ "$sim_phy" == "wireless" ]]; then
    # Wireless still requires the wlan adapter to be present; on failure
    # reconnect the WiFi as before.
    if [[ "$gw_ok" == true && -n "${wladapter}" ]]; then
      echo Successful network connection | tee -a ${LOG_FILE}
      gateway_reachable=true
      _run_apt_once
    else
      echo Network connection failed | tee -a ${LOG_FILE}
      if _wifi_allowed; then
        _wait_wlan_adapter 15   # was: blind `sleep 15` — polls until the adapter appears
        connect_wifi 180
        dfgw=$(ip route | grep -oP 'default via \K\S+')
      fi
    fi
  else
    # Ethernet just needs the gateway ping to succeed — no WiFi fallback.
    if [[ "$gw_ok" == true ]]; then
      echo Successful network connection | tee -a ${LOG_FILE}
      gateway_reachable=true
      _run_apt_once
    else
      echo Network connection failed | tee -a ${LOG_FILE}
    fi
  fi
  #------------------------------------------------------------
  #Begin Setting up simulation load
  #------------------------------------------------------------
  if [[ "$sim_load" -lt "$rn_sim_load" ]]; then
    echo Simulation load under threshold | tee -a ${LOG_FILE}
    echo Skipping Simulations but staying associated | tee -a ${LOG_FILE}
    if [[ "$sim_phy" == "wireless" ]] && _wifi_allowed && [[ "$ssidpw_fail" != "on" ]] && ! _is_wifi_connected; then
      # Only reconnect if we're NOT already associated. manage_connection up is
      # event-driven (iw event + nmcli exit) — the 180 is just the silent-AP
      # backstop, not a blind wait: it returns the instant activation completes or
      # the AP deauths. Gated on sim_phy != ethernet: a wired-designated client
      # must never re-associate wifi just because a WLAN adapter happens to also
      # be physically present (e.g. a dual-adapter box) — sim_phy is the
      # authoritative statement of intent, not adapter presence.
      manage_connection up 180
    fi
  fi
  #------------------------------------------------------------
  #End Setting up simulation load
  #------------------------------------------------------------
  _net_section_end
fi
echo Kill Switch is $kill_switch | tee -a ${LOG_FILE}
if [ "$kill_switch" != "on" ]; then
 # Snapshot the config's mtime so the loop can spot a pushed change mid-cycle.
 _cfg_mtime=$(stat -c %Y /usr/local/scripts/simulation.conf 2>/dev/null)
 # Pick up to 5 random iteration indices (1..100) to open a web page on, so the
 # fleet spreads web traffic across the loop instead of opening a single page at
 # the first iteration. The page just generates a request for stats — it does
 # nothing with the content and may hang; all instances are killed at loop end.
 declare -a _www_iters=()
 if [[ "$www_traffic" == "on" ]] || { [[ "$rogue_dns" == "on" ]] && ! standard_sim_running rogue_dns.sh; }; then
  for (( _wi=0; _wi<5; _wi++ )); do
   _www_iters+=("$(( 1 + RANDOM % 100 ))")
  done
 fi
 for z in {1..100}; do
  _net_section_end
  #------------------------------------------------------------
  # Rapid update — MUST fire every iteration REGARDLESS of which
  # simulation is running. It sits at the very top of the loop, before
  # the ssidpw_fail/auth_fail branch and before the connectivity gate,
  # so update.sh polls config/scripts frequently for EVERY client. It
  # used to live at the bottom of the non-auth-fail branch, where an
  # auth_fail/ssidpw_fail client (which takes the other branch) or any
  # connectivity `continue 2` skipped it entirely — so rapid_update
  # silently never ran for those clients. _update_due (defined above the
  # loop) rate-limits the actual source to once per 60s — the check still
  # runs every iteration, only the expensive update.sh work is gated.
  #------------------------------------------------------------
  if [[ "$rapid_update" == "on" ]] && _update_due; then source '/usr/local/scripts/update.sh'; fi
  #------------------------------------------------------------
  # Self-re-exec: if update.sh (or anything) just replaced simulation.sh on disk,
  # relaunch into the NEW code in place — same PID, no reboot, no sudo. A running
  # sourced loop otherwise keeps executing the OLD code no matter how many times
  # update.sh runs. Validate syntax first so a truncated/partial copy can't kill
  # the loop; on failure keep the current code and re-check next pass.
  #------------------------------------------------------------
  # Re-build the mtime fingerprint of simulation.sh + every sourced network
  # file. If it differs from the snapshot taken at startup, something we source
  # changed on disk — re-exec into the fresh code (same PID, no reboot). Syntax-
  # check EVERY file first so a truncated/half-written push can't crash the loop.
  _now_source_mtime=$(_source_mtime_fingerprint)
  if [[ -n "$_source_mtime_snapshot" && "$_now_source_mtime" != "$_source_mtime_snapshot" ]]; then
    _source_ok=1
    for _f in "$_self_path" "${_NET_SOURCE_FILES[@]}"; do
      if ! bash -n "$_f" 2>/dev/null; then
        _source_ok=0
        break
      fi
    done
    if [[ "$_source_ok" == 1 ]] && ! _net_section_end; then
      # exec would lose this section's child list, leaving its marker held until a reboot.
      echo "Sourced files changed; re-exec deferred until the open network section drains" | tee -a ${LOG_FILE}
    elif [[ "$_source_ok" == 1 ]]; then
      echo "Sourced simulation files changed on disk — re-exec'ing into new code" | tee -a ${LOG_FILE}
      exec bash "$_self_path"
    else
      echo "Sourced files changed but one failed syntax check — staying on current code" | tee -a ${LOG_FILE}
      _source_mtime_snapshot="$_now_source_mtime"
    fi
  fi
  #------------------------------------------------------------
  # Break-to-reload: if update.sh just pulled a CHANGED simulation.conf (its mtime
  # moved) or a USR1 reload was requested, break out so the outer loop re-runs
  # init_simulation_context and re-reads every flag. A pushed change then lands on
  # the next pass instead of waiting out the full 100-iteration cycle.
  #------------------------------------------------------------
  if [[ "${_sim_reload:-0}" == 1 || "$(stat -c %Y /usr/local/scripts/simulation.conf 2>/dev/null)" != "$_cfg_mtime" ]]; then
    echo "Config changed — reloading simulation" | tee -a ${LOG_FILE}
    break
  fi
  # Transport recheck after the reload gates and before any standard network work:
  # a lost or unmatched adapter reports, pauses and breaks to the outer retry.
  if ! sim_transport_available; then
    echo "standard transport lost (sim_phy=${sim_phy:-unknown}) — pausing standard sims" | tee -a ${LOG_FILE}
    stop_standard_sims
    report_status $z
    _isleep 10
    break
  fi
  # Pause while a rogue_dns_burst worker runs: no reselection or SSID/network
  # work during the burst. Holds on the inner loop, so the rapid update above still ran.
  if pause_for_rogue_dns_burst; then continue; fi
  # Same reselection as the outer gate: the helper does not set the caller globals.
  detect_wlan_adapter
  detect_eth_adapter
  # Beacon the CURRENT config at the TOP of the loop so the dashboard reflects it
  # right away — the report_status at the bottom only fires after all the sims
  # (each a 30s run) finish, which is minutes of staleness.
  report_status $z
  #------------------------------------------------------------
  #SSID Incorrect Password / Auth Failure / MAC Auth Failure Simulation
  #since these are very similar they are in the same section: one
  #has a bad PSK, one has a blocked mac or invalid username/password combo
  #(auth_fail — a generic/no-particular-MAC flap), and mac_auth_fail is the
  #SPECIFIC-known-MAC case: it associates with a fixed, predictable spoofed
  #MAC (mac_auth_fail_mac) so the operator can pre-configure that EXACT MAC as
  #a RADIUS/ClearPass MAC-Auth deny entry and watch it get rejected. All three
  #need to be constantly connecting so we trigger insights.
  #
  # Media split: ssidpw_fail is wireless-only (a WPA passphrase has no wired
  # equivalent — see the sim_phy=="ethernet" skip inside its block below).
  # auth_fail and mac_auth_fail, though, are media="any" on the engine side
  # (sim_quota.py SIM_META): a switch port doing 802.1X or MAC-Auth-Bypass
  # (MAB) can reject a client exactly like an AP/RADIUS does over wifi, so
  # each has its OWN wired path (connect_wired_1x.sh, wired_auth_fail_run /
  # wired_mac_auth_fail_run on $eadapter) picked when sim_phy=="ethernet",
  # falling back to the original wifi path otherwise. sim_phy is the
  # authoritative statement of intent — never adapter presence alone (a
  # dual-adapter box, or one whose wladapter was deliberately brought down at
  # the disable-unused-interface step above, must not fall through to wifi).
  #------------------------------------------------------------
  # Every link change below (fail loops, flaps, restores, reconnects) is one network section,
  # atomic against another scheduler's arming. Without it this pass does no network work.
  if ! _net_section_begin inner_network; then report_status $z; _isleep 5; continue; fi
  if [[ "$ssidpw_fail" == "on" || "$auth_fail" == "on" || "$mac_auth_fail" == "on" ]]; then
    if [[ "$ssidpw_fail" == "on" ]]; then
     if [[ "$sim_phy" == "ethernet" ]]; then
      echo "SSID Incorrect Password has no wired equivalent — skipping (sim_phy=ethernet)" | tee -a ${LOG_FILE}
     elif ! _wifi_allowed; then
      echo "SSID Incorrect Password requires wireless intent and a wireless adapter — skipping" | tee -a ${LOG_FILE}
     elif [[ "$(_ssid_auth)" == "open" ]]; then
      echo "SSID Incorrect Password does not apply to an open SSID (no password) — skipping" | tee -a ${LOG_FILE}
     else
     # Base the wrong password on the client's EFFECTIVE password: the
     # [username]/cell override (get_value $username) wins over the [s0-s9]
     # bucket, so it's genuinely one char off the REAL password for the SSID this
     # client associates to. Re-resolve here — apply_override's $ssidpw may have
     # been clobbered by a prior iteration's restore.
     real_ssidpw=$(get_value $username 'ssidpw'); [[ -z "$real_ssidpw" ]] && real_ssidpw=$(get_value $simulation_id 'ssidpw')
     # Cloud-NAC (1X) clients authenticate with their per-user dot1x_password, not
     # $ssidpw — so corrupt THAT too when it's set, otherwise connect_1x would use
     # the correct password and the wrong-password sim wouldn't actually fail.
     real_dot1x=$(get_value $username 'dot1x_password')
     for i in {1..100}; do
      # A reload, or an attempt a reload left running: stop now (held work is not retried).
      _net_may_act "ssidpw_fail loop" || break
      echo Running SSID Incorrect Password | tee -a ${LOG_FILE}
      ssidpw="${real_ssidpw}_fail"
      [[ -n "$real_dot1x" ]] && dot1x_password="${real_dot1x}_fail"
      echo Iteration $i of 100 | tee -a ${LOG_FILE}
      # Use the separate PSK and 1X failure paths for the SSID auth type.
      if [[ "$(_ssid_auth)" == "1x" ]]; then
        connect_1x_fail 5
      else
        if ! connect_wifi_fail; then
          echo "SSID Incorrect Password stopped: attempt or cleanup failed" | tee -a "${LOG_FILE}"
          break
        fi
      fi
     done
     fi
    fi
    if [[ "$auth_fail" == "on" ]]; then
     if [[ "$sim_phy" == "ethernet" ]]; then
      if [[ -n ${eadapter} ]]; then
        wired_auth_fail_run
      else
        echo "Auth Failure (wired) requires a wired adapter — none detected, skipping" | tee -a ${LOG_FILE}
      fi
     elif ! _wifi_allowed; then
      echo "Auth Failure (wireless) requires wireless intent and a wireless adapter — skipping" | tee -a ${LOG_FILE}
     else
     echo Running Auth Failure | tee -a ${LOG_FILE}
     for i in {1..100}; do
      _net_may_act "auth_fail loop" || break
      echo Enable/Disable WLAN interface | tee -a ${LOG_FILE}
      echo Iteration $i of 100 | tee -a ${LOG_FILE}
      delete_matching_connections
      # Event-driven flap: `manage_connection up` returns the instant the AP
      # rejects the blocked MAC / invalid creds (deauth) instead of blocking on
      # nmcli -w 5 + a blind sleep 5; `down` deactivates immediately. reset=force
      # a cycle each iter (a distinct AP event), cap 5s scan backstop, track=0 so
      # the expected deauths don't pollute the genuine-reconnect ramp/counter.
      manage_connection up 5 reset 5 0
      manage_connection down 5
     done
     fi
    fi
    if [[ "$mac_auth_fail" == "on" ]]; then
     if [[ "$sim_phy" == "ethernet" ]]; then
      if [[ -n ${eadapter} ]]; then
        wired_mac_auth_fail_run
      else
        echo "MAC Auth Failure (wired) requires a wired adapter — none detected, skipping" | tee -a ${LOG_FILE}
      fi
     elif ! _wifi_allowed; then
      echo "MAC Auth Failure (wireless) requires wireless intent and a wireless adapter — skipping" | tee -a ${LOG_FILE}
     else
     echo "Running MAC Auth Failure (spoofed MAC deny-list test, target=${mac_auth_fail_mac})" | tee -a ${LOG_FILE}
     # Resolve the connection PROFILE name the same way connect_wifi does.
     mac_fail_ssid=$(_target_ssid) || mac_fail_ssid=""
     # Bootstrap the profile ONCE, unspoofed, if it doesn't exist yet — `device
     # wifi connect` negotiates WPA2/WPA3/security automatically (a manual
     # `connection add` can't easily replicate that). An open SSID has no
     # security to negotiate, so it uses the plain open profile instead. This is the ONLY
     # `device wifi connect` call in this block: every iteration after this
     # uses `connection up` (via manage_connection), which HONORS
     # cloned-mac-address. `device wifi connect` does NOT — it silently resets
     # the wifi MAC back to permanent on EVERY call, so it must never drive the
     # spoofed connection or the spoof is undone the instant it's applied.
     if [[ -n "$mac_fail_ssid" ]] && _net_may_act "mac_auth_fail bootstrap" && ! nmcli -t -f NAME connection show 2>/dev/null | grep -Fxq "$mac_fail_ssid"; then
       echo "  [mac_auth_fail] bootstrapping connection profile '${mac_fail_ssid}' (one-time, unspoofed)" | tee -a ${LOG_FILE}
       if [[ "$(_ssid_auth)" == "open" ]]; then
         _connect_open_build_profile "$mac_fail_ssid" >/dev/null 2>&1
       else
         # Through _wait_child: a reload does not wait out the 30 s cap.
         _nm_bg -w 30 device wifi connect "$mac_fail_ssid" password "$ssidpw"
       fi
     fi
     for i in {1..100}; do
      _net_may_act "mac_auth_fail loop" || break
      echo "Enable/Disable WLAN interface (spoofed MAC deny-list test)" | tee -a ${LOG_FILE}
      echo Iteration $i of 100 | tee -a ${LOG_FILE}
      # Pin the deny-listed MAC onto the connection PROFILE every iteration —
      # cheap/idempotent, and belt-and-suspenders against anything else having
      # reset it. manage_connection's "up" drives `nmcli connection up`, which
      # honors this; it must NEVER be replaced with device-wifi-connect (see
      # the gotcha above).
      _mac_mod_err=$(nmcli connection modify "$mac_fail_ssid" 802-11-wireless.cloned-mac-address "$mac_auth_fail_mac" 2>&1)
      _mac_mod_rc=$?
      manage_connection up 5 reset 5 0
      _mac_up_rc=$?
      manage_connection down 5
      _mac_actual=$(cat "/sys/class/net/${wladapter}/address" 2>/dev/null)
      # Log every resolved value — modify rc/stderr, up rc, and the ACTUAL
      # interface MAC read from sysfs — so a spoof that silently doesn't land
      # is diagnosable from the log alone, not a manual guest-exec session.
      echo "  [mac_auth_fail] modify_rc=${_mac_mod_rc} modify_err='${_mac_mod_err}' up_rc=${_mac_up_rc} target_mac=${mac_auth_fail_mac} actual_iface_mac=${_mac_actual}" | tee -a ${LOG_FILE}
     done
     fi
    fi
   #------------------------------------------------------------
   #Resetting the WIFI Password so it can connect correctly for updates/maintenance
   #------------------------------------------------------------
   if [[ "$mac_auth_fail" == "on" && -n "${mac_fail_ssid:-}" ]]; then
     # Clear the cloned-mac override so the maintenance connect_wifi below (and
     # any subsequent normal reconnect) is NOT left running on the spoofed
     # identity — an empty value unsets the property. Held (reload or a running
     # nmcli): done in the next network section, whatever the config says then.
     _mac_clone_clear "$mac_fail_ssid" || _net_defer _mac_clone_clear "$mac_fail_ssid"
   fi
   if [[ "$sim_phy" == "ethernet" ]]; then
     # Wired maintenance reconnect — clears the wired fail-sim profiles
     # (connect_wired_1x.sh) and brings the plain DHCP connection back up on
     # $eadapter, the wired counterpart of the connect_wifi 5 restore below.
     wired_1x_restore || _net_defer wired_1x_restore ""
   elif _wifi_allowed; then
   ssidpw=$(get_value $username 'ssidpw'); [[ -z "$ssidpw" ]] && ssidpw=$(get_value $simulation_id 'ssidpw')
   # Restore dot1x_password too — the fail loop corrupts it for 1X clients
   # (${real_dot1x}_fail), and without a restore the maintenance connect_wifi 5
   # below would authenticate with the bad password. Falls back to [simulation]
   # (dot1x_password lives there, not in [s0-s9]).
   dot1x_password=$(get_value $username 'dot1x_password'); [[ -z "$dot1x_password" ]] && dot1x_password=$(get_value 'simulation' 'dot1x_password')
   connect_wifi 5
   fi
   _net_section_end
   #------------------------------------------------------------
   #End SSID Incorrect Password Simualtion or Auth Failure Simulation
   #------------------------------------------------------------
  else
   #------------------------------------------------------------
   #If SSID Incorrect Password Sim is not triggered then check
   #for the other simualtions
   #------------------------------------------------------------
   _conn_ok=0
   # A reload pending (or a connect it left running): no reset/reconnect and no "failed"
   # verdict; the next pass reloads first.
   if ! _net_may_act "connectivity check"; then continue; fi
   if ! _wait_gateway "$dfgw"; then
     echo Attempting to reset adapter | tee -a ${LOG_FILE}
     if ! _wifi_allowed; then
       echo "  no Wi-Fi for sim_phy=${sim_phy:-unset} — skipping adapter reset" | tee -a ${LOG_FILE}
       _conn_ok=1
     else
     _wait_wlan_adapter 15   # was: blind `sleep 15` — polls until the adapter appears
     delete_matching_connections
     # Event-driven success signal: connect_wifi returns 0 only when nmcli reaches
     # activated (association + DHCP + IP) — the same iw-event outcome we trust
     # everywhere else. Replaces the blind `ping -c2 $dfgw` re-check below. reset=
     # force a cycle here — this IS the explicit "reset the adapter" recovery site.
     connect_wifi 180 reset
     _conn_ok=$?
     fi
     echo WLAN Adapter name $wladapter | tee -a ${LOG_FILE}
    fi
    # Stopped by a reload (or its nmcli still runs): not a failure, nothing to reset.
    if [[ "$_conn_ok" -ne 0 ]] && ! _net_may_act "reconnect failure handling"; then continue; fi
    if [[ "$_conn_ok" -ne 0 ]]; then
    echo Connection failed muiltiple times | tee -a ${LOG_FILE}
    echo Resetting configuration | tee -a ${LOG_FILE}
    #------------------------------------------------------------
    #Cleaning up old network connection profiles
    #------------------------------------------------------------
    delete_matching_connections
    #------------------------------------------------------------
    #Looping Script - Network Connectivity Failed
    #------------------------------------------------------------
    gateway_reachable=false
    continue 2
   fi
   echo Successful network connection | tee -a ${LOG_FILE}
   gateway_reachable=true
   _run_apt_once
   _net_section_end
   #------------------------------------------------------------
   #End Connecting to Network
   #------------------------------------------------------------
   #Running WWW Traffic Simulation
   #------------------------------------------------------------
    if { [[ "$www_traffic" == "on" ]] || { [[ "$rogue_dns" == "on" ]] && ! standard_sim_running rogue_dns.sh; }; } && [[ " ${_www_iters[*]} " == *" $z "* ]]; then
     echo Running WWW Traffic simulation | tee -a ${LOG_FILE}
     wwwfile=($(< /usr/local/scripts/websites.txt))
     if [[ ${#wwwfile[@]} -eq 0 ]]; then
      echo "No websites listed in /usr/local/scripts/websites.txt — skipping" | tee -a ${LOG_FILE}
     else
      rn_www=$((RANDOM % ${#wwwfile[@]}))
      url="${wwwfile[$rn_www]}"
     echo $(date) | tee -a ${LOG_FILE}
     echo ------------------------------| tee -a ${LOG_FILE}
     echo Phy: $sim_phy | tee -a ${LOG_FILE}
     echo Simulation Load: $sim_load | tee -a ${LOG_FILE}
     echo Website: $url | tee -a ${LOG_FILE}
     echo ------------------------------| tee -a ${LOG_FILE}
     run_www_traffic "$url"
     fi
    fi
   #------------------------------------------------------------
   #End WWW Traffic Simulation
   #------------------------------------------------------------
   #Running Rogue DNS simulation (async; pause is not a runtime timeout)
   #------------------------------------------------------------
   if [[ "$rogue_dns" == "on" ]] && ! standard_sim_running rogue_dns.sh; then
    run_simulation "rogue_dns.sh" 0
   fi
   #------------------------------------------------------------
   # Rogue DNS Burst is armed by pause_for_rogue_dns_burst at the top of the pass (it must
   # quiesce these sims first), never launched from this dispatch list.
   #------------------------------------------------------------
   #------------------------------------------------------------
   #Running WWW Discover simulation
   #------------------------------------------------------------
   if [[ "$www_discover" == "on" ]]; then
    run_simulation "www_discover.sh" 30
   fi
   #------------------------------------------------------------
   #Running ping simulation
   #------------------------------------------------------------
   if [[ "$ping_test" == "on" ]]; then
    run_simulation "ping_test.sh" 30
   fi
   #------------------------------------------------------------
   #End Ping Simulation

    #Running iPerf simulation
    #------------------------------------------------------------
    if [[ "$iperf" == "on" ]]; then
     run_simulation "iperf.sh" 30
    fi
    #------------------------------------------------------------
    #Running Collaboration (Teams/Zoom/WebEx) UDP media simulation
    #------------------------------------------------------------
    # Raw UDP to collab_server (hub sink) over the wired/USB path — the media
    # never rides the WS control plane. See collab.sh / collab.py.
    if [[ "$collab" == "on" ]]; then
     run_simulation "collab.sh" 30
    fi
    #------------------------------------------------------------
    #Running download simulation
    #------------------------------------------------------------
    if [[ "$download" == "on" ]]; then
     run_simulation "download.sh" 30
    fi
    #------------------------------------------------------------
    #Running DNS Fail simulation
    #------------------------------------------------------------
    if [[ "$dns_fail" == "on" ]]; then
     run_simulation "dns_fail.sh" 30
    fi
   #------------------------------------------------------------
   #End DNS Fail Simulation
   #------------------------------------------------------------
   #Running DNS Latency simulation (slow responders → DNS-latency alert; the
   # split-out sibling of dns_fail, which now only hits unreachable servers)
   #------------------------------------------------------------
    if [[ "$dns_latency" == "on" ]]; then
     run_simulation "dns_latency.sh" 30
    fi
   #------------------------------------------------------------
   #End DNS Latency Simulation
   #------------------------------------------------------------
    #Running DHCP Fail simulation
    #------------------------------------------------------------
    # dhcp_fail.sh fires crafted DHCPDISCOVERs (forged id -> real server, real
    # mac -> dead 10.10.10.10) for 100 attempts then exits; the sim loop
    # relaunches it. The client's real wifi/MAC are NOT touched.
    if [[ "$dhcp_fail" == "on" ]]; then
     run_simulation "dhcp_fail.sh" 30
    fi
   #------------------------------------------------------------
   #End DHCP Fail Simulation
   #------------------------------------------------------------
   echo End of simulation | tee -a ${LOG_FILE}
   #------------------------------------------------------------
   # (rapid_update now runs at the TOP of the loop so it fires for
   # every client regardless of simulation — see above.)
   #------------------------------------------------------------
   report_status $z
   echo Sleeping for 5-10 seconds | tee -a ${LOG_FILE}
   echo Loop iteration $z of 100 | tee -a ${LOG_FILE}
   _rsleep 5
   #------------------------------------------------------------
   #End of 100 Loop Count
   #------------------------------------------------------------
  fi
 done
 _net_section_end
else
 #------------------------------------------------------------
 #If kill switch is enabled - sleeping for 5 minutes then restarting the loop
 #------------------------------------------------------------
 echo Kill switch enabled - sleeping for 5 minutes
 # Still poll for updates while kill-switched so the client can pick up a
 # config change that turns the kill switch back OFF (update.sh pulls a fresh
 # simulation.conf; init_simulation_context re-reads it next outer loop).
 if [[ "$rapid_update" == "on" ]]; then source '/usr/local/scripts/update.sh'; fi
 # Interruptible: a USR1 (kill switch turned off, config pushed) wakes it at once.
 _isleep 300
fi
#------------------------------------------------------------
#Killing Firefox simulation
#------------------------------------------------------------
echo Closing Firefox | tee -a ${LOG_FILE}
# Scoped to our headless instances (firefox-esr --headless) so we never touch an
# interactive firefox, and to the cpulimit wrappers that spawn them. Foreground
# so the kill is confirmed before we proceed to apt_update / offline sleep.
# Skipped while the burst holds the link (arming, static, restoring): a blanket kill would
# stop its browser. The guard also covers a worker launched on the last iteration.
if ! rogue_dns_burst_guard_active; then
  pkill -f 'firefox-esr.*--headless' || true
fi
#------------------------------------------------------------
#End Kill switch Check
#------------------------------------------------------------
#------------------------------------------------------------
#Running apt update & apt upgrade — fallback: if the network never came up
# this cycle (so _run_apt_once never fired above), attempt it once here so the
# box still tries to patch each cycle. No-ops if it already ran.
#------------------------------------------------------------
#------------------------------------------------------------
# Skipped while the burst holds the link: patching waits for the next pass. The pass-start
# network block skips the same way.
if ! rogue_dns_burst_guard_active; then _run_apt_once; fi
# Foreground lifecycle window: wait on the child so USR1 can terminate it and
# wait for its EXIT restoration before the outer loop reconnects. No agent stop.
# A burst holding the link (guard active) holds this gate too - do not disrupt it.
if [[ "${client_offline:-off}" == "on" && "${kill_switch:-off}" != "on" && "$_sim_reload" == 0 ]] && _net_section_end && _net_may_act "client_offline window" && ! rogue_dns_burst_guard_active && sim_transport_available; then
  _offline_blocked=0
  for sim in dhcp_fail dns_fail assoc_fail port_flap ssidpw_fail auth_fail mac_auth_fail; do
    [[ "${!sim}" == "on" ]] && _offline_blocked=1
  done
  if (( _offline_blocked )); then
    echo "client_offline: failure simulation active; skipping window" | tee -a ${LOG_FILE}
  elif ! _cs_lock_acquire "${_launch_lock_secs:-2}"; then
    echo "client_offline: scripts lock busy; skipping window" | tee -a ${LOG_FILE}
  elif rogue_dns_burst_guard_active; then
    _cs_lock_release
  elif _net_launch_conflict "client_offline window"; then
    _cs_lock_release
  elif pgrep -f '[b]ash /usr/local/scripts/client_offline.sh' >/dev/null; then
    _cs_lock_release
  else
    if _spawn_tracked client_offline.sh plain inherit bash /usr/local/scripts/client_offline.sh "${sim_phy:-wireless}"; then
      _offline_marker=$_spawned_marker
      _offline_super=$_spawned_super
    fi
    _cs_lock_release
    # A reload can arrive between the gate/launch and recording the supervisor: stop it now.
    # The supervisor forwards TERM to client_offline.sh, whose trap restores the adapter.
    [[ "$_sim_reload" == 0 || -z "$_offline_super" ]] || _signal_sim_pids -TERM "$_offline_super"
    # Wait until the supervisor reaped client_offline.sh and everything it started (a sudo ip
    # link that outlived it included). Polling, so USR1 is handled within a second.
    # Another scheduler deletes a marker only once it is done (under the lock): gone = done.
    while [[ -n "$_offline_marker" && -e "$_offline_marker" ]] && _marker_running "$_offline_marker"; do
      sleep 1
    done
    if [[ -n "$_offline_marker" && -e "$_offline_marker" ]] && ! _marker_done_rc "$_offline_marker" >/dev/null; then
      echo "client_offline: its supervisor ended without proof that every process finished; network_hold until a reboot" | tee -a ${LOG_FILE}
      _launch_hold_log
    fi
    _offline_marker=""
    _offline_super=""
  fi
fi
#------------------------------------------------------------
#Looping Script
#------------------------------------------------------------
done