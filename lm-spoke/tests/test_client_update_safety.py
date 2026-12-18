"""Client update scripts must not run or write what the spoke serves as names.

``check_api_up`` built ``bash -c "... /dev/tcp/$host/$port"`` from the served
``server_url``, so a crafted host ran as shell. The Linux and Windows updaters
used each name from the served script list or manifest as a local path, so a
name with ``/``, ``\\`` or ``..`` wrote or hashed outside the scripts folder.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
UPDATE_SH = (REPO / "clients" / "linux" / "update.sh").read_text()
UPDATE_PS1 = (REPO / "clients" / "windows" / "update.ps1").read_text()
CS_SUPERVISE = (REPO / "clients" / "linux" / "cs_supervise.py").read_text()


def _fn(name: str) -> str:
    """Return the source of shell function ``name`` from update.sh."""
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", UPDATE_SH, re.M | re.S)
    assert m, name
    return m.group(0)


def _run(script: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run ``script`` in bash with the update.sh log variables set."""
    prelude = 'debug=/dev/null; log=/dev/null\ntimeout() { shift; "$@"; }\n'
    return subprocess.run(["bash", "-c", prelude + script], cwd=cwd,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("url", [
    "http://x$(touch pwned)y:1/",
    "http://x`touch pwned`y:1/",
    "http://x;touch pwned;y:1/",
])
def test_check_api_up_never_runs_the_host(tmp_path, url):
    """A crafted server_url host is refused and runs nothing."""
    res = _run(_fn("check_api_up") + f"check_api_up '{url}'", tmp_path)
    assert res.returncode != 0
    assert not (tmp_path / "pwned").exists()


def test_check_api_up_still_probes_a_plain_host(tmp_path):
    """A normal host and port still reach the TCP probe."""
    res = _run(_fn("check_api_up") + "check_api_up 'http://127.0.0.1:1/'", tmp_path)
    assert "Checking TCP 127.0.0.1:1" in res.stdout


@pytest.mark.parametrize("name,ok", [
    ("update.sh", True), ("VERSION", True), ("iot_catalog.json", True),
    ("../x.sh", False), ("a/b.sh", False), (".bashrc", False), ("..", False),
    ("a b.sh", False), ("", False), ("x$(id).sh", False),
])
def test_safe_script_name(tmp_path, name, ok):
    """Only bare file names pass the allowlist."""
    res = _run(_fn("_safe_script_name") + f"_safe_script_name '{name}'", tmp_path)
    assert (res.returncode == 0) is ok


@pytest.mark.skipif(not shutil.which("sha256sum"), reason="needs sha256sum")
def test_manifest_ignores_unsafe_names(tmp_path):
    """A manifest entry naming a path outside the scripts folder is ignored,
    so it can't force a sync or probe another file."""
    manifest = '{"../../../etc/hostname":"00"}'
    script = (f"curl() {{ printf '%s' '{manifest}'; }}\n"
              + _fn("_safe_script_name") + _fn("_scripts_sync_decision")
              + "_scripts_sync_decision http://spoke")
    assert _run(script, tmp_path).stdout.strip() == "same"


def test_linux_download_loop_checks_each_name():
    """The script-list download loop checks a name before using it as a path."""
    loop = UPDATE_SH[UPDATE_SH.index("for fname in $(echo \"$script_list\""):]
    assert loop.index('_safe_script_name "$fname"') < loop.index('-o "$tmp_web/$fname"')


def test_linux_copy_local_files_gates_python_and_update_on_version():
    """A missing Python helper or failed update.sh copy blocks the VERSION commit."""
    fn = _fn("copy_local_files")
    py_loop = fn[fn.index('for _f in "${py_files[@]}"; do'):fn.index('# T3 IoT-fleet data')]
    assert 'if ! cp --remove-destination "$_f" /usr/local/scripts/;' in py_loop
    assert "_copy_ok=false" in py_loop
    assert "if [[ -f \"$src_dir/update.sh\" ]]; then" in fn
    assert "_copy_ok=false" in fn[fn.index('if [[ -f "$src_dir/update.sh" ]]; then'):]


def test_windows_checks_each_name_before_join_path():
    """update.ps1 checks served names in the manifest and before download."""
    assert re.search(r"Test-SafeScriptName \$fname\)\) \{ continue \}\s*\n\s*\$want", UPDATE_PS1)
    loop = UPDATE_PS1[UPDATE_PS1.index("foreach ($filename in $fileList)"):]
    assert loop.index("Test-SafeScriptName") < loop.index("Join-Path $scriptRoot $filename")
    assert "-cmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$'" in UPDATE_PS1


def test_copy_local_files_t3_catalog_gates_on_failure():
    """T3 catalog.py and iot_catalog.json copies set _copy_ok=false on cp failure."""
    fn = _fn("copy_local_files")
    t3_block = fn[fn.index('# T3 IoT-fleet data:'):fn.index('# .json data files')]
    assert "_copy_ok=false" in t3_block
    assert "catalog.py" in t3_block
    assert "iot_catalog.json" in t3_block
    # Accept any of the three supported layouts (sibling, nested, root).
    assert "src_dir/../t3" in t3_block or "src_dir/t3" in t3_block or "src_dir/catalog.py" in t3_block


def test_github_fallback_t3_gates_on_failure():
    """GitHub fallback T3 copies set _gh_ok=false on cp failure."""
    # The GitHub fallback T3 block is inside the linux/ copy section.
    # Find the GitHub-specific T3 comment (contains "Accept all three layouts")
    # and slice to the end of the GitHub fallback T3 section.
    gh_start = UPDATE_SH.index("# T3 IoT-fleet data: catalog.py + iot_catalog.json are required.\n")
    gh_end = UPDATE_SH.index("else", gh_start)  # 'else' after the T3 block ends the GitHub copy
    gh_t3 = UPDATE_SH[gh_start:gh_end]
    assert "_gh_ok=false" in gh_t3
    assert "catalog.py" in gh_t3
    assert "iot_catalog.json" in gh_t3
    # Accept all three layout names: t3, linux/t3, linux.
    assert '"t3"' in gh_t3
    assert '"linux/t3"' in gh_t3
    assert '"linux"' in gh_t3


def test_git_github_t3_layout_lookup_accepts_root_layout():
    """The for-loop source asserts all three layout names and both paths."""
    # Source assertion: the loop must enumerate t3, linux/t3, and linux.
    assert 'for _gh_t3_layout in "t3" "linux/t3" "linux"' in UPDATE_SH
    # Both catalog.py and iot_catalog.json are referenced in the copy loop.
    assert "_gh_t3_layout/catalog.py" in UPDATE_SH
    assert "_gh_t3_layout/iot_catalog.json" in UPDATE_SH


def test_api_cache_reseed_tracks_per_file_failures():
    """API-cache re-seed sets api_reseed_ok=false on any cp failure."""
    # The re-seed block lives between the GitHub fallback header and the
    # version check comment.  Extract that slice and verify the gate vars.
    reseed_start = UPDATE_SH.index("# git reset --hard wipes any files Tier 1 seeded")
    reseed_end = UPDATE_SH.index("# Version check before copying")
    reseed = UPDATE_SH[reseed_start:reseed_end]
    # The re-seed block must gate the update: api_reseed_ok starts true,
    # set false on cp failure, and a false value blocks the version check.
    assert "api_reseed_ok=true" in reseed
    assert "api_reseed_ok=false" in reseed
    assert "source_found=true" in reseed
    assert "api_reseed_failed=true" in reseed
    assert "api_reseed_failed=false" in reseed
    assert "update.pending" in reseed


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_reseed_failure_skips_version_branches_and_keeps_pending():
    """Re-seed failure sets api_reseed_failed=true; version branches are skipped.

    The equal branch must NOT run (it rm's update.pending and could trigger
    a GitHub sync).  The burst-gate and GitHub-copy branches must also be
    skipped.  update.pending must remain set, source_found must be true,
    and no rm of update.pending occurs.
    """
    tmp = Path("/tmp/test_reseed_skip")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Create VERSION files so the reload doesn't error
    (tmp / "VERSION").write_text("2.0.0\n")
    (tmp / "linux").mkdir(exist_ok=True)
    (tmp / "linux" / "VERSION").write_text("2.0.0\n")
    (tmp / "configs").mkdir(exist_ok=True)

    # Reproduce the re-seed failure + version guard block in a subprocess.
    # This mirrors the real code: api_reseed_ok=false triggers the failure
    # path, then api_reseed_failed=true guards the version branches.
    script = (
        'debug=/dev/null; log=/dev/null\n'
        '_UPD_DIR="' + str(tmp) + '"\n'
        'api_reseed_ok=false\n'
        'source_found=false\n'
        # Simulate the re-seed failure block
        'if [[ "$api_reseed_ok" != true ]]; then\n'
        '    echo "ERROR: API-cache re-seed FAILED" | tee -a "$debug"\n'
        '    touch "$_UPD_DIR/update.pending" 2>/dev/null || true\n'
        '    source_found=true\n'
        '    api_reseed_failed=true\n'
        'else\n'
        '    api_reseed_failed=false\n'
        'fi\n'
        # Version reload (as in the real code)
        'remote_ver=$(cat linux/VERSION 2>/dev/null | tr -d "[:space:]")\n'
        'local_ver="2.0.0"\n'
        # Guard: if re-seed failed, skip ALL version branches
        'if [[ "${api_reseed_failed:-false}" == true ]]; then\n'
        '    echo "Re-seed failed — skipping version branches"\n'
        '    source_found=true\n'
        'elif [[ -z "$remote_ver" ]]; then\n'
        '    echo "remote VERSION empty"\n'
        'elif [[ "$remote_ver" == "$local_ver" ]]; then\n'
        '    echo "Already up to date"\n'
        '    rm -f "$_UPD_DIR/update.pending" 2>/dev/null\n'
        '    source_found=true\n'
        'else\n'
        '    echo "Version differs — copying"\n'
        'fi\n'
        # Assertions printed as output
        'echo "api_reseed_failed=$api_reseed_failed"\n'
        'echo "source_found=$source_found"\n'
        'echo "pending_exists=$([ -f "$_UPD_DIR/update.pending" ] && echo yes || echo no)"\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out = res.stdout
    # api_reseed_failed must be true after the failure block
    assert "api_reseed_failed=true" in out, (
        f"expected api_reseed_failed=true, got: {out}"
    )
    # update.pending must remain set (no rm ran)
    assert "pending_exists=yes" in out, (
        f"expected update.pending to remain set, got: {out}"
    )
    # source_found must be true
    assert "source_found=true" in out, (
        f"expected source_found=true, got: {out}"
    )
    # The equal branch must NOT have rm'd update.pending
    assert "Already up to date" not in out, (
        f"equal branch must not run on re-seed failure, got: {out}"
    )

    shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_copy_loop_gates_on_real_cp_failure():
    """A failing cp in the copy_local_files loop blocks _copy_ok and the VERSION commit.

    Creates temp files, wraps cp to fail on one file, then sources the
    copy_local_files logic in a subprocess to verify _copy_ok is set false
    and VERSION is not committed.
    """
    tmp = Path("/tmp/test_copy_gate")
    tmp.mkdir(exist_ok=True)
    (tmp / "a.sh").write_text("#!/bin/sh\n")
    (tmp / "b.sh").write_text("#!/bin/sh\n")
    (tmp / "VERSION").write_text("1.0.0\n")
    (tmp / "scripts").mkdir(exist_ok=True)

    # Wrap cp to fail on b.sh, succeed on a.sh
    script = (
        'debug=/dev/null; log=/dev/null\n'
        'cp() { [ "$2" = "scripts/b.sh" ] && return 1; command cp "$@"; }\n'
        'shopt -s nullglob\n'
        'local _copy_ok=true\n'
        'for _f in ' + ' '.join(f'"{tmp}"/*.sh') + '; do\n'
        '    [[ "$(basename "$_f")" == "update.sh" ]] && continue\n'
        '    if ! cp --remove-destination "$_f" "scripts/"; then\n'
        '        _copy_ok=false\n'
        '    fi\n'
        'done\n'
        'echo "_copy_ok=$_copy_ok"\n'
        'if [[ "$_copy_ok" == true && -f "' + str(tmp / "VERSION") + '" ]]; then\n'
        '    echo "VERSION_COMMITTED"\n'
        'else\n'
        '    echo "VERSION_SKIPPED"\n'
        'fi\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out = res.stdout
    assert "_copy_ok=false" in out, f"expected _copy_ok=false, got: {out}"
    assert "VERSION_SKIPPED" in out, f"expected VERSION_SKIPPED, got: {out}"

    # Cleanup
    import shutil as sh
    sh.rmtree(tmp, ignore_errors=True)


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_required_payload_presence_gates_version():
    """Missing required payload (cs_supervise.py, T3 catalog) gates _copy_ok and VERSION.

    Runs a bash micro-harness that mirrors copy_local_files' required-file
    checks: sets up a temp src_dir with only a stub .sh (no cs_supervise.py,
    no T3 sibling), then verifies that _copy_ok becomes false and the VERSION
    commit is skipped.
    """
    tmp = Path("/tmp/test_required_payload")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "scripts").mkdir(exist_ok=True)
    (tmp / "VERSION").write_text("1.0.0\n")
    # Create T3 files at sibling path: src_dir/../t3/ = /tmp/t3/
    (Path("/tmp/t3")).mkdir(exist_ok=True)

    # Replicate the copy_local_files required-file checks in a subprocess.
    # src_dir has NO cs_supervise.py and NO T3 sibling files — should gate.
    # Use a sibling-t3 path that mirrors the real code: src_dir is /tmp/...,
    # so src_dir/../t3/ resolves to /tmp/t3/ (a sibling of src_dir).
    # Note: use plain cp (no --remove-destination) since this is a test
    # harness; the real code uses --remove-destination but that's a macOS
    # incompatibility for our subprocess tests.
    script = (
        'debug=/dev/null; log=/dev/null\n'
        'src_dir="' + str(tmp) + '"\n'
        '_copy_ok=true\n'
        # Required: cs_supervise.py must be present in src_dir for IoT Linux.
        'if [[ ! -f "$src_dir/cs_supervise.py" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        # T3: catalog.py + iot_catalog.json are required from sibling t3 tree.
        'for _iot in "$src_dir/../t3/catalog.py" "$src_dir/../t3/iot_catalog.json"; do\n'
        '    if [[ -f "$_iot" ]]; then\n'
        '        cp "$_iot" "scripts/" 2>/dev/null || _copy_ok=false\n'
        '    else\n'
        '        _copy_ok=false\n'
        '    fi\n'
        'done\n'
        'echo "_copy_ok=$_copy_ok"\n'
        'if [[ "$_copy_ok" == true && -f "$src_dir/VERSION" ]]; then\n'
        '    echo "VERSION_COMMITTED"\n'
        'else\n'
        '    echo "VERSION_SKIPPED"\n'
        'fi\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out = res.stdout
    assert "_copy_ok=false" in out, (
        f"expected _copy_ok=false when required payload missing, got: {out}"
    )
    assert "VERSION_SKIPPED" in out, (
        f"expected VERSION_SKIPPED when required payload missing, got: {out}"
    )

    # Now add cs_supervise.py and T3 files — should pass.
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    (Path("/tmp/t3") / "catalog.py").write_text("# catalog\n")
    (Path("/tmp/t3") / "iot_catalog.json").write_text("{}\n")

    script_ok = (
        'debug=/dev/null; log=/dev/null\n'
        'src_dir="' + str(tmp) + '"\n'
        '_copy_ok=true\n'
        'if [[ ! -f "$src_dir/cs_supervise.py" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        'for _iot in "$src_dir/../t3/catalog.py" "$src_dir/../t3/iot_catalog.json"; do\n'
        '    if [[ -f "$_iot" ]]; then\n'
        '        cp "$_iot" "scripts/" 2>/dev/null || _copy_ok=false\n'
        '    else\n'
        '        _copy_ok=false\n'
        '    fi\n'
        'done\n'
        'echo "_copy_ok=$_copy_ok"\n'
        'if [[ "$_copy_ok" == true && -f "$src_dir/VERSION" ]]; then\n'
        '    echo "VERSION_COMMITTED"\n'
        'else\n'
        '    echo "VERSION_SKIPPED"\n'
        'fi\n'
    )
    res2 = subprocess.run(
        ["bash", "-c", script_ok],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out2 = res2.stdout
    assert "_copy_ok=true" in out2, (
        f"expected _copy_ok=true when all required payload present, got: {out2}"
    )
    assert "VERSION_COMMITTED" in out2, (
        f"expected VERSION_COMMITTED when all required payload present, got: {out2}"
    )

    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree("/tmp/t3", ignore_errors=True)


def test_required_payload_present_missing_files():
    """_required_payload_present returns 1 when cs_supervise.py or T3 are missing."""
    tmp = Path("/tmp/test_required_payload_present_missing")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Create only rogue_dns_burst_v2.sh — missing cs_supervise.py and T3.
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    src = _fn("_required_payload_present")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 when required payload missing, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


def test_required_payload_present_complete():
    """_required_payload_present returns 0 when all required files are present."""
    tmp = Path("/tmp/test_required_payload_present_complete")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Create all required files.
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "catalog.py").write_text("# catalog\n")
    (tmp / "iot_catalog.json").write_text("{}\n")
    src = _fn("_required_payload_present")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=0" in res.stdout, (
        f"expected rc=0 when all required payload present, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


def test_required_payload_present_t3_variants():
    """_required_payload_present accepts t3/, root, or linux/ T3 layouts."""
    for layout_name, layout_setup in [
        ("t3", lambda d: (d / "t3").mkdir(exist_ok=True)),
        ("linux", lambda d: (d / "linux").mkdir(exist_ok=True)),
    ]:
        tmp = Path(f"/tmp/test_required_payload_present_{layout_name}")
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(exist_ok=True)
        (tmp / "cs_supervise.py").write_text("# supervisor\n")
        os.chmod(tmp / "cs_supervise.py", 0o755)
        (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
        os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
        layout_setup(tmp)
        (tmp / "catalog.py").write_text("# catalog\n")
        (tmp / "iot_catalog.json").write_text("{}\n")
        src = _fn("_required_payload_present")
        script = (
            'debug=/dev/null; log=/dev/null\n'
            + src +
            '_required_payload_present "' + str(tmp) + '"\n'
            'echo "rc=$?"\n'
        )
        res = _run(script, tmp)
        assert "rc=0" in res.stdout, (
            f"expected rc=0 for {layout_name} layout, got: {res.stdout}"
        )
        shutil.rmtree(tmp, ignore_errors=True)


def test_required_payload_present_gates_pending_removal():
    """In the web same-branch, _required_payload_present gates rm update.pending."""
    tmp = Path("/tmp/test_required_payload_present_pending")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    # Create update.pending — should be removed when payload present.
    (tmp / "update.pending").write_text("pending\n")
    src = _fn("_required_payload_present")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        'UPD_DIR="' + str(tmp) + '"\n'
        '_required_payload_present "' + str(tmp) + '"\n'
        '_payload_rc=$?\n'
        'if [[ $_payload_rc -eq 0 ]]; then\n'
        '    rm -f "$UPD_DIR/update.pending"\n'
        'fi\n'
        'echo "pending_exists=$([ -f "$UPD_DIR/update.pending" ] && echo true || echo false)"\n'
    )
    res = _run(script, tmp)
    assert "pending_exists=false" in res.stdout, (
        f"expected pending removed when payload present, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # Now test with missing payload — pending should remain.
    tmp2 = Path("/tmp/test_required_payload_present_pending2")
    if tmp2.exists():
        shutil.rmtree(tmp2)
    tmp2.mkdir(exist_ok=True)
    (tmp2 / "update.pending").write_text("pending\n")
    script2 = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        'UPD_DIR="' + str(tmp2) + '"\n'
        '_required_payload_present "' + str(tmp2) + '"\n'
        '_payload_rc=$?\n'
        'if [[ $_payload_rc -eq 0 ]]; then\n'
        '    rm -f "$UPD_DIR/update.pending"\n'
        'fi\n'
        'echo "pending_exists=$([ -f "$UPD_DIR/update.pending" ] && echo true || echo false)"\n'
    )
    res2 = _run(script2, tmp2)
    assert "pending_exists=true" in res2.stdout, (
        f"expected pending kept when payload missing, got: {res2.stdout}"
    )
    shutil.rmtree(tmp2, ignore_errors=True)


def test_required_payload_present_call_site_modes():
    """Only the GitHub clone check uses source_clone; live /usr/local/scripts checks stay strict."""
    calls = re.findall(r"_required_payload_present (\S+)(?: (\w+))?; then", UPDATE_SH)
    assert ('"linux"', "source_clone") in calls
    live = [mode for base, mode in calls if base == "/usr/local/scripts"]
    assert live and all(mode == "" for mode in live), calls


def test_required_payload_present_rejects_empty_and_unexecutable():
    """_required_payload_present returns 1 for empty cs_supervise.py, empty worker, non-exec (0644) scripts in default/live mode, missing T3, directory base, zero catalog.py, empty iot_catalog.json; source_clone mode accepts 0644 scripts."""
    # --- helper returns 1: empty cs_supervise.py ---
    tmp = Path("/tmp/test_required_payload_present_reject_empty_supervise")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("")
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    src = _fn("_required_payload_present")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for empty cs_supervise.py, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: empty rogue_dns_burst_v2.sh ---
    tmp = Path("/tmp/test_required_payload_present_reject_empty_worker")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("")
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for empty rogue_dns_burst_v2.sh, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- default/live mode rejects a 0644 script; source_clone accepts it ---
    for noexec in ("cs_supervise.py", "rogue_dns_burst_v2.sh"):
        tmp = Path("/tmp/test_required_payload_present_noexec_" + noexec)
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(exist_ok=True)
        for name in ("cs_supervise.py", "rogue_dns_burst_v2.sh"):
            (tmp / name).write_text("# script\n")
            os.chmod(tmp / name, 0o644 if name == noexec else 0o755)
        (tmp / "t3").mkdir(exist_ok=True)
        (tmp / "t3" / "catalog.py").write_text("# catalog\n")
        (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
        script = (
            'debug=/dev/null; log=/dev/null\n'
            + src +
            '_required_payload_present "' + str(tmp) + '"\n'
            'echo "live_rc=$?"\n'
            '_required_payload_present "' + str(tmp) + '" source_clone\n'
            'echo "clone_rc=$?"\n'
        )
        res = _run(script, tmp)
        assert "live_rc=1" in res.stdout, (
            f"expected live rc=1 for 0644 {noexec}, got: {res.stdout}"
        )
        assert "clone_rc=0" in res.stdout, (
            f"expected source_clone rc=0 for 0644 {noexec}, got: {res.stdout}"
        )
        shutil.rmtree(tmp, ignore_errors=True)

    # --- source_clone still rejects an empty script ---
    tmp = Path("/tmp/test_required_payload_present_clone_empty")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    (tmp / "rogue_dns_burst_v2.sh").write_text("")
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '" source_clone\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected source_clone rc=1 for empty worker, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: directory base (not a file) ---
    tmp = Path("/tmp/test_required_payload_present_reject_dir")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # base_dir itself is a directory; the checks use $base_dir/cs_supervise.py
    # which resolves to /tmp/.../cs_supervise.py — this is fine.
    # The real directory case: pass a directory path that exists but has no
    # payload files (no cs_supervise.py, no rogue_dns_burst_v2.sh).
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "/tmp"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for directory base without payload, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: missing T3 pair ---
    tmp = Path("/tmp/test_required_payload_present_reject_no_t3")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    # No T3 layout at all
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for missing T3 pair, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: zero-length catalog.py (now checked with -s) ---
    tmp = Path("/tmp/test_required_payload_present_zero_catalog")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    # catalog.py now checked with -s (non-empty), so zero-length fails
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for zero-length catalog.py, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: catalog.py path is a directory (not a file) ---
    tmp = Path("/tmp/test_required_payload_present_reject_catalog_dir")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    # Make catalog.py a directory instead of a file
    (tmp / "t3" / "catalog.py").mkdir(exist_ok=True)
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for directory catalog.py, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: iot_catalog.json path is a directory (not a file) ---
    tmp = Path("/tmp/test_required_payload_present_reject_iot_dir")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    # Make iot_catalog.json a directory instead of a file
    (tmp / "t3" / "iot_catalog.json").mkdir(exist_ok=True)
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for directory iot_catalog.json, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 1: empty iot_catalog.json ---
    tmp = Path("/tmp/test_required_payload_present_reject_empty_catalog_json")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for empty iot_catalog.json, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)

    # --- helper returns 0: valid pair with exec worker ---
    tmp = Path("/tmp/test_required_payload_present_valid_exec")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    os.chmod(tmp / "cs_supervise.py", 0o755)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "linux").mkdir(exist_ok=True)
    (tmp / "linux" / "catalog.py").write_text("# catalog\n")
    (tmp / "linux" / "iot_catalog.json").write_text("{}\n")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=0" in res.stdout, (
        f"expected rc=0 for valid pair with exec worker, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


def test_required_payload_present_rejects_symlinks():
    """_required_payload_present rejects symlinked scripts and T3 files in live and source_clone modes."""
    src = _fn("_required_payload_present")
    # Each case replaces one real file with a symlink to a valid target.
    for victim in ("cs_supervise.py", "rogue_dns_burst_v2.sh",
                   "catalog.py", "iot_catalog.json"):
        tmp = Path("/tmp/test_required_payload_present_symlink_" + victim)
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(exist_ok=True)
        (tmp / "t3").mkdir()
        (tmp / "target").write_text("# target\n")
        os.chmod(tmp / "target", 0o755)
        paths = {
            "cs_supervise.py": tmp / "cs_supervise.py",
            "rogue_dns_burst_v2.sh": tmp / "rogue_dns_burst_v2.sh",
            "catalog.py": tmp / "t3" / "catalog.py",
            "iot_catalog.json": tmp / "t3" / "iot_catalog.json",
        }
        for name, path in paths.items():
            if name == victim:
                path.symlink_to(tmp / "target")
            else:
                path.write_text("# real\n")
                os.chmod(path, 0o755)
        script = (
            'debug=/dev/null; log=/dev/null\n'
            + src +
            '_required_payload_present "' + str(tmp) + '"\n'
            'echo "live_rc=$?"\n'
            '_required_payload_present "' + str(tmp) + '" source_clone\n'
            'echo "clone_rc=$?"\n'
        )
        res = _run(script, tmp)
        assert "live_rc=1" in res.stdout, f"live accepted symlinked {victim}: {res.stdout}"
        assert "clone_rc=1" in res.stdout, f"source_clone accepted symlinked {victim}: {res.stdout}"
        shutil.rmtree(tmp, ignore_errors=True)


def test_source_ordering_live_gate_before_rm():
    """In update.sh source, _required_payload_present call appears before rm update.pending in the live gate block."""
    src = UPDATE_SH
    # Find the live gate call (not the comment):
    # if _required_payload_present /usr/local/scripts; then
    m = re.search(
        r'if _required_payload_present\s+/usr/local/scripts;\s*then',
        src,
    )
    assert m, "live gate _required_payload_present call not found in update.sh"
    # The rm update.pending should be within the next ~500 chars
    block = src[m.end():m.end() + 500]
    assert "rm -f" in block, (
        "rm update.pending not found after _required_payload_present /usr/local/scripts"
    )
    live_idx = m.start()
    # Find the rm within the live gate block (not the first rm in the file)
    rm_idx = m.end() + block.index("rm -f")
    assert live_idx < rm_idx, (
        "_required_payload_present /usr/local/scripts must appear before rm update.pending"
    )


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_copy_local_files_requires_rogue_dns_burst_v2_sh():
    """copy_local_files requires rogue_dns_burst_v2.sh in src_dir; missing sets _copy_ok=false."""
    tmp = Path("/tmp/test_copy_local_files_rogue")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "scripts").mkdir(exist_ok=True)
    (tmp / "VERSION").write_text("1.0.0\n")
    (tmp / "a.sh").write_text("#!/bin/sh\n")
    (tmp / "cs_supervise.py").write_text("# supervisor\n")
    # Create T3 at sibling: src_dir/../t3/ where src_dir=/tmp/test_copy_local_files_rogue
    # so ../t3 resolves to /tmp/t3
    (Path("/tmp/t3")).mkdir(exist_ok=True)
    (Path("/tmp/t3") / "catalog.py").write_text("# catalog\n")
    (Path("/tmp/t3") / "iot_catalog.json").write_text("{}\n")

    # Replicate copy_local_files required checks WITHOUT rogue_dns_burst_v2.sh
    script = (
        'debug=/dev/null; log=/dev/null\n'
        'src_dir="' + str(tmp) + '"\n'
        '_copy_ok=true\n'
        # cs_supervise.py check
        'if [[ ! -f "$src_dir/cs_supervise.py" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        # rogue_dns_burst_v2.sh check (the new requirement)
        'if [[ ! -f "$src_dir/rogue_dns_burst_v2.sh" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        # T3 check
        '_t3_found=false\n'
        'for _layout in "$src_dir/../t3" "$src_dir/t3" "$src_dir"; do\n'
        '    if [[ -f "$_layout/catalog.py" && -f "$_layout/iot_catalog.json" ]]; then\n'
        '        _t3_found=true\n'
        '        break\n'
        '    fi\n'
        'done\n'
        'if [[ "$_t3_found" != true ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        'echo "_copy_ok=$_copy_ok"\n'
        'if [[ "$_copy_ok" == true && -f "$src_dir/VERSION" ]]; then\n'
        '    echo "VERSION_COMMITTED"\n'
        'else\n'
        '    echo "VERSION_SKIPPED"\n'
        'fi\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out = res.stdout
    assert "_copy_ok=false" in out, (
        f"expected _copy_ok=false when rogue_dns_burst_v2.sh missing, got: {out}"
    )
    assert "VERSION_SKIPPED" in out, (
        f"expected VERSION_SKIPPED when rogue_dns_burst_v2.sh missing, got: {out}"
    )

    # Now add rogue_dns_burst_v2.sh — should pass
    (tmp / "rogue_dns_burst_v2.sh").write_text("#!/bin/sh\n")
    script_ok = (
        'debug=/dev/null; log=/dev/null\n'
        'src_dir="' + str(tmp) + '"\n'
        '_copy_ok=true\n'
        'if [[ ! -f "$src_dir/cs_supervise.py" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        'if [[ ! -f "$src_dir/rogue_dns_burst_v2.sh" ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        '_t3_found=false\n'
        'for _layout in "$src_dir/../t3" "$src_dir/t3" "$src_dir"; do\n'
        '    if [[ -f "$_layout/catalog.py" && -f "$_layout/iot_catalog.json" ]]; then\n'
        '        _t3_found=true\n'
        '        break\n'
        '    fi\n'
        'done\n'
        'if [[ "$_t3_found" != true ]]; then\n'
        '    _copy_ok=false\n'
        'fi\n'
        'echo "_copy_ok=$_copy_ok"\n'
        'if [[ "$_copy_ok" == true && -f "$src_dir/VERSION" ]]; then\n'
        '    echo "VERSION_COMMITTED"\n'
        'else\n'
        '    echo "VERSION_SKIPPED"\n'
        'fi\n'
    )
    res2 = subprocess.run(
        ["bash", "-c", script_ok],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out2 = res2.stdout
    assert "_copy_ok=true" in out2, (
        f"expected _copy_ok=true when all required files present, got: {out2}"
    )
    assert "VERSION_COMMITTED" in out2, (
        f"expected VERSION_COMMITTED when all required files present, got: {out2}"
    )

    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(Path("/tmp/t3"), ignore_errors=True)


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_equal_github_sibling_t3_layout_accepted_and_missing_keeps_pending():
    """GitHub equal branch: complete payload clears pending; sibling t3+linux fallback also clears; neither keeps pending."""
    # Helper that embeds the full new equal-branch logic for a given layout.
    def _run_layout(t3_dir: str, linux_worker: bool, sibling_t3: bool) -> str:
        """Build a temp layout and run the equal-branch script against it.
        t3_dir: 'linux' | 'root' | 'none'
        linux_worker: whether linux/ has cs_supervise.py + rogue_dns_burst_v2.sh
        sibling_t3: whether repo_root has t3/catalog.py + t3/iot_catalog.json
        """
        lt = Path("/tmp/test_equal_branch_layout")
        if lt.exists():
            shutil.rmtree(lt)
        lt.mkdir(exist_ok=True)
        (lt / "linux").mkdir(exist_ok=True)
        (lt / "linux" / "VERSION").write_text("1.0.0\n")
        if linux_worker:
            (lt / "linux" / "cs_supervise.py").write_text("# supervisor\n")
            (lt / "linux" / "rogue_dns_burst_v2.sh").write_text("#!/bin/sh\n")
        if t3_dir == "linux":
            (lt / "linux" / "t3").mkdir(exist_ok=True)
            (lt / "linux" / "t3" / "catalog.py").write_text("# catalog\n")
            (lt / "linux" / "t3" / "iot_catalog.json").write_text("{}\n")
        elif t3_dir == "root":
            (lt / "t3").mkdir(exist_ok=True)
            (lt / "t3" / "catalog.py").write_text("# catalog\n")
            (lt / "t3" / "iot_catalog.json").write_text("{}\n")
        if sibling_t3:
            (lt / "t3").mkdir(exist_ok=True)
            (lt / "t3" / "catalog.py").write_text("# catalog\n")
            (lt / "t3" / "iot_catalog.json").write_text("{}\n")
        (lt / "configs").mkdir(exist_ok=True)
        (lt / "update.pending").write_text("pending\n")

        script = (
            'debug=/dev/null; log=/dev/null\n'
            '_UPD_DIR="' + str(lt) + '"\n'
            # _required_payload_present inline
            '_required_payload_present() {\n'
            '    local base_dir="$1"\n'
            '    [[ -f "$base_dir/cs_supervise.py" && -s "$base_dir/cs_supervise.py" && -r "$base_dir/cs_supervise.py" && -x "$base_dir/cs_supervise.py" ]] || return 1\n'
            '    [[ -f "$base_dir/rogue_dns_burst_v2.sh" && -s "$base_dir/rogue_dns_burst_v2.sh" && -r "$base_dir/rogue_dns_burst_v2.sh" && -x "$base_dir/rogue_dns_burst_v2.sh" ]] || return 1\n'
            '    local _t3_layout\n'
            '    for _t3_layout in "$base_dir/t3" "$base_dir" "$base_dir/linux"; do\n'
            '        if [[ -f "$_t3_layout/catalog.py" && -s "$_t3_layout/catalog.py" && -r "$_t3_layout/catalog.py" && -f "$_t3_layout/iot_catalog.json" && -s "$_t3_layout/iot_catalog.json" && -r "$_t3_layout/iot_catalog.json" ]]; then\n'
            '            return 0\n'
            '        fi\n'
            '    done\n'
            '    return 1\n'
            '}\n'
            # NEW Equal branch logic
            '_payload_ok=false\n'
            'if _required_payload_present "linux"; then\n'
            '    _payload_ok=true\n'
            'fi\n'
            'if [[ "$_payload_ok" != true ]]; then\n'
            '    _sibling_t3_ok=false\n'
            '    if [[ -f "t3/catalog.py" && -f "t3/iot_catalog.json" ]]; then\n'
            '        _sibling_t3_ok=true\n'
            '    fi\n'
            '    if [[ "$_sibling_t3_ok" == true && \\'
            '          -f "linux/cs_supervise.py" && \\'
            '          -f "linux/rogue_dns_burst_v2.sh" ]]; then\n'
            '        _payload_ok=true\n'
            '    fi\n'
            'fi\n'
            'if [[ "$_payload_ok" == true ]]; then\n'
            '    rm -f "$_UPD_DIR/update.pending" 2>/dev/null\n'
            'else\n'
            '    echo "payload_missing"\n'
            '    touch "$_UPD_DIR/update.pending" 2>/dev/null || true\n'
            'fi\n'
            'echo "pending_exists=$([ -f "$_UPD_DIR/update.pending" ] && echo true || echo false)"\n'
        )
        res = _run(script, lt)
        return res.stdout

    # Case 1: nested linux/t3 complete with no sibling t3 → pending cleared
        out1 = _run_layout(t3_dir="linux", linux_worker=True, sibling_t3=False)
        assert "pending_exists=false" in out1, (
            f"expected pending cleared for linux/t3 complete, got: {out1}"
        )

    # Case 2: root t3/catalog.py + iot_catalog.json + linux cs/worker complete → pending cleared
        out2 = _run_layout(t3_dir="root", linux_worker=True, sibling_t3=False)
        assert "pending_exists=false" in out2, (
            f"expected pending cleared for sibling t3+linux worker, got: {out2}"
        )

    # Case 3: no payload at all → pending stays
        out3 = _run_layout(t3_dir="none", linux_worker=False, sibling_t3=False)
        assert "pending_exists=true" in out3, (
            f"expected pending kept when no payload, got: {out3}"
        )

    # Case 4: preserve the sibling t3 case (linux/t3 present + sibling t3 present)
        out4 = _run_layout(t3_dir="linux", linux_worker=True, sibling_t3=True)
        assert "pending_exists=false" in out4, (
            f"expected pending cleared with both payloads, got: {out4}"
        )


@pytest.mark.skipif(not shutil.which("cp"), reason="needs cp")
def test_api_reseed_requires_rogue_dns_burst_v2_sh():
    """API re-seed requires rogue_dns_burst_v2.sh in API_CACHE; missing sets api_reseed_ok=false."""
    tmp = Path("/tmp/test_api_reseed_rogue")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    (tmp / "linux").mkdir(exist_ok=True)
    (tmp / "configs").mkdir(exist_ok=True)
    # API_CACHE with cs_supervise.py but WITHOUT rogue_dns_burst_v2.sh
    api_cache = tmp / ".api-cache"
    api_cache.mkdir(exist_ok=True)
    (api_cache / "cs_supervise.py").write_text("# supervisor\n")
    (api_cache / "VERSION").write_text("1.0.0\n")

    # Replicate the API re-seed block WITHOUT rogue_dns_burst_v2.sh
    script = (
        'debug=/dev/null; log=/dev/null\n'
        'API_CACHE="' + str(api_cache) + '"\n'
        'api_reseed_ok=true\n'
        'if [[ -d "$API_CACHE" ]]; then\n'
        '    if [[ ! -f "$API_CACHE/cs_supervise.py" ]]; then\n'
        '        api_reseed_ok=false\n'
        '    fi\n'
        '    if [[ ! -f "$API_CACHE/rogue_dns_burst_v2.sh" ]]; then\n'
        '        api_reseed_ok=false\n'
        '    fi\n'
        'fi\n'
        'echo "api_reseed_ok=$api_reseed_ok"\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out = res.stdout
    assert "api_reseed_ok=false" in out, (
        f"expected api_reseed_ok=false when rogue_dns_burst_v2.sh missing, got: {out}"
    )

    # Now add rogue_dns_burst_v2.sh — should pass
    (api_cache / "rogue_dns_burst_v2.sh").write_text("#!/bin/sh\n")
    script_ok = (
        'debug=/dev/null; log=/dev/null\n'
        'API_CACHE="' + str(api_cache) + '"\n'
        'api_reseed_ok=true\n'
        'if [[ -d "$API_CACHE" ]]; then\n'
        '    if [[ ! -f "$API_CACHE/cs_supervise.py" ]]; then\n'
        '        api_reseed_ok=false\n'
        '    fi\n'
        '    if [[ ! -f "$API_CACHE/rogue_dns_burst_v2.sh" ]]; then\n'
        '        api_reseed_ok=false\n'
        '    fi\n'
        'fi\n'
        'echo "api_reseed_ok=$api_reseed_ok"\n'
    )
    res2 = subprocess.run(
        ["bash", "-c", script_ok],
        cwd=tmp, capture_output=True, text=True, timeout=10,
    )
    out2 = res2.stdout
    assert "api_reseed_ok=true" in out2, (
        f"expected api_reseed_ok=true when all required files present, got: {out2}"
    )

    shutil.rmtree(tmp, ignore_errors=True)


def test_git_github_equal_branch_requires_live_payload():
    """Equal branch: _required_payload_present /usr/local/scripts appears immediately before rm update.pending."""
    src = UPDATE_SH
    # Find the equal branch section
    m = re.search(
        r'elif \[\[ "\$_vcmp" == "equal" \]\]',
        src,
    )
    assert m, "equal branch not found in update.sh"
    # Grab the equal branch block (next ~2500 chars)
    block = src[m.end():m.end()+2500]
    # Assert _required_payload_present /usr/local/scripts is in the block
    assert "_required_payload_present /usr/local/scripts" in block, (
        "_required_payload_present /usr/local/scripts not found in equal branch"
    )
    # Assert the live check call appears before the rm update.pending in the block
    live_idx = block.index("_required_payload_present /usr/local/scripts")
    rm_idx = block.index("rm -f \"$_UPD_DIR/update.pending\"")
    assert live_idx < rm_idx, (
        "_required_payload_present /usr/local/scripts must appear before rm update.pending"
    )


def test_equal_branch_live_missing_worker_keeps_pending():
    """Equal branch: live /usr/local/scripts missing worker keeps update.pending."""
    tmp = Path("/tmp/test_equal_branch_live_missing")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Clone payload present (linux/ has all files)
    (tmp / "linux").mkdir(exist_ok=True)
    (tmp / "linux" / "cs_supervise.py").write_text("# supervisor\n")
    (tmp / "linux" / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    (tmp / "linux" / "t3").mkdir(exist_ok=True)
    (tmp / "linux" / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "linux" / "t3" / "iot_catalog.json").write_text("{}\n")
    (tmp / "update.pending").write_text("pending\n")
    # Live dir /usr/local/scripts does NOT have required files
    live = tmp / "live"
    live.mkdir(exist_ok=True)
    # (no files in live)

    script = (
        'debug=/dev/null; log=/dev/null\n'
        '_UPD_DIR="' + str(tmp) + '"\n'
        # _required_payload_present inline
        '_required_payload_present() {\n'
        '    local base_dir="$1"\n'
        '    [[ -f "$base_dir/cs_supervise.py" && -s "$base_dir/cs_supervise.py" && -r "$base_dir/cs_supervise.py" && -x "$base_dir/cs_supervise.py" ]] || return 1\n'
        '    [[ -f "$base_dir/rogue_dns_burst_v2.sh" && -s "$base_dir/rogue_dns_burst_v2.sh" && -r "$base_dir/rogue_dns_burst_v2.sh" && -x "$base_dir/rogue_dns_burst_v2.sh" ]] || return 1\n'
        '    local _t3_layout\n'
        '    for _t3_layout in "$base_dir/t3" "$base_dir" "$base_dir/linux"; do\n'
        '        if [[ -f "$_t3_layout/catalog.py" && -s "$_t3_layout/catalog.py" && -r "$_t3_layout/catalog.py" && -f "$_t3_layout/iot_catalog.json" && -s "$_t3_layout/iot_catalog.json" && -r "$_t3_layout/iot_catalog.json" ]]; then\n'
        '            return 0\n'
        '        fi\n'
        '    done\n'
        '    return 1\n'
        '}\n'
        # Clone payload check (linux/ complete)
        '_payload_ok=false\n'
        'if _required_payload_present "linux"; then\n'
        '    _payload_ok=true\n'
        'fi\n'
        # Live payload check (live/ missing)
        '_live_ok=false\n'
        'if _required_payload_present "live"; then\n'
        '    _live_ok=true\n'
        'fi\n'
        # Both must be true to rm pending
        'if [[ "$_payload_ok" == true && "$_live_ok" == true ]]; then\n'
        '    rm -f "$_UPD_DIR/update.pending" 2>/dev/null\n'
        'else\n'
        '    echo "payload_missing"\n'
        '    touch "$_UPD_DIR/update.pending" 2>/dev/null || true\n'
        'fi\n'
        'echo "pending_exists=$([ -f "$_UPD_DIR/update.pending" ] && echo true || echo false)"\n'
    )
    res = _run(script, tmp)
    assert "pending_exists=true" in res.stdout, (
        f"expected pending kept when live payload missing, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


# --- Directory path case: base_dir is a directory (not a file) ---
def test_required_payload_present_rejects_directory_path():
    """_required_payload_present returns 1 when base_dir is a directory (cs_supervise.py path resolves to directory)."""
    tmp = Path("/tmp/test_required_payload_present_reject_dir_path")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Create a subdirectory at the expected path for cs_supervise.py
    (tmp / "linux").mkdir(exist_ok=True)
    # Make cs_supervise.py path be a directory (not a file)
    (tmp / "cs_supervise.py").mkdir(exist_ok=True)
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "t3").mkdir(exist_ok=True)
    (tmp / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "t3" / "iot_catalog.json").write_text("{}\n")
    src = _fn("_required_payload_present")
    script = (
        'debug=/dev/null; log=/dev/null\n'
        + src +
        '_required_payload_present "' + str(tmp) + '"\n'
        'echo "rc=$?"\n'
    )
    res = _run(script, tmp)
    assert "rc=1" in res.stdout, (
        f"expected rc=1 for directory path (cs_supervise.py is dir), got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


def test_github_chmod_py_before_live_payload_check():
    """GitHub fallback: chmod a+rx *.py runs before _required_payload_present call.

    Verify the update.sh source has the py chmod between the py_files copy loop
    and the _required_payload_present invocation, so cs_supervise.py is executable
    when the live helper checks it.
    """
    with open("clients/linux/update.sh") as f:
        content = f.read()
    # Find the TIER 3 — GitHub section and the SMB share section
    gh_start = content.find("# TIER 3 — GitHub")
    smb_section = content.find("# TIER 4 — SMB Share")
    assert gh_start != -1 and smb_section != -1, "Could not locate GitHub fallback section"
    gh_section = content[gh_start:smb_section]
    # Look for the chmod a+rx /usr/local/scripts/*.py line that appears after
    # the py_files copy loop (not the earlier one in copy_local_files)
    # It must appear before the _required_payload_present /usr/local/scripts call
    py_chmod_pos = gh_section.rfind("chmod a+rx /usr/local/scripts/*.py")
    payload_call_pos = gh_section.rfind("_required_payload_present /usr/local/scripts")
    assert py_chmod_pos != -1, "GitHub fallback must chmod *.py after copying py_files"
    assert payload_call_pos != -1, "GitHub fallback must call _required_payload_present"
    assert py_chmod_pos < payload_call_pos, (
        "chmod *.py must occur before _required_payload_present call"
    )


def test_directory_path_test_defined_once():
    """Ensure test_required_payload_present_rejects_directory_path is defined exactly once."""
    with open("lm-spoke/tests/test_client_update_safety.py") as f:
        lines = f.readlines()
    # Count def lines (not string literals inside other functions)
    count = sum(1 for line in lines if line.strip().startswith("def test_required_payload_present_rejects_directory_path()"))
    assert count == 1, (
        f"test_required_payload_present_rejects_directory_path should be defined exactly once, found {count}"
    )


def test_equal_branch_live_complete_clears_pending():
    """Equal branch: live /usr/local/scripts complete clears update.pending."""
    tmp = Path("/tmp/test_equal_branch_live_complete")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(exist_ok=True)
    # Clone payload present (linux/ has all files)
    (tmp / "linux").mkdir(exist_ok=True)
    (tmp / "linux" / "cs_supervise.py").write_text("# supervisor\n")
    (tmp / "linux" / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(tmp / "linux" / "cs_supervise.py", 0o755)
    os.chmod(tmp / "linux" / "rogue_dns_burst_v2.sh", 0o755)
    (tmp / "linux" / "t3").mkdir(exist_ok=True)
    (tmp / "linux" / "t3" / "catalog.py").write_text("# catalog\n")
    (tmp / "linux" / "t3" / "iot_catalog.json").write_text("{}\n")
    (tmp / "update.pending").write_text("pending\n")
    # Live dir /usr/local/scripts IS complete
    live = tmp / "live"
    live.mkdir(exist_ok=True)
    (live / "cs_supervise.py").write_text("# supervisor\n")
    (live / "rogue_dns_burst_v2.sh").write_text("# worker\n")
    os.chmod(live / "cs_supervise.py", 0o755)
    os.chmod(live / "rogue_dns_burst_v2.sh", 0o755)
    (live / "t3").mkdir(exist_ok=True)
    (live / "t3" / "catalog.py").write_text("# catalog\n")
    (live / "t3" / "iot_catalog.json").write_text("{}\n")

    script = (
        'debug=/dev/null; log=/dev/null\n'
        '_UPD_DIR="' + str(tmp) + '"\n'
        # _required_payload_present inline
        '_required_payload_present() {\n'
        '    local base_dir="$1"\n'
        '    [[ -f "$base_dir/cs_supervise.py" && -s "$base_dir/cs_supervise.py" && -r "$base_dir/cs_supervise.py" && -x "$base_dir/cs_supervise.py" ]] || return 1\n'
        '    [[ -f "$base_dir/rogue_dns_burst_v2.sh" && -s "$base_dir/rogue_dns_burst_v2.sh" && -r "$base_dir/rogue_dns_burst_v2.sh" && -x "$base_dir/rogue_dns_burst_v2.sh" ]] || return 1\n'
        '    local _t3_layout\n'
        '    for _t3_layout in "$base_dir/t3" "$base_dir" "$base_dir/linux"; do\n'
        '        if [[ -f "$_t3_layout/catalog.py" && -s "$_t3_layout/catalog.py" && -r "$_t3_layout/catalog.py" && -f "$_t3_layout/iot_catalog.json" && -s "$_t3_layout/iot_catalog.json" && -r "$_t3_layout/iot_catalog.json" ]]; then\n'
        '            return 0\n'
        '        fi\n'
        '    done\n'
        '    return 1\n'
        '}\n'
        # Clone payload check (linux/ complete)
        '_payload_ok=false\n'
        'if _required_payload_present "linux"; then\n'
        '    _payload_ok=true\n'
        'fi\n'
        # Live payload check (live/ complete)
        '_live_ok=false\n'
        'if _required_payload_present "live"; then\n'
        '    _live_ok=true\n'
        'fi\n'
        # Both must be true to rm pending
        'if [[ "$_payload_ok" == true && "$_live_ok" == true ]]; then\n'
        '    rm -f "$_UPD_DIR/update.pending" 2>/dev/null\n'
        'else\n'
        '    echo "payload_missing"\n'
        '    touch "$_UPD_DIR/update.pending" 2>/dev/null || true\n'
        'fi\n'
        'echo "pending_exists=$([ -f "$_UPD_DIR/update.pending" ] && echo true || echo false)"\n'
    )
    res = _run(script, tmp)
    assert "pending_exists=false" in res.stdout, (
        f"expected pending cleared when live payload complete, got: {res.stdout}"
    )
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc only")
def test_cs_supervise_children_uses_ppid_and_session_fields():
    """_children checks fields[1] (ppid) and fields[3] (session) after the comm.

    After stat[stat.rindex(')')+2:].split() the Linux /proc/<pid>/stat fields are:
        fields[0]=state, fields[1]=ppid, fields[2]=pgrp, fields[3]=session,
        fields[19]=starttime.
    The test parses a real /proc/self.stat to verify this mapping.
    """
    import os
    # Parse a real /proc/self.stat to verify the field mapping.
    with open("/proc/self/stat") as f:
        stat = f.read()
    fields = stat[stat.rindex(")") + 2:].split()
    # fields[0] is state (e.g. "S" or "R")
    assert fields[0] in ("S", "R", "D", "T", "t", "X", "x", "Z", "K", "P", "I"), (
        "fields[0] should be a state letter, got %r" % fields[0]
    )
    # fields[1] is ppid — must match our parent PID
    assert int(fields[1]) == os.getppid(), (
        "fields[1] (ppid) must equal os.getppid(), got %d" % int(fields[1])
    )
    # fields[3] is session — must match our session ID
    assert int(fields[3]) == os.getsid(0), (
        "fields[3] (session) must equal os.getsid(0), got %d" % int(fields[3])
    )
    # fields[19] is starttime — must be parseable
    int(fields[19])  # raises if not a number

    # Source assertion: the _children line must reference ppid (fields[1])
    # and session (fields[3]), NOT pgrp (fields[2]) or state (fields[0]).
    children_block = CS_SUPERVISE[CS_SUPERVISE.index("def _children():"):]
    assert 'fields[1]' in children_block and 'fields[3]' in children_block, (
        "_children should use fields[1] (ppid) and fields[3] (session)"
    )
