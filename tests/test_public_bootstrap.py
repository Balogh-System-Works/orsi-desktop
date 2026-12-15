"""Focused Windows checks for the source launcher and runtime integrity rules."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "packaging/verify-public-runtime.py"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows source bootstrap")


@pytest.fixture
def inventory(tmp_path):
    spec = importlib.util.spec_from_file_location("public_runtime", VERIFIER)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    file = runtime / "module.pyd"
    file.write_bytes(b"safe")
    info = file.stat()
    (runtime / verifier.INVENTORY).write_text(
        f'{{"module.pyd": [{info.st_size}, {info.st_mtime_ns}, "{verifier.digest(file)}"]}}',
        encoding="utf-8",
    )
    return verifier, runtime, file


def test_relocated_runtime_tolerates_timestamp_only_changes(inventory):
    verifier, runtime, file = inventory
    timestamp = file.stat().st_mtime - 4
    os.utime(file, (timestamp, timestamp))
    relocated = runtime.with_name("Relocated 測 runtime")
    runtime.rename(relocated)
    verifier.check(relocated)


def test_nested_inventory_reuses_directory_metadata_and_checks_changes(inventory, monkeypatch):
    verifier, runtime, file = inventory
    package = runtime / "Lib/site-packages/測"
    package.mkdir(parents=True)
    module = package / "tools.py"
    module.write_bytes(b"pass")
    (package / "tools.pyc").touch()
    monkeypatch.setattr(sys, "argv", [str(VERIFIER), "seal", str(runtime)])
    verifier.main()
    manifest = json.loads((runtime / verifier.INVENTORY).read_text(encoding="utf-8"))
    assert set(manifest) == {file.name, "Lib/site-packages/測/tools.py"}
    assert manifest["Lib/site-packages/測/tools.py"] == [
        module.stat().st_size, module.stat().st_mtime_ns, verifier.digest(module)]

    def unexpected_lstat(path):
        pytest.fail(f"Reopened {path} for metadata already in the directory listing")

    monkeypatch.setattr(Path, "lstat", unexpected_lstat)
    verifier.check(runtime)
    module.write_bytes(b"fail")
    changed = manifest["Lib/site-packages/測/tools.py"][1] + 4_000_000_000
    os.utime(module, ns=(changed, changed))
    with pytest.raises(ValueError, match="Changed runtime file Lib/site-packages/測/tools.py"):
        verifier.check(runtime)


def test_unreadable_directory_fails_verification(inventory, monkeypatch):
    verifier, runtime, _ = inventory
    folder = runtime / "unreadable"
    folder.mkdir()
    scan = os.scandir

    def deny_folder(path):
        if Path(path) == folder:
            raise PermissionError("cannot read runtime directory")
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny_folder)
    with pytest.raises(PermissionError, match="cannot read runtime directory"):
        verifier.check(runtime)


def test_browser_can_write_its_host_cache_and_debug_log_without_failing_the_runtime_seal(inventory):
    verifier, runtime, _ = inventory
    marker = runtime / "playwright-browsers/chromium_headless_shell-1243/DEPENDENCIES_VALIDATED"
    marker.parent.mkdir(parents=True)
    marker.touch()
    log = marker.parent / "chrome-headless-shell-win64/debug.log"
    log.parent.mkdir()
    log.write_text("Browser diagnostic", encoding="utf-8")
    verifier.check(runtime)
    unrelated = runtime / "debug.log"
    unrelated.write_text("Unrelated runtime file", encoding="utf-8")
    with pytest.raises(ValueError, match="Unexpected runtime file debug.log"):
        verifier.check(runtime)
    unrelated.unlink()
    marker.write_bytes(b"not the empty Playwright marker")
    with pytest.raises(ValueError, match="Unexpected runtime file"):
        verifier.check(runtime)


@pytest.mark.parametrize("damage", ["missing", "truncated", "same-size", "extra"])
def test_inventory_rejects_runtime_damage(inventory, damage):
    verifier, runtime, file = inventory
    if damage == "missing":
        file.unlink()
    elif damage == "truncated":
        file.write_bytes(b"x")
    elif damage == "same-size":
        timestamp = file.stat().st_mtime + 4
        file.write_bytes(b"fail")
        os.utime(file, (timestamp, timestamp))
    else:
        (runtime / "external.pth").write_text("import external", encoding="ascii")
    with pytest.raises(ValueError, match="runtime file"):
        verifier.check(runtime)


def test_inventory_rejects_junction(inventory, tmp_path):
    verifier, runtime, _ = inventory
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(runtime / "redirect"), str(elsewhere)],
                            capture_output=True, timeout=10)
    if result.returncode:
        pytest.skip("This Windows filesystem does not permit directory junctions.")
    try:
        with pytest.raises(ValueError, match="Unexpected runtime link"):
            verifier.check(runtime)
    finally:
        (runtime / "redirect").rmdir()


def test_gui_launcher_runs_bootstrap_without_a_visible_console(tmp_path):
    source = tmp_path / "O.R.S.I. & élan"
    (source / "packaging").mkdir(parents=True)
    for name in ("ORSI.exe", "ORSI.cmd"):
        shutil.copyfile(ROOT / name, source / name)
    # Probe the same console a native verification child would inherit.
    (source / "packaging/build-portable-runtime.ps1").write_text("""
param([switch]$Launch)
if ($Launch) { & $env:PROBE_PYTHON -I -B probe.py }
exit 0
""")
    (source / "probe.py").write_text("""
import ctypes
from pathlib import Path
window = ctypes.windll.kernel32.GetConsoleWindow()
Path("visible").write_text(str(ctypes.windll.user32.IsWindowVisible(window)))
""")
    subprocess.run([source / "ORSI.exe"], cwd=tmp_path, env=dict(os.environ, PROBE_PYTHON=sys.executable),
                   check=True, timeout=30)
    assert (source / "visible").read_text() == "0"


def test_source_launcher_reports_incomplete_checkout_from_foreign_directory(tmp_path):
    source = tmp_path / "ORSI source élan"
    (source / "packaging").mkdir(parents=True)
    shutil.copyfile(ROOT / "ORSI.cmd", source / "ORSI.cmd")
    shutil.copyfile(ROOT / "packaging/build-portable-runtime.ps1",
                    source / "packaging/build-portable-runtime.ps1")
    env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    command = f'"{source / "ORSI.cmd"}" --verify-bootstrap'
    result = subprocess.run(command, shell=True, cwd=tmp_path, env=env, capture_output=True, timeout=30)
    assert result.returncode == 1
    assert b"source files are missing" in result.stderr
    assert not (source / "runtime").exists()


def test_source_launcher_refuses_redirected_runtime(tmp_path):
    source = tmp_path / "source"
    (source / "packaging").mkdir(parents=True)
    (source / "app").mkdir()
    (source / "app/main.py").touch()
    shutil.copyfile(ROOT / "ORSI.cmd", source / "ORSI.cmd")
    shutil.copyfile(ROOT / "packaging/build-portable-runtime.ps1",
                    source / "packaging/build-portable-runtime.ps1")
    outside = tmp_path / "outside"
    outside.mkdir()
    runtime = source / "runtime"
    result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(runtime), str(outside)],
                            capture_output=True, timeout=10)
    if result.returncode:
        pytest.skip("This Windows filesystem does not permit directory junctions.")
    try:
        result = subprocess.run("ORSI.cmd --verify-bootstrap", shell=True, cwd=source,
                                capture_output=True, timeout=30)
        assert result.returncode == 1
        assert b"Found a link" in result.stderr
        assert not list(outside.iterdir())
    finally:
        runtime.rmdir()
