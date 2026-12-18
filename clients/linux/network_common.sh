#!/bin/bash
# network_common.sh — shared network helpers + connect state for simulation.sh
# ----------------------------------------------------------------------------
# Sourced by simulation.sh (and relied on by connect_psk.sh / connect_1x.sh /
# recovery.sh, which are sourced AFTER this file). Holds the connection-state
# variables and the low-level wait/detect helpers that every connect path uses.
#
# This file is intentionally readable over clever. A human should be able to
# open it, read a function top-to-bottom, and understand what it does. The one
# genuinely tricky pattern — launching nmcli in the background and waiting on
# its PID to get an event-driven result — lives in the connect_*.sh files, not
# here; the helpers below are all plain polls.
#
# Depends on (set by simulation.sh / common.sh before any helper is CALLED, not
# when this file is sourced):
#   $LOG_FILE   — log path (set at the top of simulation.sh)
#   $wladapter  — wifi adapter name (set by detect_wlan_adapter in common.sh)
#   $eadapter   — wired adapter name (set by detect_eth_adapter in common.sh)
version=0.02

# ----------------------------------------------------------------------------
# Connection state — shared across all connect paths.
# ----------------------------------------------------------------------------
# Consecutive genuine-connect failures since the last success — drives the
# scan-wait ramp (different drivers scan at different speeds; a flat long wait
# would delay every healthy connect) and gates the radio cycle (a fresh attempt
# doesn't cycle; a retry-after-failure does — cycling is a reset-on-failure, not
# routine). Incremented by connect_wifi / connect_1x / manage_connection on a
# failed connect, reset to 0 on success. Process-global — persists across loop
# iterations (one sourced while-loop), resets on re-exec. Excludes the fail-sim
# fast paths and the auth_fail flap (intentional cycling), which pass track=0.
_reconnect_fails=0

# How many consecutive genuine-connect failures before we escalate to a HARD
# radio cycle (nmcli radio off/on). The early retries just ride the scan-wait
# ramp with the scan cache kept WARM — a radio bounce wipes that cache, so on a
# slow driver (SSID can take ~1 min to surface) bouncing on every retry reset
# discovery to zero and the client never landed. Only a persistent failure
# (>= this many) now triggers the reset. An explicit `reset` arg still forces a
# cycle immediately (the "reset the adapter" recovery site).
_RADIO_CYCLE_AFTER=5

# _target_ssid — print the SSID to actually connect to. With site_based_ssid=on
# the SSID is prefixed with the site ("$wsite-$ssid"); a blank wsite falls back
# to the bare SSID. Returns 1 (prints nothing) when no SSID is assigned yet —
# e.g. an engine-driven client the spoke hasn't placed — so callers skip the
# connect instead of trying to join an SSID literally named "-".
_target_ssid() {
  [[ -n "${ssid:-}" ]] || return 1
  if [[ "${site_based_ssid:-}" == "on" && -n "${wsite:-}" ]]; then
    printf '%s\n' "$wsite-$ssid"
  else
    printf '%s\n' "$ssid"
  fi
}

# _ssid_auth — print how this client's SSID authenticates: psk, mpsk, 1x or open.
# The engine delivers it as ssid_auth (the Auth of the SSID matrix cell the client
# is placed on). Without ssid_auth (older configs, standalone buckets) an SSID
# literally named "1X" means 802.1X and anything else means PSK — the original rule.
_ssid_auth() {
  local auth
  auth=$(printf '%s' "${ssid_auth:-}" | tr '[:upper:]' '[:lower:]')
  case "$auth" in
    psk|mpsk|1x|open) printf '%s\n' "$auth" ;;
    *) if [[ "${ssid:-}" == "1X" ]]; then echo 1x; else echo psk; fi ;;
  esac
}

# delete_matching_connections — remove every saved NetworkManager wifi profile
# whose name contains "PSK". Forces a fresh association on the next connect
# (each attempt is then a distinct AP event, not a cached profile reuse). Used
# by the wrong-password / auth-fail loops and by the reset-adapter recovery path.
delete_matching_connections() {
  # Wired and no-radio sims own no Wi-Fi profiles, so they must never delete one.
  _wifi_allowed || return 0
  _net_may_act "profile cleanup" || return 1
  while IFS= read -r conn; do
    [[ -n "$conn" ]] && sudo nmcli con del "$conn"
  done < <(nmcli -t -f NAME con show 2>/dev/null | grep 'PSK' || true)
}

