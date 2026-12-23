"""Integrity checks shared by Windows bootstrap and disposable Office workers."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

VERSION = "26.8.4.1"
DIRECTORY = f"libreoffice-{VERSION}"
# Sorted SHA-256, two spaces, POSIX relative path, LF. The MSI administrative
# database is generated per extraction and is never loaded by the converter.
PAYLOAD_SHA256 = "92fd76ed998af8d579444074f1f2897d349ecef13387f63edcb552ca3468a4d0"


class InvalidImage(ValueError):
    """The local converter must not run."""


def inventory_path(runtime: Path) -> Path:
    return runtime / ".bootstrap" / f"{DIRECTORY}.json"


def _ordinary(info, *, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise InvalidImage("Office runtime contains a redirected or unsupported path.")


def _files(image):
    _ordinary(image.lstat(), directory=True)
    pending = [(image, "")]
    while pending:
        parent, prefix = pending.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                name = prefix + entry.name
                if stat.S_ISDIR(info.st_mode):
                    _ordinary(info, directory=True)
                    pending.append((entry.path, name + "/"))
                else:
                    _ordinary(info)
                    if name != "engine.msi":
                        yield name, entry.path, info


def read_inventory(path):
    try:
        _ordinary(path.parent.lstat(), directory=True)
        info = path.lstat()
        _ordinary(info)
        if info.st_nlink == 1 and info.st_size <= 8 * 1024**2:
            data = json.loads(path.read_bytes())
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def verify_image(image: Path, *, cache: Path | None = None) -> dict:
    """Full audit without a cache. A cache can never supply the reference digest."""
    previous = read_inventory(cache) if cache else {}
    records = {}
    for name, path, info in _files(image):
        row = previous.get(name)
        # Recheck executable code and loader configuration even after a
        # timestamp-preserving edit. Cache unchanged data such as dictionaries.
        if (isinstance(row, list) and len(row) == 3 and row[:2] == [info.st_size, info.st_mtime_ns]
                and isinstance(row[2], str) and len(row[2]) == 64
                and not name.lower().endswith((".exe", ".dll", ".bin", ".com", ".ini", ".pyd", ".rdb",
                                              ".jar", ".py", ".js", ".xcu", ".xcd", ".component",
                                              ".manifest", ".config", ".xsl", ".xslt"))):
            checksum = row[2]
        else:
            with open(path, "rb") as stream:
                current = os.fstat(stream.fileno())
                if current.st_nlink != 1 or current.st_size != info.st_size:
                    raise InvalidImage("Office payload is linked or changed.")
                checksum = file_digest(stream, "sha256").hexdigest()
        records[name] = [info.st_size, info.st_mtime_ns, checksum]
    digest = sha256()
    for name in sorted(records):
        digest.update(f"{records[name][2]}  {name}\n".encode())
    if digest.hexdigest() != PAYLOAD_SHA256:
        raise InvalidImage("Office payload does not match the pinned release.")
    return records


def write_inventory(path: Path, records: dict) -> None:
    _ordinary(path.parent.lstat(), directory=True)
    if os.path.lexists(path):
        _ordinary(path.lstat())
    output = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(json.dumps(records, separators=(",", ":")).encode())
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
