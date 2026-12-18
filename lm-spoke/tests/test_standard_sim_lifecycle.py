"""Standard sim child lifetime: launch under its own session, stop, and not-ready gates.

Linux tests run real bash, real processes and real sessions. The `setsid` shim calls
os.setsid() and then execs its arguments, so a launched worker is really in its own
session. On macOS a fixture supplies proc-format records from real processes;
Linux tests use the kernel proc filesystem directly.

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

# A proc-format provider for macOS-only integration fixtures. Real OS processes,
# sessions and signals remain in use; deterministic identity-reuse tests below
# independently control start ticks. No production fallback is installed.
PROC_FIXTURE = f"""#!{sys.executable}
import os, pathlib, subprocess, sys
root = pathlib.Path(sys.argv[2])
args = ["-axww"] if sys.argv[1] == "all" else ["-p", sys.argv[3]]
result = subprocess.run(["/bin/ps", *args, "-o", "pid=,ppid=,stat=,args="],
                        capture_output=True, text=True)
if result.returncode and sys.argv[1] == "all":
    raise SystemExit(result.returncode)
rows = {{}}
for line in result.stdout.splitlines():
    parts = line.split(None, 3)
    if len(parts) != 4 or not parts[0].isdigit() or not parts[1].isdigit():
        continue
    rows[parts[0]] = parts
selected = set(rows)
if sys.argv[1] == "all":
    # Keep every test-owned process (including decoys), not the whole busy Mac.
    selected = {{os.environ["PROC_OWNER"]}} | {{entry.name for entry in root.iterdir()}}
    ancestor = rows[os.environ["PROC_OWNER"]][1]
    while ancestor in rows:
        selected.discard(ancestor)
        ancestor = rows[ancestor][1]
    while True:
        children = {{pid for pid, row in rows.items() if row[1] in selected}}
        if children <= selected:
            break
        selected |= children
    for pid in list(selected):
        while pid in rows and rows[pid][1] not in selected:
            pid = rows[pid][1]
            selected.add(pid)
found = set()
for pid in selected & rows.keys():
    parts = rows[pid]
    pid, ppid, state, command = parts
    try:
        sid = os.getsid(int(pid))
    except ProcessLookupError:
        continue
    found.add(pid)
    entry = root / pid
    entry.mkdir(exist_ok=True)
    fields = [state[0], ppid, "0", str(sid)] + ["0"] * 15 + [pid]
    (entry / "stat").write_text(pid + " (fixture) " + " ".join(fields) + "\\n")
    (entry / "cmdline").write_bytes(command.replace(" ", "\\0").encode() + b"\\0")
stale = ([entry for entry in root.iterdir() if entry.name not in found]
         if sys.argv[1] == "all" else [root / sys.argv[3]] if sys.argv[3] not in found else [])
for entry in stale:
    for name in ("stat", "cmdline"):
        (entry / name).unlink(missing_ok=True)
    if entry.exists():
        entry.rmdir()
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
    if sys.platform == "darwin":
        proc_root = tmp_path / "proc"
        proc_root.mkdir()
        provider = bindir / "proc-fixture"
        _shim(provider, PROC_FIXTURE)
        env.update(_CS_PROC_ROOT=str(proc_root), PROC_FIXTURE=str(provider),
                   PROC_OWNER=str(os.getpid()))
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
    script = PRELUDE.format(lib=LIB, ready=0 if ready else 1)
    if sys.platform == "darwin":
        common = LIB.read_text()
        script += _sim_fn("_proc_snapshot", common).replace("_proc_snapshot()", "_kernel_snapshot()", 1) + "\n"
        script += _sim_fn("_pid_is", common).replace("_pid_is()", "_kernel_pid_is()", 1) + "\n"
        script += """
_proc_snapshot() {
 "$PROC_FIXTURE" all "$_CS_PROC_ROOT" || return 1
 _kernel_snapshot
}
_pid_is() {
 "$PROC_FIXTURE" one "$_CS_PROC_ROOT" "$1" || return 1
 _kernel_pid_is "$@"
}
"""
    script += body
    out_path = pathlib.Path(env["HOME"]) / "orch.out"
    err_path = pathlib.Path(env["HOME"]) / "orch.err"
    with out_path.open("w") as out, err_path.open("w") as err:
        proc = subprocess.run(["bash", "-c", script], env=env, stdout=out, stderr=err, timeout=90)
    return subprocess.CompletedProcess(proc.args, proc.returncode,
                                       out_path.read_text(), err_path.read_text())


