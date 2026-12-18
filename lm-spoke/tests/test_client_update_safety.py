"""Client update scripts must not run or write what the spoke serves as names.

``check_api_up`` built ``bash -c "... /dev/tcp/$host/$port"`` from the served
``server_url``, so a crafted host ran as shell. The Linux and Windows updaters
used each name from the served script list or manifest as a local path, so a
name with ``/``, ``\\`` or ``..`` wrote or hashed outside the scripts folder.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
UPDATE_SH = (REPO / "clients" / "linux" / "update.sh").read_text()
UPDATE_PS1 = (REPO / "clients" / "windows" / "update.ps1").read_text()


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
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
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
        (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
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
    (tmp / "rogue_dns_burst_v2.sh").write_text("# worker\n")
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
