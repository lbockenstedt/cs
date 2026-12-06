"""Exercise wrong-PSK attempts without touching real networking."""

import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "clients/linux/connect_psk.sh"
NETWORK_COMMON = SCRIPT.with_name("network_common.sh")

HARNESS = r'''
source "$NETWORK_COMMON"
source "$SCRIPT"
LOG_FILE="$TEST_DIR/sim.log"
sim_phy=wireless
wladapter=wlan0
ssidpw='test-secret!-fail'
_target_ssid() { printf '%s\n' "$TEST_SSID"; }
cat() { printf '%s\n' '12345678-1234-1234-1234-123456789abc'; }
sudo() { return 1; }
sleep() { :; }
nmcli() {
  case "$1" in
    radio)
      printf 'radio:%s\n' "$*" >> "$TEST_DIR/actions"
      read -r count < "$TEST_DIR/scan_count"
      printf '%s\n' "$count" >> "$TEST_DIR/radio_at"
      case "$*" in
        "radio wifi off") return "$DISABLE_STATUS" ;;
        "radio wifi on") return "$ENABLE_STATUS" ;;
        *) return 2 ;;
      esac
      ;;
    device)
      [[ "$*" == "device wifi rescan" ]] || return 2
      printf 'rescan\n' >> "$TEST_DIR/scans"
      ;;
    -t)
      [[ "$*" == "-t --escape no -f SSID device wifi list" ]] || return 2
      local count=0
      [[ ! -f "$TEST_DIR/scan_count" ]] || read -r count < "$TEST_DIR/scan_count"
      count=$((count + 1))
      printf '%s\n' "$count" > "$TEST_DIR/scan_count"
      if [[ -n "${LIST_FAIL_AT:-}" && "$count" == "$LIST_FAIL_AT" ]]; then
        return "$LIST_FAIL_STATUS"
      fi
      [[ -z "$OTHER_SSID" ]] || printf '%s\n' "$OTHER_SSID"
      if (( count >= VISIBLE_AFTER || count == VISIBLE_ONLY_AT )); then
        printf '%s\n' "$TEST_SSID"
      fi
      ;;
    --ask)
      printf 'connect:%s\n' "$*" >> "$TEST_DIR/actions"
      IFS= read -r password
      printf '%s\n' "$password" > "$TEST_DIR/password"
      [[ "$CREATE_PROFILE" == 1 ]] && : > "$TEST_DIR/profile"
      return "$CONNECT_STATUS"
      ;;
    -g)
      printf 'inspect:%s\n' "$*" >> "$TEST_DIR/actions"
      [[ "$QUERY_STATUS" == 0 ]] || return "$QUERY_STATUS"
      [[ -f "$TEST_DIR/profile" ]] || return 10
      printf '%s\n' 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
      ;;
    connection)
      printf 'delete:%s\n' "$*" >> "$TEST_DIR/actions"
      [[ "$DELETE_STATUS" == 0 ]] || return "$DELETE_STATUS"
      rm "$TEST_DIR/profile"
      ;;
    *) return 2 ;;
  esac
}
for ((retry=0; retry<RETRIES; retry++)); do connect_wifi_fail || exit $?; done
connect_wifi_fail
'''


def run_attempt(tmp_path, **settings):
    """Run the real helper with fake NetworkManager commands."""
    env = dict(os.environ, SCRIPT=str(SCRIPT), NETWORK_COMMON=str(NETWORK_COMMON),
               TEST_DIR=str(tmp_path), TEST_SSID="Site SSID", OTHER_SSID="",
               VISIBLE_AFTER="1", VISIBLE_ONLY_AT="0", RETRIES="0",
               DISABLE_STATUS="0", ENABLE_STATUS="0",
               CREATE_PROFILE="1", CONNECT_STATUS="4", QUERY_STATUS="0",
               DELETE_STATUS="0", LIST_FAIL_AT="", LIST_FAIL_STATUS="1")
    env.update(settings)
    return subprocess.run(["bash", "-c", HARNESS], env=env, capture_output=True,
                          text=True, timeout=15)


