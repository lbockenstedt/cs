"""Standard sim child lifetime: launch under its own session, stop, and not-ready gates.

Linux tests run real bash, real processes and real sessions. The `setsid` shim calls
os.setsid() and then execs its arguments, so a launched worker is really in its own
session. On macOS, where `ps` has no `sid` column, a `ps` shim adds the session id with
os.getsid(). Production code keeps the native ps and setsid of Linux.

Windows tests run the real PowerShell functions over an injected Win32_Process
snapshot. A fake taskkill removes processes from that snapshot, and the fakes record
the call order.

Every test records its PIDs and kills them in a finally block.
"""

import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
LINUX = ROOT / "clients" / "linux"
LIB = ROOT / "clients" / "lib" / "common.sh"
WINDOWS = ROOT / "clients" / "windows"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

# Runs the command in a new session (os.setsid), then execs it, like util-linux setsid.
SETSID_SHIM = f"""#!{sys.executable}
import os, sys
try:
    os.setsid()
except OSError:
    pass
os.execvp(sys.argv[1], sys.argv[1:])
"""

# macOS ps has no sid column. For a `sid=` request this adds the session id from
# os.getsid. Any other call passes straight through to the real ps.
PS_SHIM = f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
if any("sid=" in a for a in args):
    out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,args="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            sid = os.getsid(int(parts[0]))
        except OSError:
            sid = 0
        print(f"{{parts[0]}} {{parts[1]}} {{sid}} {{parts[2]}}")
else:
    os.execv("/bin/ps", ["/bin/ps", *args])
"""

# A standard sim worker. It appends its PID to launches.log and starts a grandchild
# that moves to its OWN process group (as GNU timeout does) and records its PID.
WORKER = """#!/bin/bash
export PIDDIR="{piddir}"
echo $$ >> "$PIDDIR/launches.log"
{trap}
{py} -c 'import os,time; os.setpgid(0,0); open(os.environ["PIDDIR"] + "/esc.pids", "a").write(str(os.getpid()) + "\\n"); time.sleep(600)' &
wait
"""


def _alive(pid):
    """True when the PID is running. A zombie counts as not running."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _reap(pids):
    """Kill the PIDs this test started. Used in every test's finally block."""
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _read_pids(path):
    """Return the integers in a PID file, or [] when it does not exist."""
    if not path.exists():
        return []
    return [int(x) for x in path.read_text().split() if x.strip().isdigit()]


def _recorded(piddir):
    """Every PID the workers wrote to the test PID directory."""
    return (_read_pids(piddir / "launches.log") + _read_pids(piddir / "esc.pids")
            + _read_pids(piddir / "legacy-child.pids") + _read_pids(piddir / "peer.pids"))


def _kv(stdout):
    """Parse KEY=value lines from the bash output. Other lines are ignored."""
    return dict(line.split("=", 1) for line in stdout.splitlines() if re.match(r"^[A-Z_0-9]+=", line))


def _shim(path, text):
    """Write an executable shim."""
    path.write_text(text)
    path.chmod(0o755)


