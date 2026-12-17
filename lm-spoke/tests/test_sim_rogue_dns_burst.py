"""Rogue DNS Burst: script behaviour on a fake host, plus wiring/parity checks."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLIENTS = ROOT / "clients"
STATE_NAME = "rogue_dns_burst.state"

NMCLI = '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
root = os.environ['TEST_ROOT']
with open(root + '/calls', 'a') as f:
    f.write(' '.join(args) + '\\n')
if args[:2] in (['device', 'modify'], ['connection', 'up'], ['device', 'reapply']):
    sys.exit(0)
if args[0] == '-t':
    print('wlan0:wifi:connected')
else:
    values = {'GENERAL.CON-UUID': 'test-uuid', 'IP4.ADDRESS': '192.0.2.10/24',
              'IP4.GATEWAY': '192.0.2.1', 'IP4.DNS': '192.0.2.1',
              'ipv4.method': 'auto', 'DHCP4.OPTION': 'lease = yes'}
    print(values[args[1]])
'''


def prepare(tmp_path, *, with_dig=True, domains="a.test b.test"):
    """Redirect the real script/parser/common into tmp and fake host commands."""
    for name in ("rogue_dns_burst.sh", "ini-parser.sh", "common.sh"):
        source = "rogue_dns_burst_v2.sh" if name == "rogue_dns_burst.sh" else name
        text = (CLIENTS / "linux" / source).read_text()
        (tmp_path / name).write_text(text.replace("/usr/local/scripts", str(tmp_path)))
    (tmp_path / "simulation.conf").write_text(
        "[address]\nrogue_dns_burst_server=192.0.2.53\n"
        f"rogue_dns_burst_domains={domains}\n[simulation]\n"
        "rogue_dns_burst_dhcp_interval=1800\nrogue_dns_burst_duration=2\n"
        "rogue_dns_burst_browse_interval=1\nrogue_dns_burst_rate=3\n"
        "rogue_dns_burst_max_pending=5\n[tester]\n"
    )
    (tmp_path / "VERSION").write_text("test\n")
    (tmp_path / STATE_NAME).write_text(json.dumps(dict(
        phase="dhcp", start=0, adapter="wlan0", address="192.0.2.10/24",
        gateway="192.0.2.1", dns="192.0.2.1", connection="test-uuid")))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "nmcli").write_text(NMCLI)
    # No default route: a real `ip route` on a Linux runner finds a gateway, and the
    # burst loop then pings it and holds instead of sending queries.
    tools = {"timeout": 'shift 3\nexec "$@"\n', "ip": "exit 0\n"}
    if with_dig:
        tools["dig"] = 'echo "dig $*" >> "$TEST_ROOT/dig_calls"\n'
    for name, body in tools.items():
        (bin_dir / name).write_text("#!/bin/bash\n" + body)
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    return dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                TEST_ROOT=str(tmp_path), HOSTNAME="tester-client")


def reserve(tmp_path, *, token="tok", age=0, extra=""):
    """Write the launch reservation the arming orchestrator leaves before it starts the worker."""
    import time
    (tmp_path / "rogue_dns_burst.launch").write_text(f"reserved {token} {int(time.time()) - age} {extra}\n")


def run(tmp_path, env, *mode):
    """Run the redirected script with a hard timeout. The default is the orchestrator's armed
    launch: a fresh reservation first, then `--armed <token>`."""
    if not mode:
        reserve(tmp_path)
        mode = ("--armed", "tok")
    args = mode
    return subprocess.run(["bash", str(tmp_path / "rogue_dns_burst.sh"), *args], env=env,
                          capture_output=True, text=True, timeout=30)


def _mutations(tmp_path):
    """The nmcli calls that change the link; empty when nothing was touched."""
    calls = tmp_path / "calls"
    lines = calls.read_text().splitlines() if calls.exists() else []
    return [c for c in lines if c.startswith(("device modify", "connection up", "device reapply"))]


def test_burst_queries_rogue_server_round_robin_then_restores_dhcp(tmp_path):
    """The static window sends dig queries at the server; DHCP is restored after."""
    env = prepare(tmp_path)
    result = run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    digs = (tmp_path / "dig_calls").read_text().splitlines()
    assert digs and all("@192.0.2.53" in d and "+time=2" in d and "+tries=1" in d for d in digs)
    assert any(" a.test " in d for d in digs) and any(" b.test " in d for d in digs)
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls.index(next(c for c in calls if c.startswith("device modify"))) < \
        calls.index(next(c for c in calls if c.startswith("connection up")))


def _restore_only(tmp_path, env):
    """Run the redirected burst script in its recovery-only mode."""
    return subprocess.run(["bash", str(tmp_path / "rogue_dns_burst.sh"), "--restore-only"], env=env,
                          capture_output=True, text=True, timeout=30)


def test_burst_restore_only_rolls_back_static_without_starting_a_burst(tmp_path):
    """A force-stopped burst's saved static state is restored to DHCP; no window starts."""
    env = prepare(tmp_path)
    state = json.loads((tmp_path / STATE_NAME).read_text())
    state["phase"] = "static"
    (tmp_path / STATE_NAME).write_text(json.dumps(state))
    result = _restore_only(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"
    calls = (tmp_path / "calls").read_text()
    assert "connection up uuid test-uuid ifname wlan0" in calls and "device modify" not in calls
    assert not (tmp_path / "dig_calls").exists()


def test_burst_restore_only_with_dhcp_or_no_state_changes_nothing(tmp_path):
    """Nothing to roll back: exit 0 with no network call, no burst, and no state written."""
    env = prepare(tmp_path)
    before = (tmp_path / STATE_NAME).read_text()
    assert _restore_only(tmp_path, env).returncode == 0
    assert (tmp_path / STATE_NAME).read_text() == before
    (tmp_path / STATE_NAME).unlink()
    assert _restore_only(tmp_path, env).returncode == 0
    assert not (tmp_path / STATE_NAME).exists()
    assert not (tmp_path / "calls").exists() and not (tmp_path / "dig_calls").exists()


def test_check_mode_reports_ready_without_touching_the_link(tmp_path):
    """--check on a due, ready host exits 0 and changes nothing: no state write, no nmcli mutation, no query."""
    env = prepare(tmp_path)
    before = (tmp_path / STATE_NAME).read_text()
    assert run(tmp_path, env, "--check").returncode == 0
    assert (tmp_path / STATE_NAME).read_text() == before
    assert _mutations(tmp_path) == [] and not (tmp_path / "dig_calls").exists()


def test_check_mode_exit_codes_for_not_due_pending_restore_and_missing_state(tmp_path):
    """--check: 10 not due, 11 a saved static state needs a restore, 10 and a fresh timer when no state exists."""
    env = prepare(tmp_path)
    state = json.loads((tmp_path / STATE_NAME).read_text())
    (tmp_path / STATE_NAME).write_text(json.dumps(dict(state, start=int(__import__("time").time()))))
    assert run(tmp_path, env, "--check").returncode == 10
    (tmp_path / STATE_NAME).write_text(json.dumps(dict(state, phase="static")))
    assert run(tmp_path, env, "--check").returncode == 11
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "static"
    (tmp_path / STATE_NAME).unlink()
    assert run(tmp_path, env, "--check").returncode == 10
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"
    assert _mutations(tmp_path) == []


def test_check_mode_not_ready_cases_exit_10_and_a_bad_state_exits_1(tmp_path):
    """--check: an invalid server is "not ready" (10); an unreadable state is an error (1); neither touches the link."""
    env = prepare(tmp_path)
    conf = (tmp_path / "simulation.conf").read_text()
    (tmp_path / "simulation.conf").write_text(conf.replace("rogue_dns_burst_server=192.0.2.53", "rogue_dns_burst_server="))
    assert run(tmp_path, env, "--check").returncode == 10
    (tmp_path / "simulation.conf").write_text(conf)
    (tmp_path / STATE_NAME).write_text("{not json")
    assert run(tmp_path, env, "--check").returncode == 1
    assert run(tmp_path, env).returncode == 1
    assert _mutations(tmp_path) == []


@pytest.mark.parametrize("phase", ["dhcp", "static", "missing"])
def test_legacy_launch_without_arguments_never_changes_the_network(tmp_path, phase):
    """An old scheduler cannot run or restore a burst without the new scheduler's guards."""
    env = prepare(tmp_path)
    state_path = tmp_path / STATE_NAME
    state = json.loads(state_path.read_text())
    state["phase"] = phase
    if phase == "missing":
        state_path.unlink()
    else:
        state_path.write_text(json.dumps(state))
    before = state_path.read_bytes() if state_path.exists() else None
    plain = subprocess.run(["bash", str(tmp_path / "rogue_dns_burst.sh")], env=env, capture_output=True,
                           text=True, timeout=30)
    assert plain.returncode == 1 and "updated scheduler required" in plain.stdout
    assert not (tmp_path / "calls").exists() and not (tmp_path / "dig_calls").exists()
    assert (state_path.read_bytes() if state_path.exists() else None) == before


@pytest.mark.parametrize("case", ["no_file", "wrong_token", "stale", "future", "garbage", "no_token_arg"])
def test_armed_worker_without_a_live_matching_reservation_never_touches_the_link(tmp_path, case):
    """The handoff is verifiable: --armed needs the reservation the orchestrator wrote first."""
    env = prepare(tmp_path)
    if case == "wrong_token":
        reserve(tmp_path, token="other")
    elif case == "stale":
        reserve(tmp_path, age=61)
    elif case == "future":
        reserve(tmp_path, age=-600)
    elif case == "garbage":
        (tmp_path / "rogue_dns_burst.launch").write_text("reserved tok notanumber\n")
    elif case == "no_token_arg":
        reserve(tmp_path)
    args = ("--armed",) if case == "no_token_arg" else ("--armed", "tok")
    result = run(tmp_path, env, *args)
    assert result.returncode == 1 and "reservation" in result.stdout
    assert _mutations(tmp_path) == [] and not (tmp_path / "dig_calls").exists()
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"


def test_armed_worker_accepts_a_reservation_the_orchestrator_already_extended_with_a_pid(tmp_path):
    """The orchestrator rewrites the reservation with PID:TICK after the launch; the token still matches."""
    env = prepare(tmp_path)
    reserve(tmp_path, extra="123:456")
    assert run(tmp_path, env, "--armed", "tok").returncode == 0
    assert _mutations(tmp_path)


@pytest.mark.parametrize("junk", ['{"phase": "dhcp", "start": 1} trailing', '{"phase": "dhcp", "start": "1"}',
                                  '{"phase": "dhcp", "start": true}', '{"phase": "dhcp", "start": -1}',
                                  '["phase", "dhcp"]', '{"phase": "dhcp"', 'phase "dhcp" start 5'])
def test_malformed_rogue_dns_state_with_a_dhcp_substring_is_never_a_restored_state(tmp_path, junk):
    """A damaged rogue_dns.state must not pass as dhcp just because it contains a valid-looking phase."""
    env = prepare(tmp_path)
    (tmp_path / "rogue_dns.state").write_text(junk)
    assert run(tmp_path, env, "--check").returncode == 1
    armed = run(tmp_path, env)
    assert armed.returncode == 1 and "not restored" in armed.stdout
    assert _mutations(tmp_path) == []


@pytest.mark.parametrize("junk", ['{"phase": "dhcp", "start": 1} trailing', '{"phase": "dhcp", "start": "1"}',
                                  '{"phase": "dhcp", "start": true}'])
def test_malformed_burst_state_is_unreadable_for_every_mode(tmp_path, junk):
    """The worker's own state is strict JSON too: it refuses network changes rather than guessing."""
    env = prepare(tmp_path)
    (tmp_path / STATE_NAME).write_text(junk)
    assert run(tmp_path, env, "--check").returncode == 1
    assert run(tmp_path, env).returncode == 1
    assert _restore_only(tmp_path, env).returncode == 1
    assert _mutations(tmp_path) == []


@pytest.mark.parametrize("name,marker", [("linux/rogue_dns_burst_v2.sh", "# rogue_dns_burst_protocol=2")])
def test_workers_carry_the_exact_capability_marker_line(name, marker):
    """The protocol workers advertise their coordinated-launch behavior."""
    assert marker in (CLIENTS / name).read_text().splitlines()


@pytest.mark.parametrize("platform,worker,scheduler", [
    ("linux", "rogue_dns_burst_v2.sh", "simulation.sh"),
])
def test_scheduler_pins_the_corresponding_worker_digest(platform, worker, scheduler):
    """A worker update must update its scheduler's pinned digest in the same change."""
    digest = hashlib.sha256((CLIENTS / platform / worker).read_bytes()).hexdigest()
    assert digest in (CLIENTS / platform / scheduler).read_text()


def test_old_linux_scheduler_still_runs_legacy_worker(tmp_path):
    """An old scheduler continues its previous no-argument behavior during a staged rollout."""
    env = prepare(tmp_path)
    legacy = (CLIENTS / "linux/rogue_dns_burst.sh").read_text().replace("/usr/local/scripts", str(tmp_path))
    (tmp_path / "rogue_dns_burst.sh").write_text(legacy)
    result = subprocess.run(["bash", str(tmp_path / "rogue_dns_burst.sh")], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dig_calls").exists() and _mutations(tmp_path)
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"


def test_rogue_dns_static_state_defers_check_and_refuses_an_armed_run(tmp_path):
    """While rogue_dns left the link manual: --check passes (the orchestrator restores it first), --armed refuses untouched."""
    env = prepare(tmp_path)
    (tmp_path / "rogue_dns.state").write_text(json.dumps(dict(phase="static", start=0)))
    assert run(tmp_path, env, "--check").returncode == 0
    armed = run(tmp_path, env)
    assert armed.returncode == 1 and "rogue_dns static state not restored" in armed.stdout
    assert _mutations(tmp_path) == []
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"
    (tmp_path / "rogue_dns.state").write_text(json.dumps(dict(phase="dhcp", start=0)))
    assert run(tmp_path, env).returncode == 0
    assert _mutations(tmp_path)


def test_failed_restore_after_the_burst_keeps_the_static_state(tmp_path):
    """A restore that fails leaves phase=static for the orchestrator's next recovery, and the run exits non-zero."""
    env = prepare(tmp_path)
    nmcli = (tmp_path / "bin" / "nmcli").read_text().replace(
        "if args[:2] in (['device', 'modify']", "if args[:2] == ['connection', 'up']: sys.exit(1)\nif args[:2] in (['device', 'modify']")
    (tmp_path / "bin" / "nmcli").write_text(nmcli)
    result = run(tmp_path, env)
    assert result.returncode != 0
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "static"


def test_burst_skipped_without_dig(tmp_path):
    """No dig: log it, still run the browse window and restore DHCP."""
    env = prepare(tmp_path, with_dig=False)
    # The host may ship dig: expose only the tools the script needs, not dig.
    import shutil
    for tool in ("bash", "python3", "date", "awk", "sed", "grep", "sleep", "paste", "head",
                 "tee", "cat", "mv", "rm", "kill", "dirname", "basename", "tr", "id",
                 "whoami", "hostname", "uname", "mkdir", "chmod", "ping", "ip", "pgrep", "env"):
        found = shutil.which(tool)
        if found and not (tmp_path / "bin" / tool).exists():
            (tmp_path / "bin" / tool).symlink_to(found)
    env["PATH"] = str(tmp_path / "bin")
    result = run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "dig not installed" in result.stdout
    assert json.loads((tmp_path / STATE_NAME).read_text())["phase"] == "dhcp"


def test_script_has_no_self_kill_and_shared_throttle():
    """Uses the shared ceiling + breaker, never pkill, and only READS rogue_dns's state."""
    text = (CLIENTS / "linux/rogue_dns_burst_v2.sh").read_text()
    assert "pkill" not in text
    assert not re.search(r"(>|Set-Content|Move-Item).*rogue_?[dD]ns(State|_state)", text)
    sh = (CLIENTS / "linux/rogue_dns_burst_v2.sh").read_text()
    for helper in ("dns_ceiling_rate", "dns_gw_confirmed_down", "dns_ceiling_penalize", "dns_gw_stable"):
        assert helper in sh


def test_override_keys_and_buckets():
    """Flag and knobs are overridable on Linux; every bucket has the flag."""
    keys = ["rogue_dns_burst", "rogue_dns_burst_server", "rogue_dns_burst_dhcp_interval",
            "rogue_dns_burst_duration", "rogue_dns_burst_browse_interval",
            "rogue_dns_burst_rate", "rogue_dns_burst_max_pending", "rogue_dns_burst_domains"]
    lib = (CLIENTS / "lib/common.sh").read_text()
    for key in keys:
        assert re.search(rf"\b{key}\b", lib)
    conf = (ROOT / "configs/simulation.conf").read_text()
    assert len(re.findall(r"^rogue_dns_burst=off$", conf, re.M)) == 10
    assert "rogue_dns_burst_server=\n" in conf


def test_orchestrators_and_dashboards_dispatch_it():
    """The Linux orchestrator dispatches the new script behind its flag."""
    linux = (CLIENTS / "linux/simulation.sh").read_text()
    # Armed by the pause helper after a readiness check, never launched from the dispatch list.
    assert '"$worker" --check' in linux and '"$worker" --armed "$token"' in linux
    assert 'run_simulation "rogue_dns_burst.sh"' not in linux
    assert "rogue_dns_burst" in (CLIENTS / "linux/dashboard.sh").read_text()


def test_rogue_dns_burst_is_not_in_default_quarantine_exclusions():
    """Clients keep an IP, so a client with none is a bad dongle: not excluded."""
    from sim_quota_engine import QT_EXCLUDE_NONISOLATING_SIMS, _default_qt_exclude_sims
    assert "rogue_dns_burst" in QT_EXCLUDE_NONISOLATING_SIMS
    assert "rogue_dns_burst" not in _default_qt_exclude_sims()
