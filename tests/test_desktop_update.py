"""Windows-only maintenance tests. All fetches are redirected to a tiny local fixture."""
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.runtime import desktop_update as update
from app.settings.paths import PATHS
from app.ui.desktop_update import QMessageBox
from app.ui.main_window import MainWindow
from app.state.storage import JsonStore

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows source maintenance")
GIT = update.bundled_git_executable(PATHS.root)


def git(where, *args):
    env = update.process_environment()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
    return subprocess.run([GIT, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                           "-c", "core.hooksPath=NUL", *args], cwd=where, env=env, check=True,
                          capture_output=True, timeout=15).stdout.decode().strip()


def put(root, name, body="synthetic"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def commit(root, name="app/change.py", body="incoming"):
    put(root, name, body)
    git(root, "add", "-f", "--", name)
    git(root, "commit", "-m", body)
    return git(root, "rev-parse", "HEAD")


def local_transport(monkeypatch, remote):
    original = update.Checkout.run
    def run(self, *args, **kwargs):
        if args[0] == "fetch":
            assert update.ORIGIN in args and self.env["GIT_ALLOW_PROTOCOL"] == "https"
            assert self.env["GIT_TERMINAL_PROMPT"] == "0" and "OPENAI_API_KEY" not in self.env
            self.env["GIT_ALLOW_PROTOCOL"] = "file"
            args = [str(remote) if item == update.ORIGIN else item for item in args]
        return original(self, *args, **kwargs)
    monkeypatch.setattr(update.Checkout, "run", run)
    monkeypatch.setattr(update, "bundled_git_executable", lambda root: GIT)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    remote, root = tmp_path / "upstream", tmp_path / "source folder"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    for path in update.REQUIRED:
        put(remote, path)
    put(remote, ".gitignore", "/runtime/\n/state/\n/profiles/\n/workspace/\n/config/*.local.json\n*.log\n")
    put(remote, "ORSI.cmd", (PATHS.root / "ORSI.cmd").read_text())
    put(remote, update.BUILDER, """
param([switch]$Launch)
if ($Launch) {
    Add-Content runtime/calls 'launch' -Encoding ASCII
    if (Test-Path runtime/fail-launch) { exit 1 }
} else {
    Add-Content runtime/calls 'verify' -Encoding ASCII
    if (Test-Path runtime/fail-setup) { exit 1 }
}
exit 0
""")
    # Keep the PowerShell control flow intact. Use the existing interpreter via
    # a fixture shim so no runtime is copied and no actual launcher can run.
    source = (PATHS.root / update.HELPER).read_text(encoding="utf-8")
    put(remote, update.HELPER, source.replace("runtime\\python\\python.exe", "runtime\\fixture.cmd"))
    git(remote, "add", ".")
    git(remote, "commit", "-m", "baseline")
    git(tmp_path, "clone", "--no-local", str(remote), str(root))
    git(root, "remote", "set-url", "origin", update.ORIGIN)
    for name in ("runtime/python/python.exe", "runtime/python/pythonw.exe", "runtime/.bootstrap/install.lock",
                 "profiles/one/vault", "state/profile_locator_v1.json", "workspace/notes", "config/api.local.json"):
        put(root, name)
    local_transport(monkeypatch, remote)
    return root, remote


def test_zip_never_starts_git(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr(update, "start_owned_process", run)
    with pytest.raises(update.UpdateError, match="ZIP"):
        update.check(tmp_path)
    run.assert_not_called()


def test_checkout_and_packed_revision(repo):
    root, _ = repo
    git(root, "pack-refs", "--all")
    result = update.check(root)
    assert result.current == result.target == update.installed_revision(root)
    assert result.count == 0


@pytest.mark.parametrize("condition,expected", [
    ("node", "unavailable"), ("missing", "Bundled Git"), ("origin", "origin"), ("branch", "main branch"),
    ("dirty", "local changes"), ("untracked", "local changes"), ("hidden", "hidden index"),
    ("rewrite", "configuration"), ("busy", "Git operation"), ("custom-profile", "protected"),
    ("redirected", "redirected"),
])
def test_local_blockers_never_fetch(repo, monkeypatch, condition, expected):
    root, _ = repo
    fetch = Mock(side_effect=AssertionError)
    monkeypatch.setattr(update.Checkout, "fetch", fetch)
    if condition == "node":
        put(root, "NODE_MANIFEST.json")
    elif condition == "missing":
        monkeypatch.setattr(update, "bundled_git_executable", lambda root: None)
    elif condition == "origin":
        git(root, "remote", "set-url", "origin", update.ORIGIN + ".other")
    elif condition == "branch":
        git(root, "switch", "-c", "other")
    elif condition == "dirty":
        put(root, "app/main.py", "changed")
    elif condition == "untracked":
        put(root, "unknown")
    elif condition == "hidden":
        git(root, "update-index", "--skip-worktree", "app/main.py")
    elif condition == "rewrite":
        git(root, "config", "url.https://example.invalid/.insteadOf", "https://github.com/")
    elif condition == "busy":
        put(root, ".git/MERGE_HEAD")
    elif condition == "redirected":
        git(root, "symbolic-ref", update.MAIN, "refs/heads/main")
    with pytest.raises(update.UpdateError, match=expected):
        update.check(root, [root / "app/profile"] if condition == "custom-profile" else ())
    fetch.assert_not_called()


@pytest.mark.parametrize("diverged", [True, False])
def test_local_history(repo, diverged):
    root, remote = repo
    commit(root, "app/local.py")
    if diverged:
        commit(remote)
    with pytest.raises(update.UpdateError, match="diverged" if diverged else "ahead"):
        update.check(root)


@pytest.mark.parametrize("name", ["state/profile_locator_v1.json", "profiles/one/vault", "workspace/notes",
                                  "runtime/python/python.exe", "config/api.local.json", "app/ignored.log"])
def test_protected_and_ignored_collisions(repo, name):
    root, remote = repo
    put(root, name, "keep")
    commit(remote, name)
    with pytest.raises(update.UpdateError, match="protected"):
        update.check(root)
    assert (root / name).read_text() == "keep"


def test_preview_apply_and_preserve_profile(repo, monkeypatch):
    root, remote = repo
    old = git(root, "rev-parse", "HEAD")
    commit(remote, name="ORSI.exe", body="<b>first</b>")
    target = commit(remote, body="second")
    result = update.check(root)
    assert result == update.Revision(old, target, 2, ("second", "<b>first</b>"))
    assert git(root, "rev-parse", "HEAD") == old and not (root / "app/change.py").exists()
    assert not git(root, "status", "--porcelain")
    assert not (root / ".git/orsi-update").exists()
    update.check(root, approved=result)
    with pytest.raises(update.UpdateError, match="changed"):
        update.maintain(root, "apply", old, target)  # Approval alone cannot bypass shutdown.
    monkeypatch.setattr(update, "maintenance_active", lambda root: True)
    put(root, ".git/orsi-update", f"{old} {target} closed")
    update.maintain(root, "apply", old, target)
    put(root, ".git/orsi-update", f"{old} {target} updated")
    update.maintain(root, "verify", old, target)
    assert (root / "app/change.py").read_text() == "second"
    for name in ("state/profile_locator_v1.json", "profiles/one/vault", "workspace/notes", "config/api.local.json"):
        assert (root / name).read_text() == "synthetic"


def test_changed_target_after_approval(repo, monkeypatch):
    root, remote = repo
    commit(remote)
    approved = update.check(root)
    update.check(root, approved=approved)
    commit(remote, body="newer")
    monkeypatch.setattr(update, "maintenance_active", lambda root: True)
    put(root, ".git/orsi-update", f"{approved.current} {approved.target} closed")
    with pytest.raises(update.UpdateError, match="changed"):
        update.maintain(root, "apply", approved.current, approved.target)
    assert git(root, "rev-parse", "HEAD") == approved.current
    assert git(root, "rev-parse", update.MAIN) != approved.target


def test_duplicate_checks_block_and_release(repo):
    root, _ = repo
    with update._checking, pytest.raises(update.UpdateError, match="Another update"):
        update.check(root)
    assert update.check(root).count == 0


def test_interrupted_checkout_blocks_until_review(repo):
    root, remote = repo
    commit(remote)
    approved = update.check(root)
    put(root, ".git/orsi-update", f"{approved.current} {approved.target} closed")
    put(root, "app/change.py", "partial")
    with pytest.raises(update.UpdateError, match="local changes"):
        update.check(root)
    assert (root / "app/change.py").read_text() == "partial"


@pytest.mark.parametrize("timeout", [True, False])
def test_network_failure_is_bounded_and_redacted(repo, monkeypatch, timeout):
    root, _ = repo
    process = Mock()
    if timeout:
        process.wait.side_effect = subprocess.TimeoutExpired("sensitive", 90)
    else:
        process.wait.return_value = 128
    checkout = update.Checkout(root)
    start = update.start_owned_process
    def simulate(command, **kwargs):
        return process if "fetch" in command else start(command, **kwargs)
    monkeypatch.setattr(update, "start_owned_process", simulate)
    with pytest.raises(update.UpdateError, match="timed out" if timeout else "GitHub access") as failure:
        checkout.fetch()
    process.close.assert_called_once()
    assert "sensitive" not in str(failure.value)


def test_maintenance_launch_has_no_profile_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("ORSI_RESTRICTED_LOCAL", "1")
    start = Mock()
    monkeypatch.setattr(subprocess, "Popen", start)
    revision = update.Revision("a" * 40, "b" * 40)
    update.launch_maintenance(tmp_path, revision)
    args, kwargs = start.call_args
    assert args[0][-4:] == [str(tmp_path / update.HELPER), str(os.getpid()), revision.current, revision.target]
    assert kwargs["creationflags"] == subprocess.CREATE_NEW_CONSOLE
    assert "OPENAI_API_KEY" not in kwargs["env"] and kwargs["env"]["ORSI_RESTRICTED_LOCAL"] == "1"


@pytest.mark.parametrize("failure,stage,calls", [
    ("setup", "updated", ["verify"]), ("launch", "verified", ["verify", "launch"]),
    ("verify", "updated", ["verify"]), ("", "launched", ["verify", "launch"]),
])
def test_external_process_and_recovery(repo, failure, stage, calls):
    root, remote = repo
    # Replace the actual running script too. The PowerShell owner must outlive it.
    commit(remote, update.HELPER, "# replacement script")
    approved = update.check(root)
    record = put(root, ".git/orsi-update", "interrupted")
    assert update.check(root) == approved  # A check cannot resume an interrupted installation.
    assert record.read_text() == "interrupted"
    update.check(root, approved=approved)
    put(root, "runtime/fixture.cmd", f'@echo off\n"{sys.executable}" -I -B runtime\\worker.py %5 %6 %7\nexit /b %errorlevel%\n')
    put(root, "runtime/worker.py", """
import sys
from pathlib import Path
from unittest.mock import patch
from app.runtime import desktop_update as u
root = Path.cwd()
assert root.name == 'source folder' and u.maintenance_active(root)
try:
    u.check(root)
except u.UpdateError as error:
    assert str(error) == u.BUSY
else:
    raise AssertionError('maintenance lock not enforced')
run = u.Checkout.run
def offline(self, *args, **kw):
    if args[0] == 'fetch':
        self.env['GIT_ALLOW_PROTOCOL'] = 'file'
        args = [str(root.parent/'upstream') if arg == u.ORIGIN else arg for arg in args]
    return run(self, *args, **kw)
with patch.object(u, 'bundled_git_executable', return_value=u.bundled_git_executable()), patch.object(u.Checkout, 'run', offline):
    if sys.argv[1] == 'verify' and (root/'runtime/fail-verify').exists():
        sys.exit(1)
    u.maintain(root, *sys.argv[1:])
""")
    if failure:
        put(root, "runtime/fail-" + failure)
    result = subprocess.run([update._powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", root / update.HELPER, "99999999", approved.current, approved.target],
                            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    assert record.read_text().split() == [approved.current, approved.target, stage], (result.stdout, result.stderr)
    assert result.returncode == int(bool(failure))
    assert (root / "runtime/calls").read_text().splitlines() == calls
    assert not update.maintenance_active(root)
    assert (root / "state/profile_locator_v1.json").read_text() == "synthetic"


def wait_until(done):
    deadline = monotonic() + 8
    while not done() and monotonic() < deadline:
        QTest.qWait(15)
    assert done()


def test_about_manual_only_and_confirmation(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    result = update.Revision("a" * 40, "b" * 40, 1, ("<b>summary</b>",))
    threads = []
    def checked(*args):
        threads.append(threading.current_thread())
        return result
    check = Mock(side_effect=checked)
    monkeypatch.setattr(update, "check", check)
    window = MainWindow(None, "TEST", preferences_store=JsonStore(tmp_path / "prefs"))
    window.show()
    try:
        panel = window.settings_panel
        panel.show_section("About")
        panel.show()
        app.processEvents()
        controls = panel.updates
        assert controls.status.text() == "Not checked"
        check.assert_not_called()
        controls.check_button.click()
        controls.check_button.click()
        wait_until(lambda: controls.job is None)
        assert controls.offer == result and "Update available" in controls.status.text()
        assert check.call_count == 1 and threads[0] is not threading.current_thread()
        monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Cancel)
        controls.install_button.click()
        assert check.call_count == 1 and not window._closing
        monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Yes)
        window._settings_busy = True
        controls.install_button.click()
        assert "blocked" in controls.status.text() and not window._closing
        window._settings_busy = False
        check.side_effect = update.UpdateError(update.REPAIR)
        controls.check_button.click()
        wait_until(lambda: controls.job is None)
        assert controls.status.text() == update.REPAIR and controls.offer is None
        check.side_effect = None
        check.return_value = update.Revision(result.current, result.current)
        controls.check_button.click()
        wait_until(lambda: controls.job is None)
        assert "Up to date" in controls.status.text() and controls.install_button.isHidden()
        check.side_effect = checked
        controls.check_button.click()
        wait_until(lambda: controls.job is None)
        controls.install_button.click()
        wait_until(lambda: window._close_complete)
        assert window.pending_update == result and check.call_args.args[-1] == result
    finally:
        window.close()
        wait_until(lambda: window._close_complete)


@pytest.mark.parametrize("failed", [True, False])
def test_maintenance_starts_only_after_clean_shutdown(tmp_path, monkeypatch, failed):
    from app import main
    from app.ui import profile_application
    from app.vault.profiles import ProfileManager
    app = QApplication.instance() or QApplication([])
    (tmp_path / "state").mkdir()
    events = []
    manager = ProfileManager(tmp_path)
    manager.create(tmp_path / "profiles/selected", mode="portable", encrypted=False)
    selection = manager.bootstrap.path.read_bytes()
    manager.session.register(drain=lambda: events.append("drained"))
    owner = profile_application.ProfileApplication(app, tmp_path, None, manager=manager)
    owner.start = lambda: None
    owner.window = SimpleNamespace(pending_update=update.Revision("a"*40, "b"*40), _close_complete=True,
        _greeting_save_timer=SimpleNamespace(isActive=lambda: False), _close_worker=None)
    owner.shutdown_failed = failed
    def launch(root, approved):
        assert not (root / "state/desktop_instance_v1.lock").exists()
        assert not manager.active and manager.bootstrap.path.read_bytes() == selection
        restarted = ProfileManager(root)
        assert restarted.locator == manager.locator
        restarted.unlock()  # Reacquires the same profile lease before any new desktop is composed.
        restarted.lock()
        events.append("started")
    monkeypatch.setattr(update, "launch_maintenance", launch)
    network = Mock(side_effect=AssertionError)
    monkeypatch.setattr(update, "start_owned_process", network)
    monkeypatch.setattr(main, "PATHS", SimpleNamespace(root=tmp_path, state=tmp_path/"state", ensure_directories=lambda: None))
    monkeypatch.setattr(profile_application, "ProfileApplication", lambda *args, **kwargs: owner)
    monkeypatch.setattr("app.ui.profile_loading.ProfileLoadingCover", Mock())
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", lambda *args: app)
    monkeypatch.setattr("PySide6.QtWidgets.QMessageBox.warning", Mock())
    monkeypatch.setattr(app, "exec", lambda: 0)
    try:
        assert main.main() == int(failed)
        network.assert_not_called()
        assert events == (["drained"] if failed else ["drained", "started"])
    finally:
        owner.shutdown()
        app.removeEventFilter(owner)
        app.aboutToQuit.disconnect(owner.shutdown)
        owner.deleteLater()