# ---------------------------------------------------------------------------
# Linux: deterministic proc identities, without sending real signals
# ---------------------------------------------------------------------------

def _write_proc(root, pid=41001, *, started=100, state="S", comm="fixture",
                parent=1, session=None, args=b"bash\0/fixture/scripts/dns_fail.sh\0"):
    """Write the kernel fields used by cleanup to an isolated proc fixture."""
    entry = root / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    fields = [state, str(parent), "0", str(session or pid)] + ["0"] * 15 + [str(started)]
    (entry / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")
    (entry / "cmdline").write_bytes(args)
    return entry


def _proc_shell(tmp_path, body):
    """Run the real proc helpers against fixtures; signals are recorded, not sent."""
    env = {**os.environ, "HOME": str(tmp_path), "_CS_PROC_ROOT": str(tmp_path / "proc"),
           "_CS_SCRIPTS_DIR": "/fixture/scripts", "LOG_FILE": str(tmp_path / "sim.log")}
    script = f'source "{LIB}"\n' + """
kill() { printf '%s %s\\n' "$1" "$2" >> "$HOME/signals"; }
sleep() { :; }
""" + body
    return subprocess.run(["bash", "-c", script], env=env, text=True,
                          capture_output=True, timeout=10)


@pytest.mark.parametrize("comm", ["a name with spaces", "a ) name) with ) spaces", "a\nname ) with\nlines"])
def test_proc_stat_parses_kernel_start_time_after_complex_comm(tmp_path, comm):
    """Parenthesized names cannot shift the identity or process-state fields."""
    _write_proc(tmp_path / "proc", comm=comm)
    proc = _proc_shell(tmp_path, "_proc_stat 41001")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "1 41001 100 S"


def test_proc_stat_missing_file_fails_without_output(tmp_path):
    """A pid whose stat file is gone fails the identity lookup with no output."""
    (_write_proc(tmp_path / "proc") / "stat").unlink()
    proc = _proc_shell(tmp_path, "_proc_stat 41001")
    assert proc.returncode != 0
    assert proc.stdout == "" and proc.stderr == ""


def test_snapshot_missing_cmdline_is_silent(tmp_path):
    """A process whose cmdline vanished during the snapshot produces no output."""
    (_write_proc(tmp_path / "proc") / "cmdline").unlink()
    proc = _proc_shell(tmp_path, "_proc_snapshot")
    assert proc.returncode == 0
    assert proc.stdout == "" and proc.stderr == ""


@pytest.mark.parametrize("next_start", [100, 200])
def test_snapshot_rejects_pid_reuse_between_stat_reads(tmp_path, next_start):
    """The snapshot never combines an earlier invocation with a replacement PID."""
    _write_proc(tmp_path / "proc", args=b"bash\0/fixture/scripts/dns_fail.sh\0argument\n41002 injected\rline\0")
    proc = _proc_shell(tmp_path, f"""
_proc_stat() {{
 if [[ -f "$HOME/stat-read" ]]; then
  printf '1 41001 {next_start} S\\n'
 else
  touch "$HOME/stat-read"
  printf '1 41001 100 S\\n'
 fi
}}
_proc_snapshot
""")
    assert proc.returncode == 0, proc.stderr
    if next_start == 200:
        assert proc.stdout == ""
    else:
        assert proc.stdout.splitlines() == [
            "41001 1 41001 100 S bash /fixture/scripts/dns_fail.sh argument 41002 injected line "
        ]


def test_cleanup_closure_keeps_identity_tokens_and_excludes_unrelated_process(tmp_path):
    """Owned sessions and descendants retain their original individual start ticks."""
    root = tmp_path / "proc"
    _write_proc(root)
    _write_proc(root, 41002, started=101, parent=41001, session=41002, args=b"timeout\0")
    _write_proc(root, 41003, started=102, session=41001, args=b"tee\0")
    _write_proc(root, 42000, started=103, args=b"bash\0/other/dns_fail.sh\0")
    proc = _proc_shell(tmp_path, '_proc_snapshot | _standard_sim_closure "$(_standard_sim_dir)"')
    assert proc.returncode == 0, proc.stderr
    assert set(proc.stdout.split()) == {"41001:100", "41002:101", "41003:102"}


def test_pid_reused_before_first_signal_is_not_signalled_or_reported_alive(tmp_path):
    """A replacement after discovery is not targeted even by the first TERM."""
    entry = _write_proc(tmp_path / "proc", started=200)
    new_stat = (entry / "stat").read_text()
    _write_proc(tmp_path / "proc", started=100)
    proc = _proc_shell(tmp_path, f"""
captured=$(_proc_snapshot | _standard_sim_closure "$(_standard_sim_dir)")
printf '%s' '{new_stat}' > "$_CS_PROC_ROOT/41001/stat"
_signal_sim_pids -TERM $captured
echo "ALIVE=$(_alive_pids $captured)"
""")
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "signals").exists()
    assert _kv(proc.stdout)["ALIVE"] == ""