# _wifi_busy — is the wlan adapter actively connecting or already associated?
# Returns 0 (true -> BUSY, do NOT cycle the radio) when the device state is
# connecting* or connected*. Returns 1 (false -> idle, cycling is allowed) when
# the adapter is disconnected/unavailable/failed or no adapter is present.
# Used to VETO a radio cycle: bouncing the radio while NetworkManager is
# mid-association would tear that down and wipe the scan cache, forcing a slow
# driver to rediscover from scratch — the exact thrash we avoid. Reads
# $wladapter at call time.
_wifi_busy() {
  [[ -n "${wladapter:-}" ]] || return 1
  local st
  st=$(nmcli -t -f DEVICE,STATE device status 2>/dev/null | grep "^${wladapter}:" | head -1 | cut -d: -f2)
  [[ "$st" == connecting* || "$st" == connected* ]]
}

# _is_wifi_connected — is the wlan adapter fully activated (associated + has IP)?
# Used by the "skip sims but stay associated" path to decide whether a reconnect
# is actually needed, so we don't tear down a working link every iteration the
# sim-load gate trips. NM-managed wifi reports STATE=connected once activated.
_is_wifi_connected() {
  [[ -n "${wladapter:-}" ]] || return 1
  nmcli -t -f DEVICE,STATE device status 2>/dev/null | grep -q "^${wladapter}:connected"
}

# _wifi_allowed — may this client drive Wi-Fi at all? Yes only when the sim's
# intent is exactly "wireless" (an UNSET sim_phy defaults to wireless so legacy
# standalone helpers keep working), $wladapter is a single token, and, when the
# media-type helper exists, that adapter really is wireless. Wired, unknown and
# no-radio clients get 1, so every scan, association, radio cycle and profile
# change is skipped. It never rewrites the configured transport; it only decides
# whether Wi-Fi may be touched.
_wifi_allowed() {
  [[ "${sim_phy-wireless}" == "wireless" ]] || return 1
  [[ -n "${wladapter:-}" && "$wladapter" != *[[:space:]]* ]] || return 1
  if declare -F _adapter_media_type >/dev/null; then
    [[ "$(_adapter_media_type "$wladapter")" == wireless ]] || return 1
  fi
  return 0
}

# _wait_radio_ready — poll until the wifi radio leaves the post-power-on
# "unavailable" limbo and is ready to associate. Replaces the blind `sleep 15`
# that used to follow every radio cycle. Returns 0 the instant a wifi device is
# past "unavailable" (usually <15s, often ~1-2s); returns 1 after $1 sec
# (default 15) and the caller proceeds anyway — nmcli -w handles a not-yet-ready
# device itself. $1 = backstop cap in seconds.
_wait_radio_ready() {
  local cap="${1:-15}" i st
  _net_may_act "radio wait" || return 1
  echo "  [radio] waiting up to ${cap}s for wifi radio to leave 'unavailable'..." | tee -a ${LOG_FILE}
  for ((i=0; i<cap; i++)); do
    _net_reload_pending && return 1
    st=$(nmcli -t -f DEVICE,TYPE,STATE device status 2>/dev/null | grep ':wifi:' | head -1)
    if [[ -n "$st" && "$st" != *":unavailable" ]]; then
      echo "  [radio] ready after ${i}s (state: ${st##*:})" | tee -a ${LOG_FILE}
      return 0
    fi
    sleep 1
  done
  echo "  [radio] STILL unavailable after ${cap}s — proceeding anyway" | tee -a ${LOG_FILE}
  return 1
}