def _setup(tmp_path):
    """Create the shim bin, scripts dir and PID dir; return (scripts, piddir, env)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _shim(bindir / "setsid", SETSID_SHIM)
    if sys.platform == "darwin":
        _shim(bindir / "ps", PS_SHIM)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    piddir = tmp_path / "pids"
    piddir.mkdir()
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "_CS_SCRIPTS_DIR": str(scripts),
        "LOG_FILE": str(tmp_path / "sim.log"),
        "PIDDIR": str(piddir),
        "HOME": str(tmp_path),
    }
    return scripts, piddir, env


def _write_worker(scripts, name, piddir, trap=""):
    """Write a standard sim worker script. trap="trap '' TERM" makes it ignore TERM."""
    path = scripts / name
    path.write_text(WORKER.format(piddir=piddir, trap=trap, py=sys.executable))
    path.chmod(0o755)


def _sim_fn(name, source=None):
    """Return one top-level bash function from simulation.sh (or the given text)."""
    text = source if source is not None else (LINUX / "simulation.sh").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}", text, re.M | re.S)
    assert match, name
    return match.group(0)


PRELUDE = """
source "{lib}"
_rsleep() {{ :; }}
sim_transport_available() {{ return {ready}; }}
_wait_file() {{ for _i in $(seq 100); do [ -s "$1" ] && return 0; sleep 0.1; done; return 1; }}
"""


def _orch(env, body, *, ready=True):
    """Run `body` as the orchestrator: a bash that sources the live common.sh.

    stdout and stderr go to files, not pipes. Background children inherit them, so
    a pipe would stay open until the children exit and the test would hang.
    """
    script = PRELUDE.format(lib=LIB, ready=0 if ready else 1) + body
    out_path = pathlib.Path(env["HOME"]) / "orch.out"
    err_path = pathlib.Path(env["HOME"]) / "orch.err"
    with out_path.open("w") as out, err_path.open("w") as err:
        proc = subprocess.run(["bash", "-c", script], env=env, stdout=out, stderr=err, timeout=90)
    return subprocess.CompletedProcess(proc.args, proc.returncode,
                                       out_path.read_text(), err_path.read_text())


# ---------------------------------------------------------------------------
# Linux: real processes
# ---------------------------------------------------------------------------

def test_stop_takes_worker_its_session_and_group_escapee(tmp_path):
    """A standard worker's grandchild in its own process group (GNU timeout style) is stopped with it."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    tee_pids = []
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/esc.pids"
echo "ESC=$(head -1 "$PIDDIR/esc.pids")"
echo "ESC_PGID=$(ps -o pgid= -p $(head -1 "$PIDDIR/esc.pids") | tr -d ' ')"
W=$(head -1 "$PIDDIR/launches.log")
T=$(ps -axo pid=,args= | awk -v lg="$_CS_SCRIPTS_DIR/sim.log" '$2 ~ /tee$/ && $3=="-a" && $4==lg {print $1; exit}')
echo "TEE=$T"
echo "WSID=$(@PY@ -c 'import os,sys; print(os.getsid(int(sys.argv[1])))' $W)"
echo "TEESID=$(@PY@ -c 'import os,sys; print(os.getsid(int(sys.argv[1])))' $T)"
stop_standard_sims
echo "RC=$?"
echo "ORCH_OK"
""".replace("@PY@", sys.executable)
    try:
        proc = _orch(env, body)
        kv = _kv(proc.stdout)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert kv["RC"] == "0" and "ORCH_OK" in proc.stdout
        worker = _read_pids(piddir / "launches.log")[0]
        esc = int(kv["ESC"])
        # The escapee really is in its own process group, distinct from the orchestrator.
        assert int(kv["ESC_PGID"]) == esc
        assert not _alive(worker)
        assert not _alive(esc)
        # The DNS launcher's tee is in the worker's own session, and it is stopped too.
        tee = int(kv["TEE"])
        tee_pids.append(tee)
        assert kv["WSID"] == kv["TEESID"] == str(worker)
        assert not _alive(tee)
    finally:
        _reap(_recorded(piddir) + tee_pids)


def test_stop_spares_decoys_t3_update_other_path_and_orchestrator(tmp_path):
    """Only exact standard worker paths are stopped. Other paths, T3, update, client_offline and the orchestrator survive."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    other = tmp_path / "other"
    other.mkdir()
    decoy_scripts = {
        "other-path": other / "dns_fail.sh",
        "t3": scripts / "iot_sim.sh",
        "update": scripts / "update.sh",
        "client_offline": scripts / "client_offline.sh",
    }
    for path in decoy_scripts.values():
        path.write_text("exec sleep 600\n")
    decoys = [subprocess.Popen(["bash", str(path)], start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
              for path in decoy_scripts.values()]
    # A non-bash process that only mentions the standard path is not a worker either.
    decoys.append(subprocess.Popen(["sh", "-c", f"exec sleep 600 # {scripts}/dns_fail.sh"], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    try:
        time.sleep(0.5)
        body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
stop_standard_sims
echo "RC=$?"
echo "ORCH_OK"
"""
        proc = _orch(env, body)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "RC=0" in proc.stdout and "ORCH_OK" in proc.stdout
        assert not _alive(_read_pids(piddir / "launches.log")[0])
        assert all(_alive(d.pid) for d in decoys), "a decoy or T3/update/orchestrator process was stopped"
    finally:
        _reap([d.pid for d in decoys] + _recorded(piddir))


def test_legacy_worker_in_shared_session_stops_without_killing_session(tmp_path):
    """A pre-upgrade worker that shares the orchestrator's session has only its tree stopped; the session survives."""
    scripts, piddir, env = _setup(tmp_path)
    (scripts / "download.sh").write_text(
        f'export PIDDIR="{piddir}"\n'
        'echo $$ >> "$PIDDIR/launches.log"\n'
        'sleep 600 &\n'
        'echo $! >> "$PIDDIR/legacy-child.pids"\n'
        'wait\n'
    )
    body = """
bash "$_CS_SCRIPTS_DIR/download.sh" &
sleep 600 &
SIB=$!
_wait_file "$PIDDIR/legacy-child.pids"
echo "SIB=$SIB"
stop_standard_sims
echo "RC=$?"
echo "ORCH_OK"
"""
    sibling = None
    try:
        proc = _orch(env, body)
        kv = _kv(proc.stdout)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert kv["RC"] == "0" and "ORCH_OK" in proc.stdout
        sibling = int(kv["SIB"])
        # The sibling shares the session the orchestrator ran in.
        assert os.getsid(sibling) == os.getsid(0)
        assert _alive(sibling), "the shared session was killed"
        assert not _alive(_read_pids(piddir / "launches.log")[0])
        assert not _alive(_read_pids(piddir / "legacy-child.pids")[0])
    finally:
        _reap(([sibling] if sibling else []) + _recorded(piddir))


def test_legacy_worker_under_another_session_spares_its_unrelated_peers(tmp_path):
    """A pre-upgrade worker inside ANOTHER orchestrator's session has only its tree stopped; peers there survive."""
    scripts, piddir, env = _setup(tmp_path)
    (scripts / "download.sh").write_text(
        f'export PIDDIR="{piddir}"\n'
        'echo $$ >> "$PIDDIR/launches.log"\n'
        'sleep 600 &\n'
        'echo $! >> "$PIDDIR/legacy-child.pids"\n'
        'wait\n'
    )
    # A second orchestrator in its own session runs the legacy worker plus an unrelated
    # peer (think update.sh): same session as the worker, but never a standard sim.
    other = subprocess.Popen(
        ["bash", "-c",
         f'bash "{scripts}/download.sh" & exec -a peer sleep 600 & echo $! >> "{piddir}/peer.pids"; wait'],
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if (piddir / "legacy-child.pids").exists() and (piddir / "peer.pids").exists():
                break
            time.sleep(0.1)
        peer = _read_pids(piddir / "peer.pids")[0]
        worker = _read_pids(piddir / "launches.log")[0]
        assert os.getsid(peer) == os.getsid(worker) == other.pid != os.getsid(0)
        proc = _orch(env, "stop_standard_sims\necho \"RC=$?\"\n")
        assert proc.returncode == 0 and _kv(proc.stdout)["RC"] == "0", proc.stdout + proc.stderr
        assert not _alive(worker)
        assert not _alive(_read_pids(piddir / "legacy-child.pids")[0])
        assert _alive(peer), "an unrelated peer in the legacy worker's session was killed"
        assert _alive(other.pid), "the other orchestrator's session leader was killed"
    finally:
        _reap([other.pid] + _recorded(piddir))
        other.wait(timeout=10)


def _rogue_recovery_body(scripts):
    """Fake rogue scripts that record their arguments, and a recovery call."""
    for name in ("rogue_dns.sh", "rogue_dns_burst.sh"):
        (scripts / name).write_text(
            f'echo "{name} $*" >> "$PIDDIR/restore.log"\n'
            '[[ -n "${FAIL_RESTORE:-}" ]] && exit 1\nexit 0\n')
    return _sim_fn("recover_rogue_dns_state") + "\nrecover_rogue_dns_state\necho \"ORCH_OK\"\n"


def test_rogue_recovery_runs_restore_only_when_no_worker_is_running(tmp_path):
    """Each outer pass restores both rogue sims (flags are irrelevant) and logs a failure instead of hiding it."""
    scripts, piddir, env = _setup(tmp_path)
    body = _rogue_recovery_body(scripts)
    try:
        proc = _orch(env, body)
        assert "ORCH_OK" in proc.stdout, proc.stdout + proc.stderr
        assert (piddir / "restore.log").read_text().splitlines() == [
            "rogue_dns.sh --restore-only", "rogue_dns_burst.sh --restore-only"]
        (piddir / "restore.log").unlink()
        proc = _orch(dict(env, FAIL_RESTORE="1"), body)
        assert proc.stdout.count("restore-only failed; saved state kept") == 2, proc.stdout
    finally:
        _reap(_recorded(piddir))


def test_rogue_recovery_never_interrupts_a_running_worker(tmp_path):
    """A running rogue_dns worker is left alone; only the idle sim is recovered."""
    scripts, piddir, env = _setup(tmp_path)
    body = _rogue_recovery_body(scripts)
    (scripts / "rogue_dns.sh").write_text(
        f'echo $$ >> "{piddir}/launches.log"\nsleep 600 &\necho $! >> "{piddir}/peer.pids"\nwait\n')
    body = _sim_fn("run_simulation") + """
run_simulation rogue_dns.sh 0
_wait_file "$PIDDIR/launches.log"
""" + body
    try:
        proc = _orch(env, body)
        assert "ORCH_OK" in proc.stdout, proc.stdout + proc.stderr
        log = (piddir / "restore.log").read_text().splitlines() if (piddir / "restore.log").exists() else []
        assert log == ["rogue_dns_burst.sh --restore-only"]
        assert _alive(_read_pids(piddir / "launches.log")[0])
    finally:
        _reap(_recorded(piddir))


def test_repeated_availability_keeps_the_running_burst(tmp_path):
    """While ready, a second launch pass leaves the running burst alone: one launch, same PID."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
run_simulation dns_fail.sh 0
sleep 1
echo "LAUNCHES=$(wc -l < "$PIDDIR/launches.log" | tr -d ' ')"
stop_standard_sims
echo "ORCH_OK"
"""
    try:
        proc = _orch(env, body)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert _kv(proc.stdout)["LAUNCHES"] == "1"
    finally:
        _reap(_recorded(piddir))


def test_not_ready_launcher_starts_nothing(tmp_path):
    """With no matching transport, run_simulation returns before any process check or launch."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + "\nrun_simulation dns_fail.sh 0\necho \"RC=$?\"\necho ORCH_OK\n"
    try:
        proc = _orch(env, body, ready=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert _kv(proc.stdout)["RC"] == "1"
        assert not (piddir / "launches.log").exists()
    finally:
        _reap(_recorded(piddir))


def test_process_snapshot_failure_never_launches_another_worker(tmp_path):
    """Unknown worker ownership is logged and fails closed instead of duplicating."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + """
_proc_snapshot() { return 1; }
run_simulation dns_fail.sh 0
"""
    try:
        result = _orch(env, body)
        assert result.returncode == 0
        assert "cannot read the process table; skipping launch" in result.stderr
        assert not (piddir / "launches.log").exists()
    finally:
        _reap(_recorded(piddir))


@pytest.mark.parametrize("with_limiter", [False, True])
def test_www_browser_is_stopped_with_other_standard_workers(tmp_path, with_limiter):
    """Scheduled browsers keep their URL and separate ownership until cleanup."""
    scripts, piddir, env = _setup(tmp_path)
    browser = tmp_path / "bin" / "firefox-esr"
    _shim(browser, f'#!/bin/bash\necho $$ >> "{piddir}/browser.pid"\n'
                  f'echo "$2" >> "{piddir}/urls.log"\nexec sleep 600\n')
    if with_limiter:
        _shim(tmp_path / "bin" / "cpulimit", '#!/bin/bash\nshift 3\nexec "$@"\n')
    source = (LINUX / "simulation.sh").read_text()
    if "run_www_traffic()" in source:
        shutil.copy(LINUX / "www_traffic.sh", scripts / "www_traffic.sh")
        shutil.copy(LIB, scripts / "common.sh")
        worker = scripts / "www_traffic.sh"
        worker.write_text(worker.read_text().replace("/usr/local/scripts/", f"{scripts}/"))
        launch = _sim_fn("run_www_traffic") + '\nrun_www_traffic "https://example.invalid"\n'
    else:
        launch = re.search(
            r"^     if command -v cpulimit.*?^     fi$", source, re.M | re.S,
        ).group(0)
    body = 'url="https://example.invalid"\n' + launch + launch + """
_wait_file "$PIDDIR/browser.pid" || exit 1
for _i in $(seq 100); do
 [ "$(wc -l < "$PIDDIR/browser.pid")" -ge 2 ] && break
 sleep 0.1
done
stop_standard_sims
echo "RC=$?"
"""
    try:
        result = _orch(env, body)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _kv(result.stdout)["RC"] == "0"
        pids = _read_pids(piddir / "browser.pid")
        assert len(pids) == 2
        assert all(not _alive(pid) for pid in pids)
        assert (piddir / "urls.log").read_text().splitlines() == ["https://example.invalid"] * 2
    finally:
        _reap(_read_pids(piddir / "browser.pid"))


def test_reattach_restarts_only_after_cleanup(tmp_path):
    """After a not-ready cleanup, the old worker is gone before a new worker starts on reattach."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
W1=$(head -1 "$PIDDIR/launches.log")
sim_transport_available() { return 1; }
stop_standard_sims
echo "RC=$?"
echo "W1_LEFT=$(_alive_pids $W1)"
sim_transport_available() { return 0; }
run_simulation dns_fail.sh 0
for _i in $(seq 100); do [ "$(wc -l < "$PIDDIR/launches.log" | tr -d ' ')" -ge 2 ] && break; sleep 0.1; done
echo "LAUNCHES=$(wc -l < "$PIDDIR/launches.log" | tr -d ' ')"
stop_standard_sims
echo "ORCH_OK"
"""
    try:
        proc = _orch(env, body)
        kv = _kv(proc.stdout)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert kv["RC"] == "0" and kv["W1_LEFT"] == ""
        assert kv["LAUNCHES"] == "2"
        first, second = _read_pids(piddir / "launches.log")[:2]
        assert first != second
    finally:
        _reap(_recorded(piddir))


def test_report_stops_workers_before_publishing_not_ready(tmp_path):
    """report_status with a not-ready transport stops the workers first, then writes ready=false."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    status = tmp_path / "client-status.json"
    report = _sim_fn("report_status").replace("/usr/local/scripts/client-status.json", str(status))
    body = _sim_fn("run_simulation") + "\n" + report + r"""
_dns_ceiling_saved() { printf 0; }
_wifi_allowed() { return 1; }
ORDER="$PIDDIR/order.log"
eval "$(declare -f stop_standard_sims | sed '1s/stop_standard_sims/_real_stop_standard_sims/')"
stop_standard_sims() { _real_stop_standard_sims; local rc=$?; echo STOP-DONE >> "$ORDER"; return $rc; }
printf() {
  if [[ "$1" == '%s\n' && "$2" == \{\"hostname\"* && "$2" == *'"sim_transport_ready":false'* ]]; then echo PUBLISH-FALSE >> "$ORDER"; fi
  builtin printf "$@"
}
web_server=on; server_url=https://example.invalid; hostname=h; simulation_id=s1; platform=linux
sim_phy=ethernet; error_log=(); dns_fail=on
sim_transport_available() { return 0; }
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
sim_transport_available() { return 1; }
report_status 0
echo "ORCH_OK"
"""
    try:
        proc = _orch(env, body)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ORCH_OK" in proc.stdout
        order = (piddir / "order.log").read_text().split()
        assert order == ["STOP-DONE", "PUBLISH-FALSE"], order
        assert not _alive(_read_pids(piddir / "launches.log")[0])
        payload = json.loads(status.read_text())
        assert payload["config"]["sim_transport_ready"] is False
        assert payload["active_simulations"] == []
        assert payload["errors"] == []
    finally:
        _reap(_recorded(piddir))


def test_survivor_after_kill_is_reported_not_silently_stopped(tmp_path):
    """A worker that survives TERM and KILL makes stop return 1 and say so; it is never reported as stopped."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir, trap="trap '' TERM")
    body = _sim_fn("run_simulation") + """
kill() { if [[ "$1" == -KILL ]]; then return 0; fi; builtin kill "$@"; }
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
stop_standard_sims
echo "RC=$?"
echo "ORCH_OK"
"""
    try:
        proc = _orch(env, body)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert _kv(proc.stdout)["RC"] == "1"
        assert "still running after SIGKILL" in proc.stdout
        assert _alive(_read_pids(piddir / "launches.log")[0])
    finally:
        _reap(_recorded(piddir))


def test_term_ignoring_worker_is_killed_and_reported_stopped(tmp_path):
    """A worker that ignores TERM is killed after the bounded wait, and the stop is verified."""
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir, trap="trap '' TERM")
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
stop_standard_sims
echo "RC=$?"
echo "ORCH_OK"
"""
    try:
        proc = _orch(env, body)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert _kv(proc.stdout)["RC"] == "0"
        assert not _alive(_read_pids(piddir / "launches.log")[0])
    finally:
        _reap(_recorded(piddir))


# ---------------------------------------------------------------------------
# Windows: real PowerShell functions over an injected Win32_Process snapshot
# ---------------------------------------------------------------------------

def _function(source, name):
    """Return one top-level PowerShell function (from its line to the closing brace)."""
    match = re.search(rf"^function {re.escape(name)} \{{\n.*?^\}}\n", source, re.S | re.M)
    assert match, name
    return match.group(0)


def _ps_proc(pid, ppid, name, cmd, created):
    """One PowerShell literal for a fake Win32_Process row. pid may be the expression $PID."""
    quoted_cmd = "'" + cmd.replace("'", "''") + "'"
    return (f"[pscustomobject]@{{ProcessId={pid}; ParentProcessId={ppid}; Name='{name}'; "
            f"CommandLine={quoted_cmd}; CreationDate=[datetime]'{created}' }}")


ROOT_CMD = r"powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $global:rn = 1; . 'C:\Scripts\dns_fail.ps1'"
WWW_CMD = r"powershell.exe -NoProfile -Command . 'C:\Scripts\www_traffic.ps1'"

# Snapshot used by most Windows tests.
#   100 standard root (dns_fail), 101/102 its tree, 109 www_traffic root, 113 dhcp_fail
#   root launched with -Phy. Decoys: 103 other path, 104 non-shell image, 105 T3,
#   106 update, 107 child of 100 created BEFORE it (reused parent PID), 112 a command
#   that only LOGS the token inside quotes. 110 is an ancestor of this shell and
#   mentions the token too, and `$PID` is this shell: both are protected.
LOGGED_CMD = r"""powershell.exe -Command Write-Host ". 'C:\Scripts\dns_fail.ps1'" """.strip()
PHY_CMD = (r"powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $global:rn = 1; "
           r". 'C:\Scripts\dhcp_fail.ps1' -Phy 'wired'")
FULL_SNAPSHOT = [
    ("100", "1", "powershell.exe", ROOT_CMD, "2026-01-01 10:00:00"),
    ("101", "100", "iperf.exe", r"iperf.exe -c server", "2026-01-01 10:01:00"),
    ("102", "101", "nslookup.exe", r"nslookup.exe example.test", "2026-01-01 10:02:00"),
    ("103", "1", "powershell.exe", r"powershell.exe -Command . 'D:\Other\dns_fail.ps1'", "2026-01-01 10:00:00"),
    ("104", "1", "notepad.exe", r"notepad.exe . 'C:\Scripts\dns_fail.ps1'", "2026-01-01 10:00:00"),
    ("105", "1", "powershell.exe", r"powershell.exe -Command . 'C:\Scripts\iot_sim.ps1'", "2026-01-01 10:00:00"),
    ("106", "1", "powershell.exe", r"powershell.exe -Command . 'C:\Scripts\update.ps1'", "2026-01-01 10:00:00"),
    ("107", "100", "cmd.exe", "cmd.exe /c stale", "2026-01-01 09:00:00"),
    ("110", "1", "powershell.exe", ROOT_CMD, "2026-01-01 10:00:00"),
    ("$PID", "110", "powershell.exe", ROOT_CMD, "2026-01-01 10:00:00"),
    ("109", "1", "powershell.exe", WWW_CMD, "2026-01-01 10:00:00"),
    ("112", "1", "powershell.exe", LOGGED_CMD, "2026-01-01 10:00:00"),
    ("113", "1", "powershell.exe", PHY_CMD, "2026-01-01 10:00:00"),
]
EXPECTED_TREE = [100, 101, 102, 109, 113]


def _ps_source(rows, body, *, ready=True, keep=None):
    """Build a PowerShell test script: fakes, the real functions, then `body`."""
    common = (WINDOWS / "common.ps1").read_text(encoding="utf-8")
    simulation = (WINDOWS / "simulation.ps1").read_text(encoding="utf-8")
    array = re.search(r"^\$script:StandardSimScripts = @\(\n.*?^\)\n", common, re.S | re.M)
    assert array, "StandardSimScripts list not found"
    procs = ",\n".join(_ps_proc(*row) for row in rows)
    keep_line = f"$keep = @({', '.join(str(k) for k in keep)})\n$script:procs = @($script:procs | Where-Object {{ $keep -contains [int]$_.ProcessId }})\n" if keep else ""
    fakes = r"""
$scriptRoot = 'C:\Scripts'
$script:statusErrors = @()
$script:events = @()
$script:noop = $false
$script:ready = $true
$script:started = 0
$script:posted = $null
$script:logs = @()
$script:procs = @(
""" + procs + r"""
)
# Fake Join-Path: native Windows backslash joining, so the test also runs under pwsh on Unix.
function Join-Path { param($Path, $ChildPath) return "$Path\$ChildPath" }
# Fake Write-SimLog: records the repo-standard log line.
function Write-SimLog { param([string]$Message) $script:logs += $Message }
# Fake Win32_Process snapshot: returns the current injected rows.
function Get-CimInstance { return $script:procs }
# Fake taskkill: records the call, then removes the PID (and, for /T, its descendants
# whose parent is already gone) from the injected snapshot, unless $script:noop is set.
function taskkill {
    $i = [array]::IndexOf($args, '/PID')
    $id = [int]$args[$i + 1]
    $tree = $args -contains '/T'
    $script:events += ('kill:' + $id + $(if ($tree) { ':T' } else { '' }))
    if ($script:noop) { return }
    $gone = @($id)
    if ($tree) {
        $changed = $true
        while ($changed) {
            $changed = $false
            foreach ($p in $script:procs) {
                if (($gone -contains [int]$p.ParentProcessId) -and -not ($gone -contains [int]$p.ProcessId)) {
                    $gone += [int]$p.ProcessId
                    $changed = $true
                }
            }
        }
    }
    $script:procs = @($script:procs | Where-Object { -not ($gone -contains [int]$_.ProcessId) })
}
function Test-SimTransportAvailable { return $script:ready }
function Start-Process { $script:started++ }
function Test-Path { return $true }
function netsh { }
function Get-AdapterInventory { return @() }
function Write-SimDebug { param([string]$Message) $script:logs += $Message }
function Invoke-WebRequest {
    [CmdletBinding()] param($Uri, $Method, $ContentType, $Body, $TimeoutSec, [switch]$UseBasicParsing)
    $script:events += 'POST'
    $script:posted = ConvertFrom-Json $Body
}
"""
    functions = "\n".join(_function(common, n) for n in (
        "Test-StandardSimInvocation", "Get-StandardSimInvokeToken", "Get-StandardSimTree", "Stop-StandardSims", "Get-StandardSimSurvivors"))
    simulation_fns = "\n".join(_function(simulation, n) for n in (
        "Convert-ToSingleQuotedLiteral", "Test-ScriptRunning", "Run-Simulation", "Send-Status",
        "Restore-RogueDnsState"))
    return fakes + array.group(0) + functions + "\n" + simulation_fns + "\n" + keep_line + body


def _pwsh(tmp_path, source):
    """Run a PowerShell test script and return its last output line as parsed JSON."""
    if POWERSHELL is None:
        pytest.skip("PowerShell is not installed; run on Windows or Linux CI with pwsh")
    path = tmp_path / "lifecycle.ps1"
    path.write_text(source + "\n", encoding="utf-8")
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(path)],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _out(pairs):
    """PowerShell that emits the named expressions as one compressed JSON object.

    Each value is an expression. Wrap commands in parentheses and arrays in @().
    """
    items = "; ".join(f"{k} = {v}" for k, v in pairs.items())
    return f"$out = [ordered]@{{ {items} }}\n$out | ConvertTo-Json -Compress -Depth 6"


def test_windows_tree_is_exact_root_plus_descendants_with_guards(tmp_path):
    """Exact invocations, their descendants, the PID-reuse guard, and this shell and its ancestor are handled correctly."""
    body = _out({
        "tree": "@(@(Get-StandardSimTree -ScriptRoot 'C:\\Scripts') | ForEach-Object { [int]$_.ProcessId } | Sort-Object)",
        "self": "$PID",
    })
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    # 100 root + 101/102 tree, 109 www root, 113 dhcp_fail root with -Phy. Not: 103-106
    # decoys, 107 reused parent PID, 110 ancestor, the shell itself, 112 logged token.
    assert out["tree"] == EXPECTED_TREE
    assert out["self"] not in out["tree"]


def test_windows_stop_uses_guarded_ids_deepest_first_and_never_taskkill_tree(tmp_path):
    """Stop kills explicit IDs, children before parents, with no /T, so a reused-parent decoy survives."""
    body = _out({
        "result": "(Stop-StandardSims -ScriptRoot 'C:\\Scripts')",
        "events": "@($script:events)",
        "remaining": "@(@($script:procs) | ForEach-Object { [int]$_.ProcessId } | Sort-Object)",
        "self": "$PID",
    })
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["result"] is True
    events = out["events"]
    assert sorted(events) == ["kill:100", "kill:101", "kill:102", "kill:109", "kill:113"], events
    assert events.index("kill:102") < events.index("kill:101") < events.index("kill:100")
    remaining = set(out["remaining"])
    # 107 is excluded by the guard, so no kill (and no /T) may reach it.
    assert {103, 104, 105, 106, 107, 110, 112, out["self"]} <= remaining
    assert not remaining & set(EXPECTED_TREE)


def test_windows_stop_skips_a_member_whose_pid_was_reused_before_the_kill(tmp_path):
    """A fresh PID + creation-time check precedes each kill, so a PID reused mid-stop is never killed."""
    body = r"""
$real = ${function:taskkill}
function taskkill {
    $i = [array]::IndexOf($args, '/PID'); $id = [int]$args[$i + 1]
    & $real @args
    if ($id -eq 102) {
        # PID 101 exits and is reused: same PID, new creation time, unrelated process.
        $script:procs = @($script:procs | Where-Object { [int]$_.ProcessId -ne 101 }) + [pscustomobject]@{
            ProcessId=101; ParentProcessId=1; Name='calc.exe'; CommandLine='calc.exe'; CreationDate=[datetime]'2026-01-02 00:00:00' }
    }
}
""" + _out({
        "result": "(Stop-StandardSims -ScriptRoot 'C:\\Scripts')",
        "events": "@($script:events)",
        "remaining": "@(@($script:procs) | ForEach-Object { [int]$_.ProcessId } | Sort-Object)",
    })
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["result"] is True
    assert "kill:101" not in out["events"], out["events"]
    assert 101 in out["remaining"]


def test_windows_stop_reports_survivors_and_logs_them(tmp_path):
    """If taskkill leaves members running, Stop retries once by guarded ID, logs, and returns false."""
    body = "$script:noop = $true\n" + _out({
        "result": "(Stop-StandardSims -ScriptRoot 'C:\\Scripts')",
        "events": "@($script:events)",
        "logs": "@($script:logs)",
    })
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["result"] is False
    assert sorted(out["events"]) == sorted(f"kill:{pid}" for pid in EXPECTED_TREE for _ in range(2))
    assert any("still running after stop" in line for line in out["logs"]), out["logs"]


def test_windows_stop_snapshot_failure_returns_false_and_logs(tmp_path):
    """A failed process snapshot is logged and reported as not stopped, never silently dropped."""
    body = "function Get-CimInstance { throw 'cim down' }\n" + _out({
        "result": "(Stop-StandardSims -ScriptRoot 'C:\\Scripts')",
        "logs": "@($script:logs)",
        "running": "(Test-ScriptRunning -ScriptName 'dns_fail.ps1')",
    })
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["result"] is False
    assert any("stop failed" in line and "cim down" in line for line in out["logs"]), out["logs"]
    assert out["running"] is True, "an unreadable process table must not look idle"


def test_windows_invocation_match_is_the_real_argv_not_logged_text(tmp_path):
    """Only a command that invokes the token (as Run-Simulation writes it) matches; logged or quoted text does not."""
    cases = {
        "launch": (ROOT_CMD, True),
        "launch_phy": (PHY_CMD, True),
        "bare_command": (WWW_CMD, True),
        "logged": (LOGGED_CMD, False),
        "other_script_suffix": (r"powershell.exe -Command . 'C:\Scripts\dns_fail.ps1.bak'", False),
    }
    lines = "\n".join(
        f"$r['{name}'] = Test-StandardSimInvocation -CommandLine '{cmd.replace("'", "''")}' -Token (Get-StandardSimInvokeToken -ScriptRoot 'C:\\Scripts' -ScriptName '{'dhcp_fail.ps1' if 'phy' in name else 'www_traffic.ps1' if name == 'bare_command' else 'dns_fail.ps1'}')"
        for name, (cmd, _) in cases.items())
    body = "$r = [ordered]@{}\n" + lines + "\n$r | ConvertTo-Json -Compress"
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out == {name: expected for name, (_, expected) in cases.items()}


@pytest.mark.parametrize("keep,expected", [
    ([103, 104, 105, 106, 112], False),   # decoys only: other path, non-shell, T3, update, logged token
    (list(range(100, 114)), True),   # the real standard root is present
], ids=["decoys-only", "root-present"])
def test_windows_single_instance_check_is_exact_path(tmp_path, keep, expected):
    """Test-ScriptRunning is true only for the exact standard path, never for a decoy."""
    body = _out({"running": "(Test-ScriptRunning -ScriptName 'dns_fail.ps1')"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body, keep=keep))
    assert out["running"] is expected


@pytest.mark.parametrize("ready,started", [(True, 1), (False, 0)], ids=["ready", "not-ready"])
def test_windows_launcher_starts_nothing_when_not_ready(tmp_path, ready, started):
    """Run-Simulation checks the transport before any Start-Process: not ready means no launch."""
    body = f"$script:ready = ${str(ready).lower()}\nRun-Simulation -ScriptName 'dns_fail.ps1'\n" + _out({
        "started": "$script:started", "events": "@($script:events)"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["started"] == started
    # Hardware gone since the last gate: the launch guard also stops the running workers.
    assert bool(out["events"]) is (not ready)


@pytest.mark.parametrize("ready", [True, False])
def test_windows_offline_window_requires_matching_hardware(tmp_path, ready):
    """The foreground offline dispatcher cannot bypass transport readiness."""
    source = (WINDOWS / "simulation.ps1").read_text()
    dispatch = re.search(
        r"^    if \(\$script:client_offline.*?^    \}", source, re.M | re.S,
    ).group(0).replace("& 'C:\\Scripts\\client_offline.ps1' $script:sim_phy", "$script:started++")
    body = (f"$script:ready = ${str(ready).lower()}\n"
            "$script:client_offline = 'on'; $script:kill_switch = 'off'\n"
            + dispatch + "\n" + _out({"started": "$script:started"}))
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["started"] == int(ready)


def test_windows_not_ready_status_stops_workers_before_posting(tmp_path):
    """Send-Status with no transport stops the standard trees, then posts ready=false with no actives."""
    body = """
$script:web_server = 'on'; $script:server_url = 'https://example.invalid'
$hostname = 'h'; $script:simulation_id = 's1'; $script:ready = $false
Send-Status -Iteration 0
""" + _out({"events": "@($script:events)", "ready": "$script:posted.config.sim_transport_ready",
             "active": "@($script:posted.active_simulations)", "errors": "@($script:posted.errors)"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["events"][-1] == "POST"
    assert all(e.startswith("kill:") for e in out["events"][:-1]) and len(out["events"]) > 1
    assert out["ready"] is False
    assert out["active"] == []
    assert out["errors"] == []


def test_windows_not_ready_status_reports_a_failed_stop_in_errors(tmp_path):
    """Workers that survive the stop are surfaced in the posted errors, and the status is still posted."""
    body = """
$script:noop = $true
$script:web_server = 'on'; $script:server_url = 'https://example.invalid'
$hostname = 'h'; $script:simulation_id = 's1'; $script:ready = $false
Send-Status -Iteration 0
""" + _out({"events": "@($script:events)", "ready": "$script:posted.config.sim_transport_ready",
             "errors": "@($script:posted.errors)"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["events"][-1] == "POST" and out["ready"] is False
    assert out["errors"] == ["standard sims still running after stop"]


@pytest.mark.parametrize("running", [False, True], ids=["idle", "dns-running"])
def test_windows_rogue_recovery_runs_every_pass_unless_the_worker_runs(tmp_path, running):
    """Restore-RogueDnsState calls -RestoreOnly for each idle rogue sim, logs a failure, and spares a running one."""
    root = tmp_path / "scripts"
    root.mkdir()
    (root / "rogue_dns.ps1").write_text(
        f"param([switch]$RestoreOnly)\nAdd-Content -LiteralPath '{root}/ran.log' -Value \"dns:$RestoreOnly\"\n")
    (root / "rogue_dns_burst.ps1").write_text("param([switch]$RestoreOnly)\nthrow 'nmcli down'\n")
    cmd = f"powershell.exe -Command . '{root}/rogue_dns.ps1'"
    rows = [("200", "1", "powershell.exe", cmd, "2026-01-01 10:00:00")] if running else []
    body = f"""
$scriptRoot = '{root}'
Remove-Item Function:\\Join-Path, Function:\\Test-Path
Restore-RogueDnsState
""" + _out({"logs": "@($script:logs)"})
    out = _pwsh(tmp_path, _ps_source(rows, body))
    ran = (root / "ran.log").read_text().split() if (root / "ran.log").exists() else []
    assert ran == ([] if running else ["dns:True"])
    # The burst script throws: logged with its name, saved state kept for the next pass.
    assert any("rogue_dns_burst.ps1 -RestoreOnly failed" in line and "nmcli down" in line for line in out["logs"])


def test_windows_ready_status_does_not_stop_anything(tmp_path):
    """Presence unchanged: a ready status posts with no kills, so nothing is cleaned or relaunched."""
    body = """
$script:web_server = 'on'; $script:server_url = 'https://example.invalid'
$hostname = 'h'; $script:simulation_id = 's1'; $script:ready = $true
Send-Status -Iteration 0
""" + _out({"events": "@($script:events)", "ready": "$script:posted.config.sim_transport_ready"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["events"] == ["POST"]
    assert out["ready"] is True
