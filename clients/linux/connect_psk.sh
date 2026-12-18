#!/bin/bash
# connect_psk.sh — PSK (personal) wifi connect functions for simulation.sh
# ----------------------------------------------------------------------------
# Sourced after network_common.sh. Owns the two PSK connect paths:
#   connect_wifi       — the normal, genuine associate (also the 1X/open dispatcher).
#   connect_wifi_fail  — the fast wrong-password loop for the ssidpw_fail sim.
#
# Readable over clever. The one tricky bit (background nmcli + wait on its PID
# for an event-driven result) is explained inline in each function — do NOT
# "simplify" it back to a blocking `nmcli -w` call; that reintroduces the
# connect thrash documented in _connect_outcome (network_common.sh).
#
# Depends on (set by simulation.sh before these are CALLED, not when sourced):
#   $ssid, $ssidpw, $wsite, $site_based_ssid — the SSID + creds to connect with
#   $ssid_auth                              — psk/mpsk/1x/open (see _ssid_auth)
#   $wladapter                              — from detect_wlan_adapter (common.sh)
# Plus the shared state/helpers in network_common.sh: _reconnect_fails,
# _RADIO_CYCLE_AFTER, _wifi_busy, _wait_radio_ready, _wait_ssid_seen,
# _connect_outcome, delete_matching_connections.
version=0.01

# connect_wifi — the primary PSK wifi associate.
#   $1 = wait      — nmcli -w backstop, in seconds (the silent-AP cap; we return
#                    the instant nmcli finishes, NOT after this whole window).
#   $2 = reset     — pass the literal word "reset" to FORCE a radio cycle now
#                    (used at the explicit "reset the adapter" recovery site).
#   $3 = scan_cap  — max seconds to wait for the SSID to appear in the scan cache
#                    before connecting. Empty -> ramp up from _reconnect_fails.
#   $4 = track     — 1 (default) = adjust _reconnect_fails on success/failure.
#                    0 = don't (used by the fail-sim/flap paths whose expected
#                    failures must not pollute the genuine-reconnect ramp).
connect_wifi() {
  _wifi_allowed || return 1
  _net_may_act "Wi-Fi connect" || return 1
  local wait_time="${1:-180}" reset="${2:-}" scan_cap="${3:-}" track="${4:-1}"

  # Route by the SSID's auth type (_ssid_auth, network_common.sh): 802.1X goes
  # to connect_1x.sh, open goes to connect_open.sh. PSK and MPSK are handled
  # below.
  case "$(_ssid_auth)" in
    1x)
      connect_1x "$wait_time" "$reset"
      return
      ;;
    open)
      connect_open "$wait_time" "$reset" "$scan_cap" "$track"
      return
      ;;
  esac

  # Build the SSID we actually connect to. With site_based_ssid=on the SSID is
  # prefixed with the site name so the same bucket can map to different SSIDs
  # per site.
  local target_ssid
  if ! target_ssid=$(_target_ssid); then
    echo "  [connect] no SSID assigned yet (awaiting spoke placement) — skipping connect" | tee -a ${LOG_FILE}
    return 1
  fi

  # ---- Radio cycle (only as a LAST resort) ---------------------------------
  # Cycle the radio only when the caller forces it (reset) OR we've failed
  # _RADIO_CYCLE_AFTER (5) times in a row since the last success. The early
  # retries just wait longer on the scan-wait ramp with the scan cache kept WARM
  # — a radio bounce wipes that cache, which stranded slow drivers (the SSID can
  # take ~1 min to surface). Only a persistent failure escalates to a bounce.
  # Never cycle while the adapter is mid-association (would tear down a working
  # connect + wipe the cache).
  if [[ "$reset" == "reset" || ( "$track" == "1" && "${_reconnect_fails:-0}" -ge "${_RADIO_CYCLE_AFTER:-5}" ) ]]; then
    if _wifi_busy; then
      echo "  [radio] cycle deferred — adapter mid-connect/associated, letting it finish" | tee -a ${LOG_FILE}
    else
      echo "  [radio] cycling radio (reset=${reset:-no}, reconnect-fails=${_reconnect_fails:-0})" | tee -a ${LOG_FILE}
      _net_may_act "radio cycle" || return 1
      nmcli radio wifi off
      nmcli radio wifi on
      _wait_radio_ready 15
    fi
  fi

  # ---- Wait for the SSID to appear in the scan cache -----------------------
  # _wait_radio_ready only means the radio is up, NOT that a scan completed.
  # Cap ramps +5s per consecutive failure up to 60s, reset to 20s on success.
  if [[ -z "$scan_cap" ]]; then
    scan_cap=$(( 20 + 5 * ${_reconnect_fails:-0} ))
    if (( scan_cap > 60 )); then scan_cap=60; fi
  fi
  _wait_ssid_seen "$target_ssid" "$scan_cap" || true

  # ---- Event-driven connect ------------------------------------------------
  # Launch nmcli in the BACKGROUND and wait on its PID. nmcli -w returns the
  # instant it reaches ACTIVATED (success) or the AP drops the link (failure) —
  # it does NOT block for the whole -w window, which is only a silent-AP
  # backstop. Waiting on the bg PID gives us that exit code the moment nmcli
  # finishes. This is load-bearing; see _connect_outcome (network_common.sh).
  _net_may_act "nmcli activation" || return 1
  nmcli -w "$wait_time" device wifi connect "$target_ssid" password "$ssidpw" ifname "$wladapter" >/dev/null 2>&1 &
  _connect_outcome "$wait_time" $!
  local outcome=$?
  # A reload left nmcli running: not a failed connect, do not count or retry it.
  _net_deferred_rc "$outcome" && return "$outcome"
  if (( outcome == 0 )); then
    if [[ "$track" == "1" ]]; then
      _reconnect_fails=0
      echo "  [connect] SUCCESS — scan-wait ramp reset to 20s" | tee -a ${LOG_FILE}
    fi
    return 0
  fi
  if [[ "$track" == "1" ]]; then
    _reconnect_fails=$((_reconnect_fails + 1))
    local next_cap=$(( 20 + 5 * _reconnect_fails )); (( next_cap > 60 )) && next_cap=60
    echo "  [connect] FAILED — reconnect-fails now ${_reconnect_fails}; next scan-wait up to ${next_cap}s" | tee -a ${LOG_FILE}
  fi
  return 1
}

