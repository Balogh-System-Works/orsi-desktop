"""Files that exist only inside the encrypted profile, until the user exports a copy.

A file is one record. One that is larger than a part is a small record that owns its parts, so its size is not bound
by the limit of a single vault record, and no more than one part is held in memory.
"""
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import NamedTuple
from uuid import uuid4

from app.runtime.cancellation import CancellationToken
from app.vault import files as storage
from app.vault.types import RecordWrite, StorageUnavailable, VaultError

ROOT, PARTS = "private_files", "private_parts"
SETTINGS = "state/private_area_v1.json"
PART_BYTES, _LARGEST_PART_BYTES, _MAX_PARTS = 64 * 1024 * 1024, 512 * 1024 * 1024, 1000
# The profile holds 10,000 records in total. Chats must always be able to add theirs.
_SPARE_RECORDS = 1000
_GIB = 1024 ** 3
_MAX_NAME, _MAX_NAME_BYTES, _MAX_DEPTH = 1000, 1900, 64
# Names stay valid as Windows files, so that every file can be exported.
_UNSAFE = re.compile(r'[<>:"|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]')
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3])(?:\.|$)", re.I)


class PrivateFileError(ValueError):
    """Its message can be shown and never contains file content. file is the name it is about, if any."""
    def __init__(self, message, file=None):
        super().__init__(message)
        self.file = file


class PrivateFile(NamedTuple):
    name: str
    size: int


class CopyStopped(Exception):
    """A file could not be copied, so the ones after it were not either. saved has the private names of the ones before."""
    def __init__(self, saved):
        super().__init__("Not every file could be copied.")
        self.saved = saved


def checked_name(value):
    """A relative name such as project/readme.md, or PrivateFileError."""
    name = value.replace("\\", "/") if isinstance(value, str) else ""
    parts = name.split("/")
    if (not name or len(name) > _MAX_NAME or len(parts) > _MAX_DEPTH or _UNSAFE.search(name)
            or any(part in ("", ".", "..") or part.endswith((".", " ")) or part.startswith(" ") or _DEVICE.match(part)
                   for part in parts)):
        raise PrivateFileError("Use a relative name such as project/readme.md, without a drive or special characters.")
    try:
        if len(name.encode("utf-8")) > _MAX_NAME_BYTES:
            raise PrivateFileError("This name is too long.")
    except UnicodeError:
        raise PrivateFileError("The name contains characters that can't be saved.") from None
    return name


