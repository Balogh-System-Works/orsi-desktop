"""Storage for a chat that is never saved: the operations of a profile store, held in memory only."""
import time
from uuid import uuid4

from app.vault.session import ProfileSession
from app.vault.types import OriginalChanged, QuotaExceeded, State, VaultError, VaultLocked

MAX_BYTES = 1024 ** 3


class _Record:
    __slots__ = ("data", "references", "retained", "expires_at", "version")

    def __init__(self, data, references, retained, expires_at):
        self.data, self.references = data, tuple(references)
        self.retained, self.expires_at = retained, expires_at
        self.version = uuid4().hex


class TemporaryVault:
    """Callers hold the session's gate, as they do for a profile. Locking it drops everything."""
    encrypted = True
    root = None

    def __init__(self):
        self.state = State.UNLOCKED
        self._records = {}

    def lock(self):
        self.state = State.LOCKED
        self._records.clear()

    def _visible(self, records=None):
        """Records with a retained, unexpired owner. Anything else is gone, as in a profile."""
        records, now = self._records if records is None else records, time.time()
        def alive(key):
            return key in records and (records[key].expires_at is None or records[key].expires_at > now)
        kept, pending = set(), [key for key in records if records[key].retained and alive(key)]
        while pending:
            key = pending.pop()
            if key not in kept:
                kept.add(key)
                pending.extend(item for item in records[key].references if alive(item))
        return {key: record for key, record in records.items() if key in kept}

    def _record(self, path):
        if self.state != State.UNLOCKED:
            raise VaultLocked("This temporary chat has ended.")
        record = self._visible().get(path)
        if record is None:
            raise VaultError("The record is unavailable.")
        return record

    def write_batch(self, writes, *, delete=(), recover_receipt=False):
        if self.state != State.UNLOCKED:
            raise VaultLocked("This temporary chat has ended.")
        proposed = {key: record for key, record in self._records.items() if key not in set(delete)}
        for write in writes:
            data = write.source if isinstance(write.source, bytes) else write.source.read()
            proposed[write.path] = _Record(data, write.references, write.retained, write.expires_at)
        if any(link not in proposed and link not in delete for write in writes for link in write.references):
            raise VaultError("Batch contains an unresolved record reference.")
        proposed = self._visible(proposed)
        if any(write.path not in proposed for write in writes):
            raise VaultError("Every new asset must have a retained owner in this batch.")
        if sum(len(record.data) for record in proposed.values()) > MAX_BYTES:
            raise QuotaExceeded("This temporary chat holds too much. Start a new one.")
        self._records = proposed

    def put(self, path, source):
        from app.vault.types import RecordWrite
        self.write_batch((RecordWrite(path, bytes(source)),))

    def delete(self, paths):
        self.write_batch((), delete=tuple(paths))

    def copy_record(self, source, destination, *, expected_version, rewrite):
        from app.vault.types import RecordWrite
        record = self._record(source)
        if record.version != expected_version:
            raise OriginalChanged("Committed snapshot source changed.")
        self.write_batch((RecordWrite(destination, rewrite(record.data), record.references),))

    def record_exists(self, path):
        return self.state == State.UNLOCKED and path in self._visible()

    def read(self, path):
        return self._record(path).data

    def size_bytes(self, path):
        return len(self._record(path).data)

    def record_version(self, path):
        return self._record(path).version

    def record_references(self, path):
        return self._record(path).references

    def retention(self, path):
        record = self._record(path)
        return record.retained, record.expires_at

    def list_paths(self):
        return tuple(sorted(self._visible()))

    def available_personal_record_slots(self):
        return 100_000

    def personal_roots_with_references(self, directory):
        return tuple((key, record.references) for key, record in self._visible().items()
                     if key.startswith(directory + "/") and record.retained and record.references)


class TemporarySession(ProfileSession):
    """Belongs to one temporary chat. Ending it leaves nothing behind."""
    def __init__(self):
        super().__init__(TemporaryVault())
        self._protected_roots = ()


def temporary_conversation(session):
    """A new conversation whose messages, attachments and evidence stay in this session."""
    from hashlib import sha256
    from app.conversation.store import ConversationStore
    from app.vault.attachments import VaultAttachmentStore
    folder, identity = session.storage_path("state") / "conversation_v1", str(uuid4())
    return ConversationStore(folder / "archives" / (sha256(identity.encode()).hexdigest() + ".json"), thread_id=identity,
                             create_thread=True, preserve_pending=True,
                             attachment_store=VaultAttachmentStore(folder / "attachments"))
