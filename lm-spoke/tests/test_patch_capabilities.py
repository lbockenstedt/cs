"""Exercise both generated CS service capability profiles without installing."""
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("listener", ["0", "1"])
def test_sudo_capabilities_are_bounded_not_ambient(listener):
    """The sudo child can switch identity; the spoke cannot."""
    text = (Path(__file__).resolve().parents[1] / "install_cs.sh").read_text()
    section = text[:text.index("cat > /etc/systemd/system/lm-cs.service")]
    script = section[section.rindex("SUDO_CAPS="):] + '\nprintf "%s\\n" "$CAP_LINES"'
    lines = subprocess.check_output(["bash", "-eu", "-c", script], text=True,
                                    env={"CS_AGENT_LISTENER": listener})
    caps = dict(line.split("=", 1) for line in lines.splitlines())
    ambient = {"CAP_SYSLOG"} | ({"CAP_NET_BIND_SERVICE"} if listener == "1" else set())
    assert set(caps["AmbientCapabilities"].split()) == ambient
    assert set(caps["CapabilityBoundingSet"].split()) == ambient | {
        "CAP_SETUID", "CAP_SETGID", "CAP_SETPCAP", "CAP_AUDIT_WRITE"}
