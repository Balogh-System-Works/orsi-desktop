"""Exercise setup and repair against small, disposable images."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from app.runtime import office_image as image
from app.runtime import office_preview as office
from app.runtime import document_inspection as documents

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("office_setup", ROOT / "packaging/verify-office-runtime.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def write_image(folder):
    (folder / "program").mkdir(parents=True)
    (folder / "program/unit.dll").write_bytes(b"test")
    (folder / "NOTICE").write_bytes(b"notice")
    return folder


@pytest.fixture
def install(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    (runtime / ".bootstrap").mkdir(parents=True)
    reference = write_image(tmp_path / "release")
    lines = [hashlib.sha256((reference / name).read_bytes()).hexdigest() + "  " + name + "\n"
             for name in ("NOTICE", "program/unit.dll")]
    monkeypatch.setattr(image, "PAYLOAD_SHA256", hashlib.sha256("".join(lines).encode()).hexdigest())
    calls = []

    def extract(stage):
        calls.append("download")
        return write_image(stage / "image")

    monkeypatch.setattr(setup, "extract", extract)
    monkeypatch.setattr(setup, "smoke", lambda: calls.append("smoke"))
    monkeypatch.setattr(setup.shutil, "disk_usage", lambda _: SimpleNamespace(free=4 * 1024**3))
    return runtime, runtime / image.DIRECTORY, image.inventory_path(runtime), calls


def test_setup_reuse_audit_and_repair(install):
    runtime, folder, cache, calls = install
    setup.provision(runtime, audit=False)
    assert calls == ["download", "smoke"]
    assert image.read_inventory(cache) == image.verify_image(folder)
    setup.provision(runtime, audit=False)
    assert len(calls) == 2
    setup.provision(runtime, audit=True)
    assert calls.pop() == "smoke"
    (folder / "NOTICE").unlink()
    setup.provision(runtime, audit=False)
    assert calls == ["download", "smoke"] * 2
    assert (folder / "NOTICE").read_bytes() == b"notice"
    assert len(list(cache.parent.glob("office-recovery-*"))) == 1
    assert not list(runtime.glob("lo-*"))


@pytest.mark.parametrize("damage", ["empty", "wrong_hash", "truncated"])
def test_inventory_damage_does_not_download(install, damage):
    runtime, folder, cache, calls = install
    setup.provision(runtime, audit=True)
    expected = image.read_inventory(cache)
    if damage == "wrong_hash":
        data = image.read_inventory(cache)
        data["NOTICE"][2] = "0" * 64
        cache.write_text(json.dumps(data))
    else:
        cache.write_bytes(b"{}" if damage == "empty" else b"{")
    setup.provision(runtime, audit=False)
    assert calls.count("download") == 1
    assert image.read_inventory(cache) == expected


@pytest.mark.parametrize("change", ["extra", "removed", "changed", "preserved_timestamp", "hardlink"])
def test_bad_payload_fails_closed(install, change):
    runtime, folder, cache, calls = install
    setup.provision(runtime, audit=False)
    file = folder / "program/unit.dll"
    if change == "extra":
        (folder / "program/addin.dll").touch()
    elif change == "removed":
        file.unlink()
    elif change == "hardlink":
        (runtime / "outside").hardlink_to(file)
    else:
        info = file.stat()
        file.write_bytes(b"evil")
        if change == "preserved_timestamp":
            os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(image.InvalidImage):
        image.verify_image(folder, cache=cache)


@pytest.mark.parametrize("failure", ["space", "network", "damaged_candidate", "launch"])
def test_rollback_keeps_previous_image_and_index(install, monkeypatch, failure):
    runtime, folder, cache, _ = install
    setup.provision(runtime, audit=False)
    prior = cache.read_bytes()
    (folder / "unexpected.txt").write_bytes(b"keep")
    if failure == "space":
        monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    elif failure == "network":
        def unavailable(_):
            raise OSError("offline")
        monkeypatch.setattr(setup, "extract", unavailable)
    elif failure == "damaged_candidate":
        def corrupt(stage):
            new = write_image(stage / "image")
            (new / "NOTICE").unlink()
            return new
        monkeypatch.setattr(setup, "extract", corrupt)
    else:
        def failed():
            raise RuntimeError("no pages")
        monkeypatch.setattr(setup, "smoke", failed)
    with pytest.raises((OSError, ValueError, RuntimeError)):
        setup.provision(runtime, audit=True)
    assert (folder / "unexpected.txt").read_bytes() == b"keep"
    assert cache.read_bytes() == prior
    assert not list(runtime.glob("lo-*")) and not list(cache.parent.glob("office-recovery-*"))


@pytest.mark.parametrize("part,content", [
    ("word/_rels/extra.rels", '<Relationships><Relationship Target="%2f%2fother/file"/></Relationships>'),
    ("word/header2.xml", '<w:hdr xmlns:w="urn:test"><w:instrText>INCLUDE</w:instrText>'
                         '<w:instrText>PICTURE "external"</w:instrText></w:hdr>'),
    ("word/activeX/activeX1.xml", "<test/>"),
    ("word/%65mbeddings/object.zip", "synthetic"),
    ("word/../word/extra.xml", "<test/>"),
])
def test_unsafe_office_content_cannot_start_converter(tmp_path, monkeypatch, part, content):
    from docx import Document
    path = tmp_path / "sample.docx"
    doc = Document()
    doc.add_paragraph("Synthetic")
    doc.save(path)
    with ZipFile(path, "a") as archive:
        archive.writestr(part, content)
    monkeypatch.setattr(documents.subprocess, "run", lambda *a, **k: pytest.fail("converter launched"))
    with pytest.raises(office.UnsupportedContent):
        documents._convert(path.read_bytes(), ".docx", tmp_path, Path("synthetic"))


def aliased(folder, kind):
    """Return another spelling of an existing folder."""
    if kind == "junction":
        import _winapi
        alias = folder.with_name("alias")
        _winapi.CreateJunction(str(folder), str(alias))
        return alias
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    assert ctypes.windll.kernel32.GetShortPathNameW(str(folder), buffer, len(buffer))
    if Path(buffer.value) == folder:
        pytest.skip("This volume does not create 8.3 names")
    return Path(buffer.value)


@pytest.mark.parametrize("kind", ["short_name", "junction"])
def test_export_accepts_an_alias_of_the_scratch_folder(tmp_path, monkeypatch, kind):
    # Hosted runners set TEMP to C:\\Users\\RUNNER~1\\AppData\\Local\\Temp.
    folder = tmp_path / "runneradmin-scratch"
    folder.mkdir()
    alias = aliased(folder, kind)
    assert alias != alias.resolve()
    monkeypatch.setattr(documents.subprocess, "run",
                        lambda command, *, cwd, **kwargs: (cwd / "source.pdf").write_bytes(b"synthetic"))
    assert documents._export(b"input", ".docx", alias, Path("synthetic"), "pdf") == b"synthetic"


@pytest.mark.parametrize("change", ["hardlink", "redirected_folder"])
def test_export_still_refuses_a_redirected_result(tmp_path, monkeypatch, change):
    import _winapi
    folder, outside = tmp_path / "scratch", tmp_path / "outside"
    folder.mkdir()
    outside.mkdir()
    (outside / "source.pdf").write_bytes(b"foreign")

    def export(command, *, cwd, **kwargs):
        if change == "hardlink":
            (cwd / "source.pdf").hardlink_to(outside / "source.pdf")
        else:
            cwd.rename(tmp_path / "moved")
            _winapi.CreateJunction(str(outside), str(cwd))

    monkeypatch.setattr(documents.subprocess, "run", export)
    with pytest.raises(ValueError, match="Unexpected Office export"):
        documents._export(b"input", ".docx", folder, Path("synthetic"), "pdf")


@pytest.mark.parametrize("suffix", [".docx", ".pptx", ".xlsx"])
def test_live_setup_accepts_the_worker_output(suffix):
    # The other tests replace smoke, so a change to the worker's output could break only new installations.
    if not office.local_engine(ROOT):
        pytest.skip("Optional pinned LibreOffice image is not installed")
    setup.check_format(suffix)


def test_pin_and_compatibility_entry_point():
    pin = json.loads((ROOT / "packaging/public-office.lock.json").read_bytes())
    assert pin["version"] == image.VERSION and len(pin["sha256"]) == 64
    assert pin["url"].startswith("https://download.documentfoundation.org/libreoffice/stable/")
    assert "--verify-bootstrap" in (ROOT / "tools/install_office_preview.ps1").read_text()