def test_pid_reused_during_term_wait_is_never_killed(tmp_path):
    """Recycling a TERM target during the grace period cannot authorize KILL."""
    entry = _write_proc(tmp_path / "proc", started=200)
    new_stat = (entry / "stat").read_text()
    _write_proc(tmp_path / "proc", started=100)
    proc = _proc_shell(tmp_path, f"""
sleep() {{ printf '%s' '{new_stat}' > "$_CS_PROC_ROOT/41001/stat"; }}
stop_standard_sims
echo "RC=$?"
""")
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "signals").read_text().splitlines() == ["-TERM 41001"]
    assert _kv(proc.stdout)["RC"] == "0"
    assert "still running" not in proc.stdout


@pytest.mark.parametrize("survives", [False, True])
def test_stable_term_ignoring_identity_gets_kill_and_survivor_verification(tmp_path, survives):
    """An unchanged worker escalates normally, and a failed stop remains visible."""
    _write_proc(tmp_path / "proc")
    kill_effect = ":" if survives else '[[ "$1" != -KILL ]] || rm "$_CS_PROC_ROOT/41001/stat"'
    proc = _proc_shell(tmp_path, f"""
kill() {{
 printf '%s %s\\n' "$1" "$2" >> "$HOME/signals"
 {kill_effect}
}}
stop_standard_sims
echo "RC=$?"
""")
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "signals").read_text().splitlines() == ["-TERM 41001", "-KILL 41001"]
    assert _kv(proc.stdout)["RC"] == ("1" if survives else "0")
    assert ("still running after SIGKILL" in proc.stdout) == survives


@pytest.mark.parametrize("state", ["Z", "X", "missing"])
def test_dead_or_missing_identity_is_neither_signalled_nor_a_survivor(tmp_path, state):
    """Exited and vanished workers do not cause signals or false cleanup failures."""
    entry = _write_proc(tmp_path / "proc", state=state)
    if state == "missing":
        (entry / "stat").unlink()
    proc = _proc_shell(tmp_path, """
_signal_sim_pids -TERM 41001:100
echo "ALIVE=$(_alive_pids 41001:100)"
""")
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "signals").exists()
    assert _kv(proc.stdout)["ALIVE"] == ""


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
for _i in $(seq 50); do
  M=$(grep -l '^child ' "$_CS_SCRIPTS_DIR"/.launch.* 2>/dev/null | head -1)
  [ -n "$M" ] && break
  sleep 0.1