def _split(size):
    """(part size, number of parts), with no parts for a file that is a single record. Parts grow before their number does."""
    if size <= PART_BYTES:
        return PART_BYTES, 0
    part = min(_LARGEST_PART_BYTES, max(PART_BYTES, -(-size // 200)))
    count = -(-size // part)
    if count > _MAX_PARTS:
        raise PrivateFileError("One private file can have at most 500 GB.")
    return part, count


class PrivateFiles:
    """One per unlocked profile, shared by its threads. There is no version of it without encryption."""
    def __init__(self, session):
        self.session = session
        self._hidden = False
        if self.available:
            try:
                saved = json.loads(session.path(SETTINGS).read_text())
                self._hidden = saved["hidden"] is not False
            except FileNotFoundError:
                pass
            except (ValueError, TypeError, KeyError):
                self._hidden = True  # Only the password shows it again.

    @property
    def available(self):
        return self.session.encrypted

    @property
    def hidden(self):
        return self._hidden

    def hide(self, hidden):
        if type(hidden) is not bool:
            raise ValueError("Choose whether the private area is hidden.")
        self._require()
        self.session.path(SETTINGS).write_bytes(json.dumps({"version": 1, "hidden": hidden}).encode())
        self._hidden = hidden

    def _require(self):
        if not self.available:
            raise PrivateFileError("This profile is not encrypted, so it has no private area.")

    def _names(self, vault):
        prefix = ROOT + "/"
        return [path[len(prefix):] for path in vault.list_paths() if path.startswith(prefix)]

    def _manifest(self, vault, name):
        """(size, part records) of a file in parts, or None for one that is a single record."""
        if not vault.record_references(f"{ROOT}/{name}"):
            return None
        saved = json.loads(vault.read(f"{ROOT}/{name}"))
        return saved["size"], saved["parts"]

    def entries(self):
        self._require()
        with self.session.operation() as vault:
            return [PrivateFile(name, self._size(vault, name)) for name in self._names(vault)]

    def _size(self, vault, name):
        manifest = self._manifest(vault, name)
        return vault.size_bytes(f"{ROOT}/{name}") if manifest is None else manifest[0]

    def find(self, value):
        """(name as saved, version), with version None if there is no such file. Case doesn't matter, as in Windows."""
        name = checked_name(value)
        self._require()
        with self.session.operation() as vault:
            for known in self._names(vault):
                if known.casefold() == name.casefold():
                    return known, vault.record_version(f"{ROOT}/{known}")
        return name, None

    def _existing(self, value):
        name, version = self.find(value)
        if version is None:
            raise PrivateFileError("There is no private file with this name.")
        return name, version

    def size(self, value):
        with self.session.operation() as vault:
            return self._size(vault, self._existing(value)[0])

    def read(self, value):
        """(name, version, content), all from the same moment. For files that fit into memory."""
        with self.session.operation():
            name, version = self._existing(value)
            return name, version, b"".join(self.chunks(name))

    def chunks(self, value):
        """The content in pieces of at most one part. Other work can go on between them."""
        with self.session.operation() as vault:
            name = self._existing(value)[0]
            manifest = self._manifest(vault, name)
            if manifest is None:
                manifest = None, [f"{ROOT}/{name}"]
        for part in manifest[1]:
            with self.session.operation() as vault:
                data = vault.read(part)
            yield data

    def write(self, value, data, *, expected):
        """Save the file if it is still at the expected version. None creates it and never replaces one."""
        if not isinstance(data, bytes):
            raise TypeError("A private file needs bytes.")
        return self._save(value, BytesIO(data), len(data), expected=expected)

    def _save(self, value, stream, size, *, expected, token=None, report=lambda count: None):
        """The name after storing exactly size bytes. Nothing of it is visible before all of it is saved."""
        token = token or CancellationToken()
        with self.session.operation() as vault:
            name = self._check_target(vault, value, expected)
            part_bytes, count = _split(size)
            self._check_records(vault, count + 2)
            self._make_room(vault, size)
        stored = 0

        def piece(length):
            nonlocal stored
            token.raise_if_cancelled()
            data = stream.read(length)
            stored += len(data)
            report(len(data))
            return data
        if not count:
            data = piece(size + 1)
            self._check_size(stored, size)
            with self.session.operation() as vault:
                self._check_target(vault, name, expected)
                vault.put(f"{ROOT}/{name}", data)
            return name
        folder = f"{PARTS}/{uuid4().hex}"
        owner, parts = folder + "/pending", []
        try:
            while data := piece(part_bytes):
                part = f"{folder}/{len(parts):05}"
                parts.append(part)
                with self.session.operation() as vault:
                    # Until the file is complete, a temporary owner keeps its parts. An interrupted one expires.
                    vault.write_batch((RecordWrite(part, data, retained=False),
                                       RecordWrite(owner, b"", tuple(parts), expires_at=int(time.time()) + 86400)))
            self._check_size(stored, size)
            with self.session.operation() as vault:
                self._check_target(vault, name, expected)
                token.raise_if_cancelled()
                vault.write_batch((RecordWrite(f"{ROOT}/{name}", json.dumps({"version": 1, "size": size, "parts": parts}).encode(),
                                               tuple(parts)),), delete=(owner,))
        except BaseException:
            try:
                with self.session.operation() as vault:
                    if vault.record_exists(owner):
                        vault.delete((owner,))
            except VaultError:
                pass  # The profile is locked or closed. The temporary owner expires.
            raise
        return name

    @staticmethod
    def _check_records(vault, count):
        if vault.available_personal_record_slots() - count < _SPARE_RECORDS:
            raise PrivateFileError("The private area can't hold this many files. Delete some first, or pack a large folder into one file.")

    @staticmethod
    def _check_size(stored, size):
        if stored != size:
            raise PrivateFileError("The file changed while it was read. Try again.")

    def _check_target(self, vault, value, expected):
        name, version = self.find(value)
        if version != expected:
            raise PrivateFileError("The private file changed in the meantime. Look at it again first.")
        if version is None:
            folded = name.casefold()
            if any(known.casefold().startswith(folded + "/") or folded.startswith(known.casefold() + "/")
                   for known in self._names(vault)):
                raise PrivateFileError("A private file and a private folder can't have the same name.")
        return name

    @staticmethod
    def _make_room(vault, size):
        """Only the disk limits private files: the profile quota grows when they need it, and keeps its room for the rest."""
        needed = size + size // 1024 + 1024 * 1024  # Encryption adds far less than this.
        if shutil.disk_usage(vault.root).free < needed + 64 * 1024 * 1024:
            raise StorageUnavailable("Insufficient disk space for this private file.")
        used, quota = vault.usage_bytes() + vault.external_usage(), vault.quota_bytes
        wanted = used + needed + min(max(0, quota - used), _GIB)
        if wanted > quota:
            vault.set_quota(-(-wanted // _GIB) * _GIB)

    def delete(self, value, *, expected):
        with self.session.operation() as vault:
            name, version = self.find(value)
            if version is None or version != expected:
                raise PrivateFileError("The private file changed in the meantime. Look at it again first.")
            vault.delete((f"{ROOT}/{name}",))
        return name

    def plan_copy(self, sources, *, allowed):
        """[(original, private name, size)] for chosen files and folders. Refuses all of them if one can't be copied.

        allowed raises PrivateFileError for a place that must not be copied.
        """
        self._require()
        planned, taken = [], {file.name.casefold() for file in self.entries()}
        for source in map(Path, sources):
            source = source.absolute()
            allowed(source)
            try:
                found = ([(path, f"{source.name}/{path.relative_to(source).as_posix()}", size) for path, size in storage.iter_files(source)]
                         if source.is_dir() else [(source, source.name, source.stat().st_size)])
            except VaultError:
                raise PrivateFileError("This folder contains links or too many files, so it can't be copied as a whole.", source.name) from None
            for path, name, size in found:
                try:
                    allowed(path)
                    name = checked_name(name)
                except PrivateFileError as error:
                    raise PrivateFileError(str(error), name) from None
                if name.casefold() in taken:
                    raise PrivateFileError("A private file with this name exists. Delete the private one first, or copy the file under another name.", name)
                taken.add(name.casefold())
                planned.append((path, name, size))
        with self.session.operation() as vault:
            self._check_records(vault, sum(_split(size)[1] + 1 for _, _, size in planned) + 1)
        return planned

    def copy_in(self, planned, *, token=None, report=lambda count: None):
        """Encrypt a copy of each original and return the private names. The originals are only ever read.

        Stops at the first file that can't be saved. After a cancellation it returns what was complete.
        """
        token = token or CancellationToken()
        saved = []
        for source, name, size in planned:
            if token.is_cancelled:
                break
            try:
                with storage.snapshot(source, size) as stream:
                    saved.append(self._save(name, stream, size, expected=None, token=token, report=report))
            except Exception as error:
                if token.is_cancelled:
                    break
                raise CopyStopped(saved) from error
        return saved

    def export(self, names, folder, *, token=None, report=lambda count: None):
        """Write unprotected copies below a folder that the user chose. Never replaces a file."""
        token = token or CancellationToken()
        folder = Path(folder).absolute()
        real = folder.resolve()
        if any(place.is_relative_to(root) for place in (folder, real) for root in self.session.protected_roots):
            raise PrivateFileError("Choose a folder outside your profile.")
        targets = [(name, folder.joinpath(*checked_name(name).split("/"))) for name in names]
        for name, target in targets:
            if target.exists() or target.is_symlink():
                raise PrivateFileError("A file with this name is already there. Choose another folder.", name)
        for name, target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.resolve().is_relative_to(real):
                raise PrivateFileError("The folder leads somewhere else. Choose another folder.", name)
            with target.open("xb") as output:
                try:
                    for data in self.chunks(name):
                        token.raise_if_cancelled()
                        output.write(data)
                        report(len(data))
                    output.flush()
                    os.fsync(output.fileno())
                except BaseException:
                    output.close()
                    target.unlink(missing_ok=True)  # Created here just now, and incomplete.
                    raise
        return len(targets)