# _wait_ssid_seen — poll NetworkManager's scan cache until the target SSID's
# beacon has been heard (at least one scan result for it). _wait_radio_ready only
# confirms the radio left "unavailable"; it does NOT mean a scan completed, so
# connecting before the SSID is known fails with "No network with SSID found"
# and the recovery path misreads that as a dead adapter -> thrash. This polls the
# cache directly and returns 0 the instant the SSID appears (usually <10s, often
# ~2-5s); returns 1 after $2 sec (default 20), leaving the caller to decide
# whether to connect. $1 = SSID, $2 = cap sec. A rescan
# is kicked up front and again every 3 seconds so a passive/quiet channel
# doesn't strand us on the stale empty cache left by a radio cycle.
# Return codes: 0 = SSID seen, 1 = normal timeout (every listing succeeded and
# lacked the SSID), 2 = timeout after at least one nmcli list error (scan failed,
# not a valid miss). A list error never ends the wait early; callers that only
# need best-effort scanning can keep using `|| true`.
_wait_ssid_seen() {
  local ssid="$1" cap="${2:-20}" i scan_list list_status list_failed=0
  [[ -z "$ssid" ]] && return 1
  # Held or reload pending: 2, "not a valid miss", so no caller counts it as one.
  _net_may_act "SSID scan" || return 2
  echo "  [scan] waiting up to ${cap}s for SSID '${ssid}' to appear (reconnect-fails=${_reconnect_fails:-0})..." | tee -a ${LOG_FILE}
  nmcli device wifi rescan >/dev/null 2>&1 || true
  for ((i=0; i<cap; i++)); do
    _net_reload_pending && return 2
    # Capture the list and its exit status separately, so a failed nmcli is
    # never mistaken for a valid list that simply lacks the SSID.
    if scan_list=$(nmcli -t --escape no -f SSID device wifi list 2>/dev/null); then
      if grep -Fxq -- "$ssid" <<<"$scan_list"; then
        echo "  [scan] SSID '${ssid}' seen after ${i}s" | tee -a ${LOG_FILE}
        return 0
      fi
    else
      # A list error is remembered but does not stop the wait: keep polling and
      # rescanning like every other caller, so a transient error still lets a
      # later valid list see the SSID.
      list_status=$?
      list_failed=1
      echo "  [scan] nmcli wifi list failed (exit status ${list_status}); retrying" | tee -a ${LOG_FILE}
    fi
    if (( i > 0 && i % 3 == 0 )); then
      nmcli device wifi rescan >/dev/null 2>&1 || true
    fi
    sleep 1
  done
  echo "  [scan] SSID '${ssid}' NOT seen after ${cap}s" | tee -a ${LOG_FILE}
  # Timeout after any list error is 2 (scan failed, not a valid miss); only a
  # run where every listing succeeded and lacked the SSID is 1.
  if (( list_failed )); then
    return 2
  fi
  return 1
}

# _connect_outcome — wait for an in-flight nmcli activation (PID $2) to finish
# and return its exit code. nmcli is ALREADY an event-driven signal: `nmcli -w N`
# returns the instant NetworkManager reaches ACTIVATED (association + DHCP/IP) on
# success, or exits non-zero on failure (wrong PSK / blocked MAC / RADIUS reject
# / no network) — it does NOT blind-sleep, and every caller passes -w N as the
# backstop cap, so nmcli self-terminates at N sec. We just trust its exit code.
#
# This REPLACES an earlier `iw event` deauth-watcher race that killed HEALTHY
# connects (iw event has no -m flag, so the watcher errored out within
# milliseconds; the loop read that as a deauth and killed nmcli ~1s in, returning
# FAILURE on every connect the instant the SSID was found). $1 (cap) is kept for
# signature compatibility with every existing caller.
_connect_outcome() {
  _wait_child "$2"
}

# _wait_child PID — wait for a background nmcli of THIS shell and return its exit status, or
# _NET_DEFERRED (200) when a config reload asks the scheduler to move on first.
#
# It never blocks in bash's `wait` while the child runs. A trapped signal (the scheduler's
# USR1 reload trap) cuts `wait` short without waiting for or stopping the child, and one that
# lands just before `wait` starts would not wake it at all; so the child is polled (kill -0,
# then a short foreground sleep, after which bash runs any pending trap) and `wait` only
# collects the status of a child already gone. An early return is never taken as "finished".
# When the child belongs to an open network section (tracked by pid and start time, common.sh
# _net_section_track) and a reload is pending, _wait_child returns _NET_DEFERRED within one
# poll: the child keeps running and stays tracked, the section stays open (no other scheduler
# can arm, see _net_section_end), and _net_may_act holds every further network action of this
# scheduler until the child is proved gone, while the loop goes on to reload, report status
# and apply the kill switch. nmcli is never killed: that would not cancel the NetworkManager
# activation it requested. Outside a section (nothing to hold it) it keeps waiting. If bash
# reaped the child and its pid was reused meanwhile, kill -0 sees the new process: this waits
# longer (a reload still returns at once for a tracked child), never shorter.
_wait_child() {
  local pid="$1" rc again tracked=0
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 127
  declare -F _net_section_track >/dev/null && _net_section_track "$pid" && tracked=1
  while kill -0 "$pid" 2>/dev/null; do
    if (( tracked )) && [[ "${_sim_reload:-0}" == 1 ]]; then
      echo "  [connect] reload requested while nmcli (pid $pid) runs: not waiting for it; network work is held until it exits" | tee -a "${LOG_FILE:-/dev/null}"
      return "${_NET_DEFERRED:-200}"
    fi
    sleep "${_WAIT_CHILD_POLL:-0.2}"
  done
  wait "$pid" 2>/dev/null
  rc=$?
  # A signal cut the status collection short: take the recorded status when bash has it.
  if (( rc > 128 )); then
    wait "$pid" 2>/dev/null
    again=$?
    (( again == 127 )) || rc=$again
  fi
  (( tracked )) && _net_section_untrack "$pid"
  return "$rc"
}