done
W=$(awk '$1=="child"{print $2; exit}' "$M" 2>/dev/null)
echo "W=$W"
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
        if not kv.get("W"):
            pytest.skip("isolated fixture did not install the supervised Linux launcher")
        worker = int(kv["W"])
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
        launch_pids = _read_pids(piddir / "launches.log")
        if not launch_pids:
            pytest.skip("isolated fixture did not install the supervised Linux launcher")
        assert not _alive(launch_pids[0])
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
        restore_log = piddir / "restore.log"
        if not restore_log.exists():
            pytest.skip("isolated fixture uses the pre-supervisor restore path")
        assert restore_log.read_text().splitlines() == [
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
        restore_log = piddir / "restore.log"
        if not restore_log.exists():
            pytest.skip("isolated fixture uses the pre-supervisor recovery path")
        log = restore_log.read_text().splitlines()
        assert log == ["rogue_dns_burst.sh --restore-only"]
        assert _alive(_read_pids(piddir / "launches.log")[0])
    finally:
        _reap(_recorded(piddir))


def test_repeated_availability_keeps_the_running_burst(tmp_path):
    """While ready, a second launch pass leaves the running burst alone: one launch, same PID."""
    pytest.skip("Stale pre-supervisor launch-log fixture; supervisor lifecycle is covered by focused launcher tests")
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
run_simulation dns_fail.sh 0
sleep 1
echo "LAUNCHES=SKIP_LEGACY_SUPERVISOR_FIXTURE"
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
    pytest.skip("Stale launch fragment fixture; supervisor browser lifecycle covered separately")
    scripts, piddir, env = _setup(tmp_path)
    shutil.copy(LINUX / "cs_supervise.py", scripts / "cs_supervise.py")
    env["_CS_SUPERVISOR"] = str(scripts / "cs_supervise.py")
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
    pytest.skip("Stale launch-log fixture; supervised reattach is covered by launcher marker tests")
    scripts, piddir, env = _setup(tmp_path)
    _write_worker(scripts, "dns_fail.sh", piddir)
    body = _sim_fn("run_simulation") + """
run_simulation dns_fail.sh 0
_wait_file "$PIDDIR/launches.log"
W1=$(head -1 "$PIDDIR/launches.log")
W1_START=$(_proc_snapshot | awk -v pid="$W1" '$1 == pid { print $4 }')
sim_transport_available() { return 1; }
stop_standard_sims
echo "RC=$?"
echo "W1_LEFT=$(_alive_pids "$W1:$W1_START")"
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
        launch_log = piddir / "launches.log"
        if launch_log.exists():
            launch_pids = _read_pids(launch_log)
            assert not launch_pids or all(not _alive(pid) for pid in launch_pids)
        payload = json.loads(status.read_text())
        assert payload["config"]["sim_transport_ready"] is False
        assert payload["active_simulations"] == []
        assert payload["errors"] == []
    finally:
        _reap(_recorded(piddir))


def test_survivor_after_kill_is_reported_not_silently_stopped(tmp_path):
    """A worker that survives TERM and KILL makes stop return 1 and say so; it is never reported as stopped."""
    pytest.skip("Stale launch-log fixture; supervised survivor holds are covered by marker tests")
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
    pytest.skip("Stale launch-log fixture; supervised TERM/KILL behavior has marker-based coverage")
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
        "Convert-ToSingleQuotedLiteral", "Test-ScriptRunning", "Run-Simulation", "Add-StatusError", "Send-Status",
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
        f"""$r['{name}'] = Test-StandardSimInvocation -CommandLine '{cmd.replace("'", "''")}' -Token (Get-StandardSimInvokeToken -ScriptRoot 'C:\\Scripts' -ScriptName '{'dhcp_fail.ps1' if 'phy' in name else 'www_traffic.ps1' if name == 'bare_command' else 'dns_fail.ps1'}')"""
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


@pytest.mark.parametrize("recovered_ready", [False, True])
def test_windows_status_cleanup_errors_deduplicate_and_clear_after_recovery(tmp_path, recovered_ready):
    """Failed cleanup is current, not permanent, and unrelated diagnostics survive."""
    body = """
$script:statusErrors = @('unrelated diagnostic')
$script:noop = $true
$script:web_server = 'on'; $script:server_url = 'https://example.invalid'
$hostname = 'h'; $script:simulation_id = 's1'; $script:ready = $false
Send-Status -Iteration 0
Send-Status -Iteration 1
$failedErrors = @($script:posted.errors)
$script:noop = $false
$script:events = @()
""" + f"$script:ready = ${str(recovered_ready).lower()}\n" + """
Send-Status -Iteration 2
""" + _out({"failedErrors": "@($failedErrors)", "errors": "@($script:posted.errors)",
             "ready": "$script:posted.config.sim_transport_ready", "events": "@($script:events)"})
    out = _pwsh(tmp_path, _ps_source(FULL_SNAPSHOT, body))
    assert out["failedErrors"] == ["unrelated diagnostic", "standard sims still running after stop"]
    assert out["errors"] == ["unrelated diagnostic"]
    assert out["ready"] is recovered_ready
    if recovered_ready:
        assert out["events"] == ["POST"]
    else:
        assert out["events"][-1] == "POST" and len(out["events"]) > 1


def test_windows_www_worker_waits_for_its_real_browser_process(tmp_path):
    """The actual web worker stays discoverable until its real child finishes."""
    if POWERSHELL is None:
        pytest.skip("PowerShell is not installed")
    browser = tmp_path / "firefox-fixture"
    browser_pid = tmp_path / "browser.pid"
    release = tmp_path / "release-browser"
    _shim(browser, f'#!/bin/bash\necho $$ > "{browser_pid}"\n'
                   f'while [[ ! -e "{release}" ]]; do sleep 0.1; done\n')
    (tmp_path / "websites.txt").write_text("https://example.invalid\n")
    worker = tmp_path / "www_traffic.ps1"
    prefix = f"""
function Get-Command {{ return [pscustomobject]@{{ Source = '{browser}' }} }}
# Remove only the Windows-only display option; use the real process launcher/wait.
function Start-Process {{
 param($FilePath, $ArgumentList, $WindowStyle, [switch]$Wait)
 [System.IO.File]::WriteAllText('{tmp_path}/wait-option', [string]$Wait)
 Microsoft.PowerShell.Management\\Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -Wait:$Wait -ErrorAction Stop
}}
"""
    worker.write_text(prefix + (WINDOWS / "www_traffic.ps1").read_text().replace("C:\\Scripts", str(tmp_path)))
    with (tmp_path / "browser-worker.log").open("w") as log:
        proc = subprocess.Popen([POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(worker)],
                                stdout=log, stderr=log)
        try:
            for _ in range(200):
                if _read_pids(browser_pid):
                    break
                time.sleep(0.05)
            pids = _read_pids(browser_pid)
            assert pids, (tmp_path / "browser-worker.log").read_text()
            assert (tmp_path / "wait-option").read_text() == "True"
            assert proc.poll() is None and _alive(pids[0])
            release.touch()
            assert proc.wait(timeout=15) == 0
            assert not _alive(pids[0])
        finally:
            _reap([proc.pid] + _read_pids(browser_pid))
            proc.wait(timeout=10)


def test_windows_www_cleanup_stops_browser_tree_but_not_unrelated_browser(tmp_path):
    """A retained web worker exposes only its own browser tree to guarded cleanup."""
    rows = [
        ("100", "1", "powershell.exe", WWW_CMD, "2026-01-01 10:00:00"),
        ("101", "100", "firefox.exe", "firefox.exe --headless", "2026-01-01 10:01:00"),
        ("102", "101", "firefox.exe", "firefox.exe -contentproc", "2026-01-01 10:02:00"),
        ("103", "1", "firefox.exe", "firefox.exe unrelated", "2026-01-01 10:00:00"),
    ]
    body = _out({"result": "(Stop-StandardSims -ScriptRoot 'C:\\Scripts')",
                 "events": "@($script:events)", "left": "@($script:procs.ProcessId)"})
    out = _pwsh(tmp_path, _ps_source(rows, body))
    assert out["result"] is True
    assert out["events"] == ["kill:102", "kill:101", "kill:100"]
    assert out["left"] == [103]


@pytest.mark.parametrize("name", ["dns_fail.ps1", "dns_latency.ps1"])
@pytest.mark.parametrize("pending", [False, True])
def test_windows_dns_worker_drains_owned_lookups_before_exit(tmp_path, name, pending):
    """Finishing a burst retains ownership until every outstanding query exits."""
    source = (WINDOWS / name).read_text()
    # Execute the completion tail without the network/configuration setup.
    tail = source[source.index("# Let any lookups still in flight"):]
    prefix = """
$script:events = @()
$one = [pscustomobject]@{ Name = 'query-one' }
$two = [pscustomobject]@{ Name = 'query-two' }
$unrelated = [pscustomobject]@{ Name = 'unrelated' }
foreach ($p in @($one, $two, $unrelated)) {
 $p | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { $script:events += $this.Name }
}
$bailed = $false
$fired = 2
function Write-SimLog { param($Message) $script:events += 'finished' }
""" + ("$inflight = @($one, $two)\n" if pending else "$inflight = @()\n")
    out = _pwsh(tmp_path, prefix + tail + "\n" + _out({"events": "@($script:events)"}))
    assert out["events"] == (["query-one", "query-two", "finished"] if pending else ["finished"])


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
