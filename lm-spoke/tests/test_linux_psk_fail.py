"""Exercise wrong-PSK attempts without touching real networking."""

import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "clients/linux/connect_psk.sh"

HARNESS = r'''
source "$SCRIPT"
LOG_FILE="$TEST_DIR/sim.log"
ssidpw='test-secret!-fail'
_target_ssid() { printf '%s\n' 'Site SSID'; }
cat() { printf '%s\n' '12345678-1234-1234-1234-123456789abc'; }
sudo() { return 1; }
nmcli() {
  case "$1" in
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
connect_wifi_fail
'''


def run_attempt(tmp_path, **settings):
    """Run the real helper with fake NetworkManager commands."""
    env = dict(os.environ, SCRIPT=str(SCRIPT), TEST_DIR=str(tmp_path),
               CREATE_PROFILE="1", CONNECT_STATUS="4", QUERY_STATUS="0",
               DELETE_STATUS="0")
    env.update(settings)
    return subprocess.run(["bash", "-c", HARNESS], env=env, capture_output=True,
                          text=True, timeout=5)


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