# _ssidpw_profile_cleanup NAME — delete a deferred ssidpw_fail attempt profile by its unique
# name (never by SSID). 0 when it is gone or never existed; 1 (kept queued) when held or the
# lookup/delete failed.
_ssidpw_profile_cleanup() {
  local uuid status
  [[ "$1" == lm-ssidpw-fail-* ]] || return 0
  _net_may_act "ssidpw_fail profile cleanup" || return 1
  # The status is taken from the lookup itself (after an `if` whose test failed, $? is 0).
  uuid=$(nmcli -g connection.uuid connection show id "$1" 2>/dev/null)
  status=$?
  if [[ "$status" -eq 0 ]]; then
    [[ -n "$uuid" ]] && nmcli connection delete uuid "$uuid" >/dev/null 2>&1 && return 0
    echo "  [ssidpw_fail] failed to delete deferred attempt profile $1" | tee -a "${LOG_FILE}"
    return 1
  fi
  [[ "$status" -eq 10 ]] && return 0
  echo "  [ssidpw_fail] failed to inspect deferred attempt profile $1 (nmcli status $status)" | tee -a "${LOG_FILE}"
  return 1
}

# connect_wifi_fail — wrong-PSK attempt for the ssidpw_fail sim.
# Use a uniquely named profile so cleanup cannot delete another connection.
# PSK-only here — 1X wrong-password uses connect_1x_fail (connect_1x.sh).
# Windows parity is a separate follow-up (cs#297).
connect_wifi_fail() {
  _wifi_allowed || return 1
  _net_may_act "ssidpw_fail attempt" || return 1
  local target_ssid attempt_id profile_name profile_uuid status connect_status
  local disable_status=0 enable_status=0 seen_status=0
  target_ssid=$(_target_ssid) || return 1
  if [[ "${_ssidpw_fail_scan_ssid:-}" != "$target_ssid" ]]; then
    _ssidpw_fail_scan_ssid="$target_ssid"
    _ssidpw_fail_missing_scans=0
  fi
  # Keep the helper's exact status: 1 = valid list without the SSID (a miss),
  # anything else = the scan itself failed. if/else, not `if !`, keeps $? intact.
  if _wait_ssid_seen "$target_ssid"; then
    seen_status=0
  else
    seen_status=$?
  fi
  if (( seen_status == 1 )); then
    _ssidpw_fail_missing_scans=$(( ${_ssidpw_fail_missing_scans:-0} + 1 ))
    echo "  [ssidpw_fail] SSID not visible (${_ssidpw_fail_missing_scans}/5); skipping attempt" | tee -a "${LOG_FILE}"
    if (( _ssidpw_fail_missing_scans < 5 )); then
      return 0
    fi
    echo "  [ssidpw_fail] SSID not visible; cycling Wi-Fi radio before retrying" | tee -a "${LOG_FILE}"
    _net_may_act "radio cycle" || return 1
    nmcli radio wifi off || disable_status=$?
    nmcli radio wifi on || enable_status=$?
    if (( disable_status != 0 || enable_status != 0 )); then
      echo "  [ssidpw_fail] Wi-Fi radio reset failed (off=$disable_status, on=$enable_status)" | tee -a "${LOG_FILE}"
      return 1
    fi
    _ssidpw_fail_missing_scans=0
    return 0
  fi
  # A failed scan is not a miss: clear the run and stop the sim. Do not cycle
  # the radio or attempt a connect, since nothing is known about the SSID.
  if (( seen_status != 0 )); then
    _ssidpw_fail_missing_scans=0
    echo "  [ssidpw_fail] SSID scan failed; stopping, Wi-Fi not cycled" | tee -a "${LOG_FILE}"
    return 1
  fi
  _ssidpw_fail_missing_scans=0
  if ! attempt_id=$(cat /proc/sys/kernel/random/uuid); then
    echo "  [ssidpw_fail] cannot generate a profile identifier" | tee -a "${LOG_FILE}"
    return 1
  fi
  profile_name="lm-ssidpw-fail-${attempt_id}"
  # Feed the password on stdin, not in the process arguments.
  _net_may_act "nmcli activation" || return 1
  printf '%s\n' "$ssidpw" | nmcli --ask device wifi connect "$target_ssid" name "$profile_name" >/dev/null 2>&1 &
  # _wait_child, not a bare wait: a USR1 reload must not end the wait while nmcli runs.
  if _wait_child "$!"; then
    connect_status=0
  else
    connect_status=$?
  fi
  # A reload left nmcli running: its profile may still appear. Remove it in the next network
  # section (after nmcli exited), never beside the live attempt.
  if _net_deferred_rc "$connect_status"; then
    _net_defer _ssidpw_profile_cleanup "$profile_name"
    return 1
  fi
  # A failed attempt may not have created a profile; never delete by SSID.
  if profile_uuid=$(nmcli -g connection.uuid connection show id "$profile_name" 2>/dev/null); then
    if [[ -z "$profile_uuid" ]] || ! nmcli connection delete uuid "$profile_uuid" >/dev/null 2>&1; then
      echo "  [ssidpw_fail] failed to delete attempt profile" | tee -a "${LOG_FILE}"
      return 1
    fi
  else
    status=$?
    if [[ "$status" -ne 10 ]]; then
      echo "  [ssidpw_fail] failed to inspect attempt profile (nmcli status $status)" | tee -a "${LOG_FILE}"
      return 1
    fi
  fi
  # nmcli --ask can exit 1 on EOF when NetworkManager asks for another key.
  if [[ "$connect_status" -eq 1 && -n "$profile_uuid" ]]; then
    echo "  [ssidpw_fail] nmcli exited 1 after creating the attempt profile; continuing" | tee -a "${LOG_FILE}"
    return 0
  fi
  if [[ "$connect_status" -eq 10 ]]; then
    echo "  [ssidpw_fail] target network not found; retrying" | tee -a "${LOG_FILE}"
    return 0
  fi
  if [[ "$connect_status" -ne 3 && "$connect_status" -ne 4 ]]; then
    echo "  [ssidpw_fail] unexpected connection result (status $connect_status)" | tee -a "${LOG_FILE}"
    return 1
  fi
}