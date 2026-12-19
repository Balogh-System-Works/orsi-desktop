"""Frozen source boundary tests. No network or host runtimes required."""
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from app.portable import deployment, frozen_source as frozen
from app.runtime.cancellation import CancellationSource, CancellationToken, TaskCancelled
from app.vault.profiles import ProfileManager


def snapshot(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, data in files.items():
            archive.writestr(f"orsi-desktop-{frozen.REVISION}/{name}", data)
    return stream.getvalue()


def pin(monkeypatch, files):
    hashes = {name: sha256(data).hexdigest() for name, data in files.items()}
    monkeypatch.setattr(frozen, "SOURCE_SHA256", sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest())


def test_source_verifies_names_and_bytes_before_writing(tmp_path, monkeypatch):
    files = {"app/main.py": b"accepted\n", "tools/create_shortcut.ps1": b"line\n"}
    pin(monkeypatch, files)

    def download(url, limit, token):
        assert url.endswith("/zip/" + frozen.REVISION)
        return snapshot(files)

    monkeypatch.setattr(frozen, "_download", download)
    frozen._source(tmp_path, CancellationToken())
    assert (tmp_path / "app/main.py").read_bytes() == b"accepted\n"
    assert (tmp_path / "tools/create_shortcut.ps1").read_bytes() == b"line\r\n"


@pytest.mark.parametrize("name", ["app/main.py", "app/desktop.py", "../escape", "C:/bad", r"app\alias"])
def test_modified_or_unsafe_snapshot_never_writes(tmp_path, monkeypatch, name):
    files = {"app/main.py": b"approved"}
    pin(monkeypatch, files)
    monkeypatch.setattr(frozen, "_download", lambda *_: snapshot({**files, name: b"bad"}))
    with pytest.raises(frozen.PreparationError):
        frozen._source(tmp_path, CancellationToken())
    assert not list(tmp_path.iterdir())


def test_untrusted_node_download_never_extracts(tmp_path, monkeypatch):
    monkeypatch.setattr(frozen, "_download", lambda *_: b"wrong")
    with pytest.raises(frozen.PreparationError, match="Node.js"):
        frozen._node(tmp_path, CancellationToken())
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("case", ["restricted", "unavailable", "cancelled"])
def test_no_checkout_fallback(tmp_path, monkeypatch, case):
    root = tmp_path / "desktop"
    root.mkdir()
    target = tmp_path / "node"
    monkeypatch.setenv("ORSI_RESTRICTED_LOCAL", "1" if case == "restricted" else "0")
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        raise OSError("offline")

    monkeypatch.setattr(frozen, "urlopen", fail)
    monkeypatch.setattr(deployment, "_payload", lambda *a, **kw: pytest.fail("checkout fallback"))
    cancellation = CancellationSource()
    if case == "cancelled":
        cancellation.cancel()
    with pytest.raises(TaskCancelled if case == "cancelled" else deployment.DeploymentError):
        deployment.deploy_node(ProfileManager(root), target, include_profile=False, token=cancellation.token)
    assert bool(calls) == (case == "unavailable")
    assert not target.exists()


@pytest.mark.parametrize("local", [False, True])
def test_desktop_changes_never_enter_portable(tmp_path, monkeypatch, local):
    desktop, source = tmp_path / "desktop", tmp_path / "portable"
    target = tmp_path / "node"
    runtime = "runtime/python/"
    contents = {name: b"approved" for name in (*deployment.PUBLIC_FILES, "app/main.py", "app/__init__.py")}
    contents["pyproject.toml"] = Path(__file__).resolve().parents[1].joinpath("pyproject.toml").read_bytes()
    app = [{"path": name, "size_bytes": len(data), "sha256": sha256(data).hexdigest()}
           for name, data in contents.items()]
    monkeypatch.setattr(frozen, "APPLICATION_SHA256", deployment._inventory_digest(app))
    for name in ("python.exe", "pythonw.exe", "python312.dll", "python312.zip", "Lib/site-packages/vendor.py"):
        contents[runtime + name] = b"pinned runtime"
    contents[runtime + "python312._pth"] = "\n".join(deployment.PYTHON_PATHS).encode()
    if local:
        contents["runtime/llama-server/llama-server.exe"] = b"pinned server"
    runtime_entries = [{"path": name, "size_bytes": len(data), "sha256": sha256(data).hexdigest()}
                       for name, data in contents.items() if name.startswith("runtime/")]
    monkeypatch.setattr(frozen, "RUNTIME_SHA256", deployment._inventory_digest(runtime_entries))
    for name, data in contents.items():
        for root, value in ((source, data), (desktop, b"desktop replacement")):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
    (desktop / "app/workstation.py").write_bytes(b"desktop only")
    if local:
        (desktop / "models").mkdir()
        (desktop / "models/sample.gguf").write_bytes(b"personal model")
    seen = []

    def prepare(backend, token, progress):
        seen.append(backend)
        return nullcontext(source)

    monkeypatch.setattr(frozen, "prepared_source", prepare)
    monkeypatch.setattr(deployment, "developer_payload", lambda *a, **kw: [])
    deployment.deploy_node(ProfileManager(desktop), target, include_profile=False)
    assert seen == ["cpu" if local else "cloud"]
    assert not (target / "app/workstation.py").exists()
    assert all((target / name).read_bytes() == data for name, data in contents.items())
    assert (target / "models/sample.gguf").exists() == local
    manifest = json.loads((target / deployment.MANIFEST).read_bytes())
    assert manifest["source_revision"] == frozen.REVISION
    assert manifest["source_tag"] == frozen.TAG
    (source / "app/main.py").write_bytes(b"unexpected change after download")
    second = tmp_path / "second"
    with pytest.raises(deployment.DeploymentError, match="approved Portable"):
        deployment.deploy_node(ProfileManager(desktop), second, include_profile=False)
    assert not second.exists()


def test_modified_project_lock_stops_before_execution(tmp_path, monkeypatch):
    lock = tmp_path / "packaging/portable-project.lock"
    lock.parent.mkdir()
    lock.write_bytes(b"desktop dependency")
    monkeypatch.setattr(frozen, "__file__", str(tmp_path / "app/portable/frozen_source.py"))
    monkeypatch.setattr(frozen, "_run", lambda *_: pytest.fail("unverified setup executed"))
    with pytest.raises(frozen.PreparationError, match="project dependency lock"):
        frozen._bootstrap(tmp_path, "cloud", CancellationToken(), lambda *_: None)


def test_runtime_inventory_rejects_replaced_dependency(monkeypatch):
    app = {"path": "app/main.py", "size_bytes": 1, "sha256": "1" * 64}
    tool = {"path": "runtime/python/python.exe", "size_bytes": 1, "sha256": "2" * 64}
    monkeypatch.setattr(frozen, "APPLICATION_SHA256", deployment._inventory_digest([app]))
    monkeypatch.setattr(frozen, "RUNTIME_SHA256", deployment._inventory_digest([tool]))
    with pytest.raises(deployment.DeploymentError, match="Runtime files"):
        deployment._verify_application([app, dict(tool, sha256="3" * 64)], False)