@pytest.mark.parametrize("connect_status", ["3", "4"])
def test_attempt_supplies_password_and_cleans_created_profile(tmp_path, connect_status):
    result = run_attempt(tmp_path, CONNECT_STATUS=connect_status)
    assert result.returncode == 0
    assert (tmp_path / "password").read_text() == "test-secret!-fail\n"
    actions = (tmp_path / "actions").read_text().splitlines()
    assert actions == [
        "connect:--ask device wifi connect Site SSID name "
        "lm-ssidpw-fail-12345678-1234-1234-1234-123456789abc",
        "inspect:-g connection.uuid connection show id "
        "lm-ssidpw-fail-12345678-1234-1234-1234-123456789abc",
        "delete:connection delete uuid aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    ]
    assert not (tmp_path / "profile").exists()


def test_failed_attempt_without_profile_needs_no_delete(tmp_path):
    result = run_attempt(tmp_path, CREATE_PROFILE="0")
    assert result.returncode == 0
    assert "delete:" not in (tmp_path / "actions").read_text()


def test_prompt_eof_after_profile_creation_is_cleaned_and_loop_continues(tmp_path):
    result = run_attempt(tmp_path, CONNECT_STATUS="1")
    assert result.returncode == 0
    assert not (tmp_path / "profile").exists()
    assert "nmcli exited 1" in (tmp_path / "sim.log").read_text()


def test_missing_network_is_reported_and_retried(tmp_path):
    result = run_attempt(tmp_path, CONNECT_STATUS="10", CREATE_PROFILE="0")
    assert result.returncode == 0
    assert "target network not found" in (tmp_path / "sim.log").read_text()


def test_missing_ssid_skips_connection_and_profile_cleanup(tmp_path):
    result = run_attempt(tmp_path, VISIBLE_AFTER="99", OTHER_SSID="Site SSID extra")
    assert result.returncode == 0
    assert not (tmp_path / "actions").exists()
    assert not (tmp_path / "password").exists()
    assert "SSID not visible (1/5); skipping attempt" in (tmp_path / "sim.log").read_text()
    assert int((tmp_path / "scan_count").read_text()) == 20
    assert len((tmp_path / "scans").read_text().splitlines()) > 1


def test_radio_resets_only_after_five_missing_scans(tmp_path):
    result = run_attempt(tmp_path, VISIBLE_AFTER="999", RETRIES="4")
    assert result.returncode == 0
    assert (tmp_path / "actions").read_text().splitlines() == [
        "radio:radio wifi off", "radio:radio wifi on"
    ]
    assert int((tmp_path / "scan_count").read_text()) == 100
    assert (tmp_path / "radio_at").read_text().splitlines() == ["100", "100"]


def test_ssid_reappears_after_radio_reset(tmp_path):
    result = run_attempt(tmp_path, VISIBLE_AFTER="101", RETRIES="5")
    assert result.returncode == 0
    actions = (tmp_path / "actions").read_text().splitlines()
    assert actions[:2] == ["radio:radio wifi off", "radio:radio wifi on"]
    assert actions[2].startswith("connect:")
    assert actions[-1].startswith("delete:")


def test_visible_ssid_resets_consecutive_miss_count(tmp_path):
    result = run_attempt(tmp_path, VISIBLE_AFTER="999", VISIBLE_ONLY_AT="81", RETRIES="8")
    assert result.returncode == 0
    actions = (tmp_path / "actions").read_text().splitlines()
    assert actions[0].startswith("connect:")
    assert all(not action.startswith("radio:") for action in actions)
    assert (tmp_path / "sim.log").read_text().count("SSID not visible (1/5)") == 2


@pytest.mark.parametrize("settings", [{"DISABLE_STATUS": "7"}, {"ENABLE_STATUS": "8"}])
def test_radio_reset_failure_stops_retry_but_still_enables(tmp_path, settings):
    result = run_attempt(tmp_path, VISIBLE_AFTER="999", RETRIES="4", **settings)
    assert result.returncode != 0
    assert (tmp_path / "actions").read_text().splitlines() == [
        "radio:radio wifi off", "radio:radio wifi on"
    ]
    assert "Wi-Fi radio reset failed" in (tmp_path / "sim.log").read_text()


def test_waits_until_ssid_is_visible_before_connecting(tmp_path):
    result = run_attempt(tmp_path, VISIBLE_AFTER="4")
    assert result.returncode == 0
    assert int((tmp_path / "scan_count").read_text()) == 4
    assert (tmp_path / "actions").read_text().startswith("connect:")


@pytest.mark.parametrize("ssid", ["Site:SSID", r"Site\SSID", "-test"])
def test_scan_matches_special_ssid_names(tmp_path, ssid):
    result = run_attempt(tmp_path, TEST_SSID=ssid)
    assert result.returncode == 0
    assert f"connect:--ask device wifi connect {ssid} name " in (
        tmp_path / "actions"
    ).read_text()


@pytest.mark.parametrize("settings", [
    {"DELETE_STATUS": "7"},
    {"QUERY_STATUS": "8"},
    {"CONNECT_STATUS": "1", "CREATE_PROFILE": "0"},
    {"CONNECT_STATUS": "0"},
])
def test_errors_are_reported_and_stop_the_attempt(tmp_path, settings):
    result = run_attempt(tmp_path, **settings)
    assert result.returncode != 0
    assert "[ssidpw_fail]" in (tmp_path / "sim.log").read_text()
    if "CONNECT_STATUS" in settings:
        assert not (tmp_path / "profile").exists()


def assert_list_error_stops_without_side_effects(tmp_path, result, listings):
    """A timeout with a list error stops the sim: nonzero exit, no radio, connect or delete."""
    assert result.returncode != 0
    assert not (tmp_path / "actions").exists()
    assert not (tmp_path / "password").exists()
    assert int((tmp_path / "scan_count").read_text()) == listings
    log = (tmp_path / "sim.log").read_text()
    assert "nmcli wifi list failed (exit status 5); retrying" in log
    assert "[ssidpw_fail] SSID scan failed; stopping, Wi-Fi not cycled" in log


def test_list_error_on_first_scan_waits_out_cap_then_stops(tmp_path):
    # The error does not cut the wait short: all 20 listings run, then the sim stops.
    result = run_attempt(tmp_path, VISIBLE_AFTER="999", LIST_FAIL_AT="1", LIST_FAIL_STATUS="5")
    assert_list_error_stops_without_side_effects(tmp_path, result, listings=20)
    assert "SSID not visible" not in (tmp_path / "sim.log").read_text()


def test_list_error_after_a_missed_attempt_waits_out_cap_then_stops(tmp_path):
    # Attempt 1 uses list calls 1-20 and misses (1/5); attempt 2 runs calls 21-40,
    # with call 21 failing. Its timeout has a list error, so it is not a second miss.
    result = run_attempt(tmp_path, VISIBLE_AFTER="999", RETRIES="1",
                         LIST_FAIL_AT="21", LIST_FAIL_STATUS="5")
    assert_list_error_stops_without_side_effects(tmp_path, result, listings=40)
    log = (tmp_path / "sim.log").read_text()
    assert log.count("SSID not visible (1/5)") == 1
    assert "(2/5)" not in log


def test_transient_list_error_then_visible_ssid_connects_without_reset(tmp_path):
    # Listing 1 errors, listing 2 is valid and shows the SSID: the attempt proceeds.
    result = run_attempt(tmp_path, VISIBLE_AFTER="2", LIST_FAIL_AT="1", LIST_FAIL_STATUS="5")
    assert result.returncode == 0
    actions = (tmp_path / "actions").read_text().splitlines()
    assert actions[0].startswith("connect:")
    assert all(not action.startswith("radio:") for action in actions)
    assert int((tmp_path / "scan_count").read_text()) == 2
    log = (tmp_path / "sim.log").read_text()
    assert "nmcli wifi list failed (exit status 5); retrying" in log
    assert "SSID 'Site SSID' seen after 1s" in log
    assert "SSID not visible" not in log
