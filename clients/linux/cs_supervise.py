#!/usr/bin/env python3
"""Launch supervisor for client-sim workers (Linux).

Usage: cs_supervise.py MARKER [--never-signal] -- COMMAND [ARGS...]

The scheduler creates MARKER (a launch marker, see common.sh "launch markers") under the
scripts lock and then starts this program. It:

1. becomes a session leader and a child subreaper (PR_SET_CHILD_SUBREAPER), so every
   descendant of COMMAND that loses its parent is re-parented to this process instead of
   init, whatever session or process group it moved to;
2. appends "super PID" to MARKER, starts COMMAND and appends "child PID";
3. reaps the command and every adopted descendant, and appends "done RC" (fsynced) only
   when waitpid reports no children left AND the liveness pipe every descendant inherits
   has reached end-of-file.

It never writes "done" on any other path. If the subreaper cannot be set it appends
"noreaper REASON" and does not start the command. Any unexpected error, or this process
being killed, leaves the marker without "done": the scheduler then reports network_hold
until a reboot proves the launch gone. RC is the command's exit status, or 128+N when it
was killed by signal N; a non-zero RC says nothing about the network being restored.

Signals: SIGINT/SIGHUP are ignored. SIGTERM forwards SIGTERM to every direct child (the
command and adopted orphans) and to every other process still in this supervisor's session
(only its descendants can be there), repeatedly while new ones appear; SIGUSR2 does the same
with SIGKILL. A descendant that left the session and is not yet re-parented here is not
signalled; it is still waited for. With --never-signal (apt/dpkg) nothing is ever forwarded: the supervisor only
waits. A child owned by another user (sudo) cannot be signalled; it is waited for.

What this cannot prove: a request already handed to NetworkManager, systemd or another
daemon over D-Bus keeps running after the requesting process is gone. Such daemons are
not descendants, so neither the subreaper nor the pipe sees them.
"""
import ctypes
import os
import select
import signal
import sys
import time

PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37
_TEST_ENV = "CS_SUPERVISE_TEST_SUBREAPER"

_forward = 0          # 0 = none, else the signal to forward to every direct child
_signalled = {}       # (pid, start) -> last signal forwarded to it


def _on_term(signum, frame):
    """Set the TERM forward request unless KILL is already active."""
    global _forward
    if _forward != signal.SIGKILL:
        _forward = signal.SIGTERM


def _on_usr2(signum, frame):
    """Set the KILL forward request for SIGUSR2."""
    global _forward
    _forward = signal.SIGKILL


def _append(fd, line):
    """Append one newline, fsync it, and fail on a short write."""
    data = (line + "\n").encode()
    if os.write(fd, data) != len(data):
        raise OSError("short write to marker")
    os.fsync(fd)


def _subreaper():
    """Return None when this process is now a child subreaper, else the reason it is not."""
    forced = os.environ.get(_TEST_ENV, "")
    if forced == "fail":
        return "forced failure (test)"
    if not sys.platform.startswith("linux"):
        # Test-only: other platforms have no subreaper; the liveness pipe still drains.
        return None if forced == "skip" else "not Linux"
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            return "prctl: " + os.strerror(ctypes.get_errno())
        value = ctypes.c_int(0)
        if libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(value), 0, 0, 0) != 0 or value.value != 1:
            return "prctl: subreaper flag not set"
    except (OSError, AttributeError) as exc:
        return "prctl unavailable: %s" % exc
    return None


def _children():
    """Return live direct/session identities as (pid, start) pairs.

    Processes are read from Linux /proc or a macOS ps fallback. Each identity
    includes the start time so a recycled pid is never signalled as the old child.
    The reaping loop, not this best-effort list, decides whether "done" is safe.
    """
    me = os.getpid()
    found = set()
    if sys.platform.startswith("linux"):
        # Linux: enumerate /proc entries; unreadable proc tables fail closed at the caller.
        try:
            names = os.listdir("/proc")
        except OSError:
            return found
        for name in names:
            if not name.isdigit() or int(name) == me:
                continue
            try:
                # Parse post-comm fields: [1] is PPID, [3] is session.
                with open("/proc/%s/stat" % name) as f:
                    stat = f.read()
                fields = stat[stat.rindex(")") + 2:].split()
                if int(fields[1]) == me or int(fields[3]) == me:
                    found.add((int(name), fields[19]))
            except (OSError, ValueError, IndexError):
                continue
        return found
    try:
        import subprocess
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid="],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 3 and int(parts[0]) != me and str(me) in (parts[1], parts[2]):
                found.add((int(parts[0]), ""))
    except Exception:
        pass
    return found


def _forward_signal(never_signal):
    """Forward the pending signal once to each live direct/session member."""
    if not _forward or never_signal:
        return
    for key in _children():
        if _signalled.get(key) == _forward:
            continue
        # A child is unreaped, and a session member was just read with its start time, so a
        # recycled pid is not signalled (barring reuse inside this instant).
        try:
            os.kill(key[0], _forward)
        except OSError:
            pass  # gone, or another user's (sudo): it is waited for, not signalled
        _signalled[key] = _forward


def _status(status):
    """Convert a waitpid status to a shell-compatible exit code."""
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 125


def main(argv):
    """Install the subreaper, run the command, drain descendants, and record done."""
    try:
        sep = argv.index("--")
    except ValueError:
        sys.stderr.write("usage: cs_supervise.py MARKER [--never-signal] -- COMMAND...\n")
        return 2
    opts, command = argv[1:sep], argv[sep + 1:]
    if not opts or not command:
        sys.stderr.write("usage: cs_supervise.py MARKER [--never-signal] -- COMMAND...\n")
        return 2
    marker, flags = opts[0], opts[1:]
    if any(f != "--never-signal" for f in flags):
        sys.stderr.write("cs_supervise: unknown option\n")
        return 2
    never_signal = "--never-signal" in flags
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGUSR2, _on_usr2)
    # The marker must already exist (the scheduler made it under the lock).
    fd = os.open(marker, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.setsid()
    except OSError:
        pass  # already a session leader
    reason = _subreaper()
    if reason is not None:
        _append(fd, "noreaper " + "".join(c if c.isalnum() else "_" for c in reason)[:80])
        sys.stderr.write("cs_supervise: cannot become a child subreaper (%s); not started\n" % reason)
        return 3
    _append(fd, "super %d" % os.getpid())
    rfd, wfd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(rfd)
            os.set_inheritable(wfd, True)
            for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGUSR2, signal.SIGPIPE):
                signal.signal(sig, signal.SIG_DFL)
            os.environ["CS_SUPERVISE_PIPE_FD"] = str(wfd)
            os.execvp(command[0], command)
        finally:
            os._exit(127)
    os.close(wfd)
    _append(fd, "child %d" % pid)
    rc = None
    children_left = True
    eof = False
    while children_left or not eof:
        _forward_signal(never_signal)
        if children_left:
            try:
                while True:
                    got, status = os.waitpid(-1, os.WNOHANG)
                    if got == 0:
                        break
                    if got == pid:
                        rc = _status(status)
            except ChildProcessError:
                children_left = False
        if not eof:
            ready, _, _ = select.select([rfd], [], [], 0.2)
            if ready:
                if not os.read(rfd, 4096):
                    eof = True
        else:
            time.sleep(0.2)
    if rc is None:
        rc = 125
    _append(fd, "done %d" % rc)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