# Without common.sh's network-section API (a helper sourced on its own, as in the unit tests)
# there is no section to hold: only a pending reload stops new work. The scheduler always
# sources common.sh first, whose definitions are the real ones.
declare -F _net_may_act >/dev/null || _net_may_act() { [[ "${_sim_reload:-0}" != 1 ]]; }
declare -F _net_reload_pending >/dev/null || _net_reload_pending() { [[ "${_sim_reload:-0}" == 1 ]]; }
declare -F _net_defer >/dev/null || _net_defer() { :; }

# _nm_bg ARGS... — run `nmcli ARGS` (its own -w cap included) through _wait_child, so a reload
# does not wait out a blocking call. Same statuses as _wait_child.
_nm_bg() {
  nmcli "$@" >/dev/null 2>&1 &
  _wait_child "$!"
}
# 0 when a helper status means "a reload left a network child running" (stop, do not retry).
_net_deferred_rc() { [[ "$1" == "${_NET_DEFERRED:-200}" ]]; }

# _wait_wlan_adapter — poll until a wlan adapter appears. Replaces the blind
# `sleep 15` that used to precede wladapter re-detection in the recovery paths.
# Sets $wladapter (via detect_wlan_adapter) and returns 0 the instant one is
# present; returns 1 after $1 sec (default 15). $1 = cap sec.
_wait_wlan_adapter() {
  local cap="${1:-15}" i
  for ((i=0; i<cap; i++)); do
    _net_reload_pending && return 1
    detect_wlan_adapter
    [[ -n "$wladapter" ]] && return 0
    sleep 1
  done
  return 1
}

# _wait_gateway — poll the default gateway until it answers. Replaces the blind
# `ping -c2 $dfgw` liveness check. _connect_outcome already confirms nmcli
# reached activated (association + DHCP + IP), so the route is present; the
# remaining unknown is whether the gateway has answered ARP / is pingable yet. A
# fixed `ping -c2` can false-negative on a slow ARP (triggering a spurious
# recovery) or waste time when it's already up. Returns 0 the instant it replies,
# 1 after $2 sec (default 10). $1 = gateway IP, $2 = cap sec.
_wait_gateway() {
  local gw="$1" cap="${2:-10}" tmo attempts=0
  [[ -z "$gw" ]] && return 1
  # A reload pending or a held section: not reachable for now (nothing waits it out).
  _net_may_act "gateway check" || return 1
  # Per-ping timeout tolerant of a slow-but-alive gateway under load — the old
  # fixed -W1 false-negated on any RTT >1s and triggered spurious recoveries.
  tmo=$(gw_ping_timeout_s 2>/dev/null); [[ "$tmo" =~ ^[0-9]+$ ]] || tmo=4
  local end=$(( $(date +%s) + cap ))
  # Return the instant any ping replies. Poll until the cap elapses, but always
  # try at least 5 times (any single reply = gateway up).
  while (( attempts < 5 || $(date +%s) < end )); do
    _net_reload_pending && return 1
    ping -c1 -W"$tmo" "$gw" >/dev/null 2>&1 && return 0
    attempts=$((attempts + 1))
    sleep 1
  done
  return 1
}

# ea_is_mgmt — is the wired ($eadapter) interface currently carrying a 169.253.* or 169.254.*
# link-local management IP? Such an IP means this interface is the out-of-band
# management path and must NEVER be shut down (the sim would strand the box).
# Used to guard ea_down and the (currently disabled) offline-window link-down.
ea_is_mgmt() {
  [[ -n "$eadapter" ]] && ip -4 addr show dev "$eadapter" 2>/dev/null | grep -q "169\.25[34]\."
}

# ea_down — shut down the wired adapter, UNLESS it's carrying a management IP
# (ea_is_mgmt). Used at the pre-sim "disable the unused interface" step.
ea_down() {
  if ea_is_mgmt; then
    echo "Blocked ethernet shutdown — management IP active on $eadapter" | tee -a ${LOG_FILE}
  elif [[ -n "$eadapter" ]] && _net_may_act "wired adapter down"; then
    sudo ip link set dev "$eadapter" down
  fi
}